#!/usr/bin/env python3
"""Prepare a raw Strata weight directory into a managed `.strata.json` config.

Stages Hugging Face tokenizer files, runs the four Strata pack-prep scripts
without a shell, and writes a prepared `.strata.json` config plus an optional
candidate manifest for `qualify start --candidate`.
"""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import cards  # noqa: E402
import engine_state  # noqa: E402
import model_resolve  # noqa: E402
import strata_managed  # noqa: E402

PROJECT = Path(os.environ.get("A770B_PROJECT") or _HERE.parent)
REQUIRED_TOOLS = (
    "qwen4_strata_to_gguf.py",
    "iq_pack.py",
    "qwen4_strata_pack_fix.py",
    "extract_qwen4_strp.py",
)
REQUIRED_TOKENIZER_FILES = (
    "tokenizer.json",
    "tokenizer_config.json",
    "chat_template.jinja",
)
_INDEXED_SELECTOR_RE = re.compile(r"level_zero:[0-9]+")
_CANDIDATE_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,47}")


class PrepError(Exception):
    """Refusal or preparation failure with an operator-facing message."""


def _strip_trailing_sep(raw: str) -> str:
    stripped = raw.rstrip(os.sep)
    return stripped or os.sep


def _refuse_symlink_and_parent(raw: str, label: str) -> Path:
    if not raw or any(ch in raw for ch in ("\t", "\n", "\r", "\0")):
        raise PrepError(f"{label} must be a non-empty path without control characters")
    stripped = _strip_trailing_sep(raw)
    if os.path.islink(stripped):
        raise PrepError(f"{label} must not be a symlink: {stripped}")
    absolute = os.path.abspath(stripped)
    if os.path.islink(absolute):
        raise PrepError(f"{label} must not be a symlink: {absolute}")
    parent = os.path.dirname(absolute) or os.sep
    if os.path.islink(parent):
        raise PrepError(f"{label} parent must not be a symlink: {parent}")
    return Path(absolute)


def _is_strictly_inside(parent_real: str, child_real: str) -> bool:
    if parent_real == child_real:
        return False
    try:
        return os.path.commonpath([parent_real, child_real]) == parent_real
    except ValueError:
        return False


def _is_equal_or_inside(parent_real: str, child_real: str) -> bool:
    if parent_real == child_real:
        return True
    try:
        return os.path.commonpath([parent_real, child_real]) == parent_real
    except ValueError:
        return False


def _require_in_model_roots(path: Path, label: str, roots: list[str]) -> str:
    if not roots:
        raise PrepError(
            "no existing model root found in A770B_MODELS or A770B_MODEL_STORE"
        )
    real = os.path.realpath(str(path))
    if not any(_is_strictly_inside(root, real) for root in roots):
        raise PrepError(
            f"{label} must lie inside a configured model root "
            f"(A770B_MODELS or A770B_MODEL_STORE): {real}"
        )
    return real


def _configured_model_roots() -> list[str]:
    models = os.environ.get("A770B_MODELS")
    store = os.environ.get("A770B_MODEL_STORE")
    return [
        root_real
        for _idx, _kind, _raw, root_real in model_resolve.iter_roots(models, store)
        if root_real is not None
    ]


def _make_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug or not slug[0].isalpha():
        slug = f"strata-{slug}".strip("-")
    return slug[:40]


def _write_private_json(
    path: Path,
    payload: dict,
    *,
    validate_config: bool = False,
) -> None:
    path_str = str(path)
    if os.path.islink(path_str):
        raise PrepError(f"refusing to write a symlink: {path_str}")
    parent = path.parent
    if os.path.islink(str(parent)):
        raise PrepError(f"refusing to write through a symlink: {parent}")
    parent.mkdir(parents=True, exist_ok=True)
    if os.path.islink(str(parent)):
        raise PrepError(f"refusing to write through a symlink: {parent}")
    text = json.dumps(payload, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(parent))
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if validate_config:
            strata_managed.prepare_config(Path(tmp))
        if os.path.islink(path_str):
            raise PrepError(f"refusing to write a symlink: {path_str}")
        os.replace(tmp, path_str)
        os.chmod(path_str, 0o600)
        tmp = ""
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _nearest_existing_dir(path: Path) -> Path:
    current = path
    while not current.exists():
        parent = current.parent
        if parent == current:
            return current
        current = parent
    return current if current.is_dir() else current.parent


def _discover_raw_inputs(raw_dir: Path) -> tuple[Path, Path, Path, list[Path], Path | None]:
    if not raw_dir.exists() or not raw_dir.is_dir():
        raise PrepError(f"--raw-dir is not an existing directory: {raw_dir}")

    entries = sorted(raw_dir.iterdir(), key=lambda p: p.name)
    strata_entries = [p for p in entries if p.name.endswith(".strata")]
    for entry in strata_entries:
        if entry.is_symlink():
            raise PrepError(f"refusing symlinked .strata file: {entry}")
    if not strata_entries:
        raise PrepError(f"no *.strata file found in {raw_dir}")
    if len(strata_entries) > 1:
        names = ", ".join(p.name for p in strata_entries)
        raise PrepError(f"ambiguous *.strata files in {raw_dir}: {names}")
    strata_file = strata_entries[0]
    if not strata_file.is_file():
        raise PrepError(f"*.strata entry is not a regular file: {strata_file}")

    gguf_entries = [p for p in entries if p.name.endswith(".gguf")]
    ple_entries = [p for p in gguf_entries if "-PLE-" in p.name]
    chosen_gguf = ple_entries if ple_entries else gguf_entries
    for entry in chosen_gguf:
        if entry.is_symlink():
            raise PrepError(f"refusing symlinked PLE .gguf file: {entry}")
    if not chosen_gguf:
        raise PrepError(f"no PLE *.gguf file found in {raw_dir}")
    if len(chosen_gguf) > 1:
        names = ", ".join(p.name for p in chosen_gguf)
        raise PrepError(f"ambiguous PLE *.gguf files in {raw_dir}: {names}")
    ple_file = chosen_gguf[0]
    if not ple_file.is_file():
        raise PrepError(f"PLE *.gguf entry is not a regular file: {ple_file}")

    tokenizer_dir = raw_dir / "tokenizer"
    if tokenizer_dir.is_symlink():
        raise PrepError(f"refusing symlinked tokenizer/ directory: {tokenizer_dir}")
    if not tokenizer_dir.is_dir():
        raise PrepError(f"missing tokenizer/ directory in {raw_dir}")

    tok_entries = sorted(tokenizer_dir.iterdir(), key=lambda p: p.name)
    staged_tok_files: list[Path] = []
    for entry in tok_entries:
        if entry.is_symlink():
            raise PrepError(f"refusing symlinked entry in tokenizer/: {entry}")
        if entry.is_file():
            staged_tok_files.append(entry)

    for required in REQUIRED_TOKENIZER_FILES:
        req_path = tokenizer_dir / required
        if req_path.is_symlink():
            raise PrepError(f"refusing symlinked tokenizer file: {req_path}")
        if not req_path.is_file():
            raise PrepError(f"missing {required} in {tokenizer_dir}")

    if strata_managed.is_strata_tokenizer_stub(tokenizer_dir):
        raise PrepError(
            f"tokenizer/ holds a Strata pack stub, not a Hugging Face tokenizer: {tokenizer_dir}"
        )

    tok_gen_cfg = tokenizer_dir / "generation_config.json"
    root_gen_cfg = raw_dir / "generation_config.json"
    gen_cfg_src: Path | None = None
    if tok_gen_cfg.is_symlink():
        raise PrepError(f"refusing symlinked generation_config.json: {tok_gen_cfg}")
    if tok_gen_cfg.is_file():
        gen_cfg_src = tok_gen_cfg
    else:
        if root_gen_cfg.is_symlink():
            raise PrepError(f"refusing symlinked generation_config.json: {root_gen_cfg}")
        if root_gen_cfg.is_file():
            gen_cfg_src = root_gen_cfg

    return strata_file, ple_file, tokenizer_dir, staged_tok_files, gen_cfg_src


def _check_existing_out_dir(out_dir: Path, strata_stem: str) -> None:
    if not out_dir.exists():
        return
    if out_dir.is_symlink():
        raise PrepError(f"refusing symlinked --out-dir: {out_dir}")
    if not out_dir.is_dir():
        raise PrepError(f"--out-dir exists and is not a directory: {out_dir}")

    for name in (
        "tokenizer-compat",
        "pack",
        "profile.bin",
        f"{strata_stem}-main.gguf",
        f"{strata_stem}-main.gguf.part",
        "generation_config.json",
    ):
        target = out_dir / name
        if target.is_symlink():
            raise PrepError(f"refusing symlinked path inside --out-dir: {target}")

    tok_compat = out_dir / "tokenizer-compat"
    if tok_compat.is_dir():
        for entry in sorted(tok_compat.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                raise PrepError(f"refusing symlinked entry inside tokenizer-compat/: {entry}")

    pack_dir = out_dir / "pack"
    if pack_dir.is_dir():
        for entry in sorted(pack_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                raise PrepError(f"refusing symlinked entry inside pack/: {entry}")
        pack_tok = pack_dir / "tokenizer"
        if pack_tok.is_dir():
            for entry in sorted(pack_tok.iterdir(), key=lambda p: p.name):
                if entry.is_symlink():
                    raise PrepError(f"refusing symlinked entry inside pack/tokenizer/: {entry}")


def _engine_bin_from_lock(strata_root: Path) -> Path | None:
    data_dir = os.environ.get("A770B_DATA", "").strip()
    if not data_dir:
        return None
    try:
        lock = engine_state.read_lock(data_dir)
    except (engine_state.EngineLockError, OSError, ValueError):
        return None
    if not isinstance(lock, dict):
        return None
    recipes = lock.get("recipes")
    strata_rec = recipes.get("strata") if isinstance(recipes, dict) else None
    if not isinstance(strata_rec, dict):
        return None
    active = strata_rec.get("active_build")
    builds = strata_rec.get("builds")
    bdata = builds.get(active) if isinstance(active, str) and isinstance(builds, dict) else None
    if not isinstance(bdata, dict):
        return None
    raw_bin = bdata.get("engine_bin")
    if not isinstance(raw_bin, str) or not raw_bin.strip():
        return None
    candidate = Path(raw_bin.strip())
    if not candidate.is_absolute():
        return None
    raw_checkout = bdata.get("checkout_dir")
    if isinstance(raw_checkout, str) and raw_checkout.strip():
        if os.path.realpath(raw_checkout.strip()) != os.path.realpath(str(strata_root)):
            sibling = strata_root.parent / "engine" / "strata"
            if not sibling.is_symlink() and sibling.is_file() and os.access(sibling, os.X_OK):
                sys.stderr.write(
                    f"strata-prep: warning: engines.lock.json checkout_dir {raw_checkout.strip()} "
                    f"differs from A770B_STRATA_ROOT {strata_root}; using {sibling}\n"
                )
                return sibling
            raise PrepError(
                f"engines.lock.json checkout_dir {raw_checkout.strip()} disagrees with "
                f"A770B_STRATA_ROOT {strata_root} and sibling engine {sibling} is unavailable"
            )
    return candidate


def _discover_strata_runtime() -> tuple[Path, Path, Path, Path]:
    raw_root = os.environ.get("A770B_STRATA_ROOT", "").strip()
    raw_python = os.environ.get("A770B_STRATA_PYTHON", "").strip()
    if not raw_root or not raw_python:
        raise PrepError("set A770B_STRATA_ROOT and A770B_STRATA_PYTHON before running strata-prep")
    root = Path(raw_root)
    python = Path(raw_python)
    if not root.is_absolute() or not python.is_absolute():
        raise PrepError("A770B_STRATA_ROOT and A770B_STRATA_PYTHON must be absolute paths")
    if not root.is_dir():
        raise PrepError(f"A770B_STRATA_ROOT is not a directory: {root}")
    if not python.is_file() or not os.access(python, os.X_OK):
        raise PrepError(f"A770B_STRATA_PYTHON is not an executable file: {python}")

    tools_dir = root / "terminal" / "tools"
    if not tools_dir.is_dir():
        raise PrepError(f"Strata tools directory not found at {tools_dir}")

    for script_name in REQUIRED_TOOLS:
        script_path = tools_dir / script_name
        if script_path.is_symlink() or not script_path.is_file():
            raise PrepError(f"missing or symlinked Strata tool script: {script_path}")

    lock_bin = _engine_bin_from_lock(root)
    engine_bin = lock_bin if lock_bin is not None else (root.parent / "engine" / "strata")
    if engine_bin.is_symlink() or not engine_bin.is_file() or not os.access(engine_bin, os.X_OK):
        raise PrepError(f"missing, symlinked, or non-executable Strata engine binary: {engine_bin}")

    return root, python, tools_dir, engine_bin


def _resolve_selector() -> tuple[str | None, str, str | None]:
    strata_sel = os.environ.get("A770B_STRATA_ONEAPI_DEVICE_SELECTOR", "").strip()
    if strata_sel:
        if not _INDEXED_SELECTOR_RE.fullmatch(strata_sel):
            raise PrepError(
                "A770B_STRATA_ONEAPI_DEVICE_SELECTOR must be a single indexed "
                "level_zero:<N> value"
            )
        return strata_sel, "A770B_STRATA_ONEAPI_DEVICE_SELECTOR", None

    global_sel = os.environ.get("A770B_ONEAPI_DEVICE_SELECTOR", "").strip()
    if _INDEXED_SELECTOR_RE.fullmatch(global_sel):
        return global_sel, "A770B_ONEAPI_DEVICE_SELECTOR", None

    detail: str | None = None
    card_id = os.environ.get("A770B_CARD", "").strip()
    gpu_match = os.environ.get("A770B_GPU_MATCH", "").strip()
    if card_id:
        try:
            card_set = cards.load_card_set(Path(__file__).resolve().parents[1] / "config" / "cards.json")
            card = card_set.cards.get(card_id)
            if card and (not gpu_match or card.get("gpu_match") == gpu_match):
                pci = tuple(int(part, 16) for part in card["pci"].split(":"))
                ids = strata_managed.level_zero_pci_ids()
                matches = [idx for idx, dev_pci in enumerate(ids) if dev_pci == pci]
                if len(matches) == 1:
                    return f"level_zero:{matches[0]}", f"Level Zero PCI match ({card['pci']})", None
                if len(matches) > 1:
                    detail = f"multiple Level Zero devices match {card['pci']}: {matches}"
                else:
                    detail = f"no Level Zero device matches {card['pci']}"
        except (OSError, ValueError, KeyError, cards.CardsError) as exc:
            detail = str(exc)

    return None, "unresolved", detail


def _build_commands(
    python: Path,
    tools_dir: Path,
    strata_file: Path,
    ple_file: Path,
    out_dir: Path,
) -> list[tuple[list[str], dict[str, str]]]:
    stem = strata_file.stem
    main_gguf = out_dir / f"{stem}-main.gguf"
    pack_dir = out_dir / "pack"
    profile_bin = out_dir / "profile.bin"
    return [
        (
            [
                str(python),
                str(tools_dir / "qwen4_strata_to_gguf.py"),
                "--strata", str(strata_file),
                "--out", str(main_gguf),
                "--hf-dir", str(out_dir),
                "--ple-gguf", str(ple_file),
            ],
            {"Q4S_ROT": "0"},
        ),
        (
            [
                str(python),
                str(tools_dir / "iq_pack.py"),
                "--gguf", str(main_gguf),
                "--out", str(pack_dir),
                "--compat-bf16",
            ],
            {},
        ),
        (
            [
                str(python),
                str(tools_dir / "qwen4_strata_pack_fix.py"),
                str(pack_dir),
                "--q4s",
                "--strata", str(strata_file),
            ],
            {},
        ),
        (
            [
                str(python),
                str(tools_dir / "extract_qwen4_strp.py"),
                "--strata", str(strata_file),
                "--out", str(profile_bin),
            ],
            {},
        ),
    ]


def _format_gib(byte_count: int) -> str:
    return f"{byte_count / float(1024 ** 3):.2f} GiB"


def _parse_positive_int(raw: str, flag: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{flag} must be a positive integer, got {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"{flag} must be a positive integer, got {raw!r}")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-build.sh strata-prep",
        description="Stage tokenizer files, run Strata pack-prep tools, and write a prepared .strata.json config.",
    )
    parser.add_argument("--raw-dir", required=True, help="Directory holding *.strata, PLE *.gguf, and tokenizer/")
    parser.add_argument("--out-dir", help="Output directory (default: <raw-dir>-prepared)")
    parser.add_argument("--config-out", help="Prepared config path ending in .strata.json")
    parser.add_argument("--candidate-out", help="Optional candidate manifest path outside the project")
    parser.add_argument(
        "--ctx",
        type=lambda raw: _parse_positive_int(raw, "--ctx"),
        default=122880,
        help="Target max context (default: 122880)",
    )
    parser.add_argument("--kv", default="int8", help="KV cache type (default: int8)")
    parser.add_argument(
        "--vram-reserve-mib",
        type=lambda raw: _parse_positive_int(raw, "--vram-reserve-mib"),
        default=3600,
        help="VRAM reserve in MiB (default: 3600)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="Print the preparation plan and exit 0 with zero writes")
    mode.add_argument("--yes", action="store_true", help="Execute the preparation pipeline")
    return parser


def _render_plan(
    *,
    raw_dir: Path,
    out_dir: Path,
    config_out: Path,
    candidate_out: Path | None,
    strata_file: Path,
    ple_file: Path,
    staged_tok_files: list[Path],
    gen_cfg_src: Path | None,
    tok_compat: Path,
    run_cwd: Path,
    engine_bin: Path,
    selector: str | None,
    selector_source: str,
    selector_detail: str | None,
    required_bytes: int,
    free_bytes: int,
    commands: list[tuple[list[str], dict[str, str]]],
    ctx: int,
    kv: str,
    vram_reserve_mib: int,
) -> str:
    sel_text = selector if selector else "<set ONEAPI_DEVICE_SELECTOR>"
    lines = [
        "strata-prep plan:",
        f"  raw_dir:          {raw_dir}",
        f"  out_dir:          {out_dir}",
        f"  config_out:       {config_out}",
    ]
    if candidate_out is not None:
        lines.append(f"  candidate_out:    {candidate_out}")
    lines += [
        f"  strata_file:      {strata_file}",
        f"  ple_file:         {ple_file}",
        f"  engine_bin:       {engine_bin}",
        f"  ctx / kv:         {ctx} / {kv}",
        f"  vram_reserve_mib: {vram_reserve_mib}",
        f"  cwd:              {run_cwd}",
        f"  selector:         {sel_text} ({selector_source})",
        f"  disk estimate:    {_format_gib(required_bytes)} required, {_format_gib(free_bytes)} free",
        f"  stage dir:        {tok_compat}",
        "  staged files:",
    ]
    for path in staged_tok_files:
        lines.append(f"    - {path} -> {tok_compat / path.name}")
    if gen_cfg_src is not None:
        lines.append(f"    - {gen_cfg_src} -> {out_dir / 'generation_config.json'}")
    lines.append("  commands:")
    for idx, (cmd, extra_env) in enumerate(commands, start=1):
        prefix = " ".join(f"{k}={v}" for k, v in extra_env.items())
        body = " ".join(cmd)
        lines.append(f"    {idx}. {prefix + ' ' if prefix else ''}{body}")
    if not selector:
        reason = f" ({selector_detail})" if selector_detail else ""
        lines.append(
            f"  note: could not resolve selector{reason}; set "
            "A770B_STRATA_ONEAPI_DEVICE_SELECTOR=level_zero:<N> before running --yes"
        )
    if not os.environ.get("A770B_STRATA_ENGINE_SHA256", "").strip():
        lines.append(
            "  note: A770B_STRATA_ENGINE_SHA256 is unset; prepare_config validation will be skipped"
        )
    if free_bytes < required_bytes:
        lines.append("  note: insufficient free disk space for --yes")
    return "\n".join(lines) + "\n"


def _build_prepared_config(
    *,
    engine_bin: Path,
    out_dir: Path,
    strata_file: Path,
    ple_file: Path,
    raw_tokenizer_dir: Path,
    run_cwd: Path,
    slug: str,
    selector: str,
    ctx: int,
    kv: str,
    vram_reserve_mib: int,
) -> dict:
    main_gguf = out_dir / f"{strata_file.stem}-main.gguf"
    return {
        "exe": str(engine_bin),
        "args": [
            "--pack", str(out_dir / "pack"),
            "--native", str(main_gguf),
            "--native-dense-gguf", str(main_gguf),
            "--ple-gguf", str(ple_file),
            "--expert-profile", str(out_dir / "profile.bin"),
            "--ple-io", "direct",
            "--expert-cache", "auto",
            "--kv-grow",
            "--prefill", "4096",
            "--kv", kv,
            "--spec", "2",
            "--max-context", str(ctx),
            "--vram-reserve-mib", str(vram_reserve_mib),
        ],
        "cwd": str(run_cwd),
        "tokenizer": str(out_dir / "pack" / "tokenizer"),
        "eval_tokenizer": str(raw_tokenizer_dir),
        "model_name": slug,
        "arch": "qwen4exp_q4_lite",
        "backend": "sycl",
        "parallel": 1,
        "mtp": False,
        "drafting": "off",
        "lib_dirs": [str(engine_bin.parent)],
        "env": {
            "STRATA_PREFILL_CPU_SHARE": "auto",
            "ONEAPI_DEVICE_SELECTOR": selector,
        },
        "effort": "auto",
        "thinking": "on",
        "ui_thinking_written": "on",
    }


def _build_candidate_manifest(
    *,
    slug: str,
    config_out: Path,
    raw_tokenizer_dir: Path,
    ctx: int,
    kv: str,
) -> dict:
    name = f"{slug}-strata"
    if not _CANDIDATE_NAME_RE.fullmatch(name):
        raise PrepError(f"derived candidate name is invalid: {name!r}")
    return {
        "name": name,
        "engine": "strata",
        "model": config_out.name,
        "ctx": ctx,
        "kv": kv,
        "reasoning": "on",
        "eval_tokenizer": str(raw_tokenizer_dir),
    }


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        kv = args.kv.strip()
        if not kv or any(ch in kv for ch in ("\t", "\n", "\r", "\0")):
            raise PrepError("--kv must be a non-empty string without control characters")

        raw_dir = _refuse_symlink_and_parent(args.raw_dir, "--raw-dir")
        out_dir_raw = args.out_dir if args.out_dir is not None else f"{raw_dir}-prepared"
        out_dir = _refuse_symlink_and_parent(out_dir_raw, "--out-dir")
        config_raw = (
            args.config_out
            if args.config_out is not None
            else str(raw_dir.parent / f"{raw_dir.name}.strata.json")
        )
        config_out = _refuse_symlink_and_parent(config_raw, "--config-out")
        if not config_out.name.endswith(".strata.json"):
            raise PrepError(f"--config-out must end in .strata.json: {config_out}")

        candidate_out: Path | None = None
        if args.candidate_out is not None:
            candidate_out = _refuse_symlink_and_parent(args.candidate_out, "--candidate-out")

        project_real = os.path.realpath(str(PROJECT))
        config_real = os.path.realpath(str(config_out))
        if _is_equal_or_inside(project_real, config_real):
            raise PrepError(f"--config-out must be outside A770B_PROJECT: {config_out}")
        candidate_real: str | None = None
        if candidate_out is not None:
            candidate_real = os.path.realpath(str(candidate_out))
            if _is_equal_or_inside(project_real, candidate_real):
                raise PrepError(f"--candidate-out must be outside A770B_PROJECT: {candidate_out}")
            if candidate_real == config_real:
                raise PrepError(
                    f"--candidate-out must not be the same path as --config-out: {candidate_out}"
                )

        roots = _configured_model_roots()
        raw_real = _require_in_model_roots(raw_dir, "--raw-dir", roots)
        out_real = _require_in_model_roots(out_dir, "--out-dir", roots)
        config_real = _require_in_model_roots(config_out, "--config-out", roots)

        if _is_equal_or_inside(raw_real, out_real):
            raise PrepError(f"--out-dir must not be equal to or inside --raw-dir: {out_dir}")

        strata_file, ple_file, tokenizer_dir, staged_tok_files, gen_cfg_src = _discover_raw_inputs(raw_dir)
        _check_existing_out_dir(out_dir, strata_file.stem)
        run_cwd, python, tools_dir, engine_bin = _discover_strata_runtime()
        selector, selector_source, selector_detail = _resolve_selector()

        strata_size = strata_file.stat().st_size
        ple_size = ple_file.stat().st_size
        required_bytes = max(strata_size, math.ceil(1.2 * (strata_size + ple_size)))
        free_bytes = shutil.disk_usage(_nearest_existing_dir(out_dir)).free

        tok_compat = out_dir / "tokenizer-compat"
        commands = _build_commands(python, tools_dir, strata_file, ple_file, out_dir)

        plan_text = _render_plan(
            raw_dir=raw_dir,
            out_dir=out_dir,
            config_out=config_out,
            candidate_out=candidate_out,
            strata_file=strata_file,
            ple_file=ple_file,
            staged_tok_files=staged_tok_files,
            gen_cfg_src=gen_cfg_src,
            tok_compat=tok_compat,
            run_cwd=run_cwd,
            engine_bin=engine_bin,
            selector=selector,
            selector_source=selector_source,
            selector_detail=selector_detail,
            required_bytes=required_bytes,
            free_bytes=free_bytes,
            commands=commands,
            ctx=args.ctx,
            kv=kv,
            vram_reserve_mib=args.vram_reserve_mib,
        )

        if not args.yes:
            sys.stdout.write(plan_text)
            if args.plan:
                return 0
            sys.stderr.write("nothing written; re-run with --yes to execute\n")
            return 2

        if not selector:
            reason = f" ({selector_detail})" if selector_detail else ""
            raise PrepError(
                f"could not resolve ONEAPI_DEVICE_SELECTOR{reason}; set "
                "A770B_STRATA_ONEAPI_DEVICE_SELECTOR=level_zero:<N> before running --yes"
            )
        if free_bytes < required_bytes:
            raise PrepError(
                f"insufficient disk space on {_nearest_existing_dir(out_dir)}: "
                f"{_format_gib(free_bytes)} free, {_format_gib(required_bytes)} required"
            )

        expected_sha = os.environ.get("A770B_STRATA_ENGINE_SHA256", "").strip()
        if expected_sha:
            actual_sha = strata_managed.file_digest(engine_bin)
            if not hmac.compare_digest(actual_sha, expected_sha):
                raise PrepError(
                    f"engine binary {engine_bin} does not match A770B_STRATA_ENGINE_SHA256"
                )
        else:
            sys.stderr.write(
                "strata-prep: warning: A770B_STRATA_ENGINE_SHA256 is unset; "
                "prepare_config validation will be skipped\n"
            )

        out_dir.mkdir(parents=True, exist_ok=True)
        tok_compat.mkdir(parents=True, exist_ok=True)
        _check_existing_out_dir(out_dir, strata_file.stem)
        for src in staged_tok_files:
            if src.is_symlink() or not src.is_file():
                raise PrepError(f"refusing non-regular or symlinked tokenizer file: {src}")
            dest = tok_compat / src.name
            if dest.is_symlink():
                raise PrepError(f"refusing symlinked destination file: {dest}")
            shutil.copy2(src, dest)
        if gen_cfg_src is not None:
            if gen_cfg_src.is_symlink() or not gen_cfg_src.is_file():
                raise PrepError(f"refusing non-regular or symlinked generation_config.json: {gen_cfg_src}")
            dest = out_dir / "generation_config.json"
            if dest.is_symlink():
                raise PrepError(f"refusing symlinked destination file: {dest}")
            shutil.copy2(gen_cfg_src, dest)

        for cmd, extra_env in commands:
            run_env = {**os.environ, **extra_env} if extra_env else None
            proc = subprocess.run(cmd, cwd=str(run_cwd), env=run_env, check=False)
            if proc.returncode != 0:
                sys.stderr.write(
                    f"strata-prep failed at {Path(cmd[1]).name} (exit {proc.returncode})\n"
                )
                return proc.returncode or 1

        slug = _make_slug(raw_dir.name)
        config_doc = _build_prepared_config(
            engine_bin=engine_bin,
            out_dir=out_dir,
            strata_file=strata_file,
            ple_file=ple_file,
            raw_tokenizer_dir=tokenizer_dir,
            run_cwd=run_cwd,
            slug=slug,
            selector=selector,
            ctx=args.ctx,
            kv=kv,
            vram_reserve_mib=args.vram_reserve_mib,
        )
        validate_cfg = bool(os.environ.get("A770B_STRATA_ENGINE_SHA256", "").strip())
        _write_private_json(config_out, config_doc, validate_config=validate_cfg)

        if candidate_out is not None:
            candidate_doc = _build_candidate_manifest(
                slug=slug,
                config_out=config_out,
                raw_tokenizer_dir=tokenizer_dir,
                ctx=args.ctx,
                kv=kv,
            )
            _write_private_json(candidate_out, candidate_doc)

        sys.stdout.write(f"wrote {config_out}\n")
        if candidate_out is not None:
            sys.stdout.write(f"wrote {candidate_out}\n")
        return 0
    except (PrepError, ValueError, OSError) as exc:
        sys.stderr.write(f"strata-prep: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
