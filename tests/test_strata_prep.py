"""Tests for harness/strata_prep.py and local-build.sh strata-prep dispatch."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))

import strata_managed  # noqa: E402
import strata_prep  # noqa: E402

LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"


def _make_hf_tokenizer(tok_dir: Path, *, with_chat_template: bool = True) -> None:
    tok_dir.mkdir(parents=True, exist_ok=True)
    (tok_dir / "tokenizer.json").write_text(
        json.dumps({"version": "1.0", "model": {"type": "BPE", "vocab": {"a": 0}}}),
        encoding="utf-8",
    )
    (tok_dir / "tokenizer_config.json").write_text(
        json.dumps({"tokenizer_class": "PreTrainedTokenizerFast"}),
        encoding="utf-8",
    )
    if with_chat_template:
        (tok_dir / "chat_template.jinja").write_text("{{ messages }}", encoding="utf-8")


def _make_fixture(
    tmp_path: Path,
    *,
    with_root_gen_cfg: bool = True,
    with_tok_gen_cfg: bool = False,
    with_chat_template: bool = True,
    stub_tools: bool = True,
):
    models_root = tmp_path / "models"
    raw_dir = models_root / "qwen-raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / "model-q4.strata").write_bytes(b"strata-bytes")
    (raw_dir / "model-PLE-q8.gguf").write_bytes(b"ple-bytes")
    _make_hf_tokenizer(raw_dir / "tokenizer", with_chat_template=with_chat_template)
    if with_root_gen_cfg:
        (raw_dir / "generation_config.json").write_text(
            json.dumps({"eos_token_id": 2}),
            encoding="utf-8",
        )
    if with_tok_gen_cfg:
        (raw_dir / "tokenizer" / "generation_config.json").write_text(
            json.dumps({"eos_token_id": 7}),
            encoding="utf-8",
        )

    # Real layout: A770B_STRATA_ROOT = <install>/src, tools = <install>/src/terminal/tools,
    # engine = <install>/engine/strata.
    strata_install = tmp_path / "strata-install"
    strata_root = strata_install / "src"
    tools_dir = strata_root / "terminal" / "tools"
    tools_dir.mkdir(parents=True)
    engine_dir = strata_install / "engine"
    engine_dir.mkdir(parents=True)
    engine_bin = engine_dir / "strata"
    engine_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    engine_bin.chmod(0o755)
    engine_sha = hashlib.sha256(engine_bin.read_bytes()).hexdigest()

    log_file = tmp_path / "tool-calls.jsonl"
    if stub_tools:
        for script_name in strata_prep.REQUIRED_TOOLS:
            script = tools_dir / script_name
            script.write_text(
                f"""import json, os, sys
from pathlib import Path
log = Path({str(log_file)!r})
name = Path(__file__).name
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "script": name,
        "argv": args,
        "cwd": os.getcwd(),
        "Q4S_ROT": os.environ.get("Q4S_ROT"),
    }}) + "\\n")
if name == "qwen4_strata_to_gguf.py":
    assert os.environ.get("Q4S_ROT") == "0", f"expected Q4S_ROT=0, got {{os.environ.get('Q4S_ROT')!r}}"
    hf_dir = Path(args[args.index("--hf-dir") + 1])
    for rel in (
        "tokenizer-compat/tokenizer.json",
        "tokenizer-compat/tokenizer_config.json",
        "tokenizer-compat/chat_template.jinja",
        "generation_config.json",
    ):
        assert (hf_dir / rel).is_file(), f"missing {{hf_dir / rel}}"
    out = Path(args[args.index("--out") + 1])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"main-gguf")
elif name == "iq_pack.py":
    assert "--compat-bf16" in args, "iq_pack.py requires --compat-bf16"
    out = Path(args[args.index("--out") + 1])
    tok = out / "tokenizer"
    tok.mkdir(parents=True, exist_ok=True)
    (tok / "vocab.json").write_text("{{}}", encoding="utf-8")
    (tok / "tokenizer.json").write_text(json.dumps({{"model": "gpt2"}}), encoding="utf-8")
elif name == "extract_qwen4_strp.py":
    out = Path(args[args.index("--out") + 1])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"profile-bin")
""",
                encoding="utf-8",
            )

    env = {
        "A770B_MODELS": str(models_root),
        "A770B_MODEL_STORE": "",
        "A770B_STRATA_ROOT": str(strata_root),
        "A770B_STRATA_PYTHON": sys.executable,
        "A770B_STRATA_ENGINE_SHA256": engine_sha,
        "A770B_STRATA_ONEAPI_DEVICE_SELECTOR": "level_zero:1",
        "A770B_ONEAPI_DEVICE_SELECTOR": "level_zero:gpu",
        "A770B_PROJECT": str(ROOT),
    }
    return {
        "models_root": models_root,
        "raw_dir": raw_dir,
        "strata_install": strata_install,
        "strata_root": strata_root,
        "tools_dir": tools_dir,
        "engine_bin": engine_bin,
        "engine_sha": engine_sha,
        "log_file": log_file,
        "env": env,
    }


def _apply_env(monkeypatch, env_map: dict[str, str]) -> None:
    for key in (
        "A770B_MODELS",
        "A770B_MODEL_STORE",
        "A770B_STRATA_ROOT",
        "A770B_STRATA_PYTHON",
        "A770B_STRATA_ENGINE_SHA256",
        "A770B_STRATA_ONEAPI_DEVICE_SELECTOR",
        "A770B_ONEAPI_DEVICE_SELECTOR",
        "A770B_CARD",
        "A770B_GPU_MATCH",
        "A770B_PROJECT",
        "A770B_DATA",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, val in env_map.items():
        monkeypatch.setenv(key, val)


def test_plan_exits_0_and_writes_nothing(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    _apply_env(monkeypatch, fx["env"])
    out_dir = fx["models_root"] / "qwen-out"
    cfg_out = fx["models_root"] / "qwen.strata.json"
    cand_out = tmp_path / "candidate.json"

    rc = strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(out_dir),
        "--config-out", str(cfg_out),
        "--candidate-out", str(cand_out),
        "--vram-reserve-mib", "5120",
        "--plan",
    ])
    captured = capsys.readouterr()
    assert rc == 0
    assert not out_dir.exists()
    assert not cfg_out.exists()
    assert not cand_out.exists()
    assert not fx["log_file"].exists()
    for tool_name in strata_prep.REQUIRED_TOOLS:
        assert tool_name in captured.out
    assert "Q4S_ROT=0" in captured.out
    assert "--compat-bf16" in captured.out
    assert "vram_reserve_mib: 5120" in captured.out
    assert "level_zero:1" in captured.out
    assert "disk estimate:" in captured.out
    assert "chat_template.jinja" in captured.out
    assert f"-> {out_dir / 'generation_config.json'}" in captured.out


def test_default_without_plan_or_yes_exits_2_and_writes_nothing(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    _apply_env(monkeypatch, fx["env"])
    out_dir = fx["models_root"] / "qwen-raw-prepared"
    cfg_out = fx["models_root"] / "qwen-raw.strata.json"

    rc = strata_prep.main(["--raw-dir", str(fx["raw_dir"])])
    captured = capsys.readouterr()
    assert rc == 2
    assert "strata-prep plan:" in captured.out
    assert "re-run with --yes" in captured.err
    assert not out_dir.exists()
    assert not cfg_out.exists()


def test_yes_runs_tools_in_order_and_writes_validated_outputs(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path, with_root_gen_cfg=True, with_tok_gen_cfg=True)
    _apply_env(monkeypatch, fx["env"])
    out_dir = fx["models_root"] / "qwen-prepared"
    cfg_out = fx["models_root"] / "qwen.strata.json"
    cand_out = tmp_path / "cand.json"

    rc = strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(out_dir),
        "--config-out", str(cfg_out),
        "--candidate-out", str(cand_out),
        "--ctx", "65536",
        "--kv", "int8",
        "--vram-reserve-mib", "5120",
        "--yes",
    ])
    captured = capsys.readouterr()
    assert rc == 0, captured.err

    calls = [json.loads(line) for line in fx["log_file"].read_text(encoding="utf-8").splitlines()]
    assert [c["script"] for c in calls] == list(strata_prep.REQUIRED_TOOLS)
    assert all(c["cwd"] == str(fx["strata_root"]) for c in calls)

    strata_file = fx["raw_dir"] / "model-q4.strata"
    ple_file = fx["raw_dir"] / "model-PLE-q8.gguf"
    main_gguf = out_dir / "model-q4-main.gguf"
    pack_dir = out_dir / "pack"
    profile_bin = out_dir / "profile.bin"

    assert calls[0]["Q4S_ROT"] == "0"
    assert calls[0]["argv"] == [
        "--strata", str(strata_file),
        "--out", str(main_gguf),
        "--hf-dir", str(out_dir),
        "--ple-gguf", str(ple_file),
    ]
    assert calls[1]["argv"] == [
        "--gguf", str(main_gguf),
        "--out", str(pack_dir),
        "--compat-bf16",
    ]
    assert calls[2]["argv"] == [
        str(pack_dir),
        "--q4s",
        "--strata", str(strata_file),
    ]
    assert calls[3]["argv"] == [
        "--strata", str(strata_file),
        "--out", str(profile_bin),
    ]

    tok_compat = out_dir / "tokenizer-compat"
    assert (tok_compat / "tokenizer.json").is_file()
    assert (tok_compat / "tokenizer_config.json").is_file()
    assert (tok_compat / "chat_template.jinja").is_file()
    # tokenizer/generation_config.json takes precedence over raw_dir/generation_config.json.
    staged_gen_cfg = json.loads((out_dir / "generation_config.json").read_text(encoding="utf-8"))
    assert staged_gen_cfg == {"eos_token_id": 7}

    assert stat.S_IMODE(cfg_out.stat().st_mode) == 0o600
    cfg = json.loads(cfg_out.read_text(encoding="utf-8"))
    assert cfg["exe"] == str(fx["engine_bin"])
    assert cfg["cwd"] == str(fx["strata_root"])
    assert cfg["lib_dirs"] == [str(fx["engine_bin"].parent)]
    assert cfg["tokenizer"] == str(out_dir / "pack" / "tokenizer")
    assert cfg["eval_tokenizer"] == str(fx["raw_dir"] / "tokenizer")
    assert cfg["env"]["ONEAPI_DEVICE_SELECTOR"] == "level_zero:1"
    assert cfg["arch"] == "qwen4exp_q4_lite"
    assert cfg["parallel"] == 1
    assert cfg["args"][cfg["args"].index("--max-context") + 1] == "65536"
    assert cfg["args"][cfg["args"].index("--vram-reserve-mib") + 1] == "5120"

    _doc, evidence = strata_managed.prepare_config(cfg_out)
    assert evidence["selector"] == "level_zero:1"
    assert evidence["eval_tokenizer"] == str(fx["raw_dir"] / "tokenizer")

    assert stat.S_IMODE(cand_out.stat().st_mode) == 0o600
    cand = json.loads(cand_out.read_text(encoding="utf-8"))
    assert cand["name"] == "qwen-raw-strata"
    assert cand["engine"] == "strata"
    assert cand["model"] == cfg_out.name
    assert cand["ctx"] == 65536
    assert cand["kv"] == "int8"
    assert cand["eval_tokenizer"] == str(fx["raw_dir"] / "tokenizer")


def test_engine_bin_resolved_from_lock(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    alt_dir = tmp_path / "lock-engine"
    alt_dir.mkdir()
    alt_bin = alt_dir / "strata"
    alt_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    alt_bin.chmod(0o755)
    alt_sha = hashlib.sha256(alt_bin.read_bytes()).hexdigest()

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "engines.lock.json").write_text(
        json.dumps({
            "schema": 1,
            "recipes": {
                "strata": {
                    "active_build": "v0.2.38",
                    "builds": {
                        "v0.2.38": {
                            "channel": "tested",
                            "built_at": "2026-12-30T00:00:00Z",
                            "ca_refreshed": False,
                            "engine_bin": str(alt_bin),
                            "engine_sha256": alt_sha,
                        },
                    },
                },
            },
            "accepted_engines": {},
            "checks": {},
        }),
        encoding="utf-8",
    )
    env = dict(fx["env"])
    env["A770B_DATA"] = str(data_dir)
    env["A770B_STRATA_ENGINE_SHA256"] = alt_sha
    _apply_env(monkeypatch, env)

    rc = strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert f"engine_bin:       {alt_bin}" in captured.out


def test_refuses_symlinks_and_containment_violations(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    _apply_env(monkeypatch, fx["env"])

    # Symlinked raw-dir without and with trailing slash
    link_raw = fx["models_root"] / "raw-link"
    link_raw.symlink_to(fx["raw_dir"])
    for target in (str(link_raw), str(link_raw) + "/"):
        assert strata_prep.main(["--raw-dir", target, "--plan"]) == 2
        assert "symlink" in capsys.readouterr().err

    # Symlinked parent of --out-dir
    parent_target = fx["models_root"] / "real-parent"
    parent_target.mkdir()
    parent_link = fx["models_root"] / "parent-link"
    parent_link.symlink_to(parent_target)
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(parent_link / "child"),
        "--plan",
    ]) == 2
    assert "parent must not be a symlink" in capsys.readouterr().err

    # Symlinked out-dir with trailing slash
    real_out = fx["models_root"] / "real-out"
    real_out.mkdir()
    link_out = fx["models_root"] / "out-link"
    link_out.symlink_to(real_out)
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(link_out) + "/",
        "--plan",
    ]) == 2
    assert "symlink" in capsys.readouterr().err

    # Symlink inside --raw-dir (tokenizer file)
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    extra_tok_link = fx["raw_dir"] / "tokenizer" / "extra.json"
    extra_tok_link.symlink_to(secret)
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "symlinked entry in tokenizer/" in capsys.readouterr().err
    extra_tok_link.unlink()

    # Symlinked chat_template.jinja inside --raw-dir/tokenizer/
    chat_tmpl = fx["raw_dir"] / "tokenizer" / "chat_template.jinja"
    saved_chat = chat_tmpl.read_text(encoding="utf-8")
    chat_tmpl.unlink()
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "chat_template.jinja" in capsys.readouterr().err
    chat_tmpl.symlink_to(secret)
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "symlink" in capsys.readouterr().err
    chat_tmpl.unlink()
    chat_tmpl.write_text(saved_chat, encoding="utf-8")

    # Symlink inside existing --out-dir
    existing_out = fx["models_root"] / "existing-out"
    (existing_out / "tokenizer-compat").mkdir(parents=True)
    bad_entry = existing_out / "tokenizer-compat" / "tokenizer.json"
    bad_entry.symlink_to(secret)
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(existing_out),
        "--plan",
    ]) == 2
    assert "symlinked entry inside tokenizer-compat/" in capsys.readouterr().err
    bad_entry.unlink()

    bad_gen = existing_out / "generation_config.json"
    bad_gen.symlink_to(secret)
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(existing_out),
        "--plan",
    ]) == 2
    assert "symlinked path inside --out-dir" in capsys.readouterr().err
    bad_gen.unlink()

    bad_part = existing_out / "model-q4-main.gguf.part"
    bad_part.symlink_to(secret)
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(existing_out),
        "--plan",
    ]) == 2
    assert "model-q4-main.gguf.part" in capsys.readouterr().err
    bad_part.unlink()

    (existing_out / "pack" / "tokenizer").mkdir(parents=True)
    bad_pack_entry = existing_out / "pack" / "weights.bin"
    bad_pack_entry.symlink_to(secret)
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(existing_out),
        "--plan",
    ]) == 2
    assert "symlinked entry inside pack/" in capsys.readouterr().err
    bad_pack_entry.unlink()

    bad_pack_tok = existing_out / "pack" / "tokenizer" / "vocab.json"
    bad_pack_tok.symlink_to(secret)
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(existing_out),
        "--plan",
    ]) == 2
    assert "symlinked entry inside pack/tokenizer/" in capsys.readouterr().err
    bad_pack_tok.unlink()

    # Out-of-root raw-dir
    outside_raw = tmp_path / "outside-raw"
    outside_raw.mkdir()
    assert strata_prep.main(["--raw-dir", str(outside_raw), "--plan"]) == 2
    assert "configured model root" in capsys.readouterr().err

    # --out-dir inside --raw-dir
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(fx["raw_dir"] / "inside"),
        "--plan",
    ]) == 2
    assert "inside --raw-dir" in capsys.readouterr().err

    # --config-out not ending in .strata.json
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--config-out", str(fx["models_root"] / "bad.json"),
        "--plan",
    ]) == 2
    assert ".strata.json" in capsys.readouterr().err

    # --config-out inside PROJECT
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--config-out", str(ROOT / "bad.strata.json"),
        "--plan",
    ]) == 2
    assert "outside A770B_PROJECT" in capsys.readouterr().err

    # --candidate-out inside PROJECT
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--candidate-out", str(ROOT / "bad-candidate.json"),
        "--plan",
    ]) == 2
    assert "outside A770B_PROJECT" in capsys.readouterr().err

    # --candidate-out == --config-out
    same_path = fx["models_root"] / "same.strata.json"
    assert strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--config-out", str(same_path),
        "--candidate-out", str(same_path),
        "--plan",
    ]) == 2
    assert "must not be the same path" in capsys.readouterr().err


def test_refuses_missing_ambiguous_stub_disk_and_invalid_vram_reserve(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    _apply_env(monkeypatch, fx["env"])

    # Invalid --vram-reserve-mib
    with pytest.raises(SystemExit) as excinfo:
        strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--vram-reserve-mib", "0", "--plan"])
    assert excinfo.value.code == 2
    assert "positive integer" in capsys.readouterr().err

    # Ambiguous *.strata
    extra_strata = fx["raw_dir"] / "second.strata"
    extra_strata.write_bytes(b"extra")
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "ambiguous *.strata" in capsys.readouterr().err
    extra_strata.unlink()

    # Ambiguous PLE *.gguf
    extra_ple = fx["raw_dir"] / "second-PLE-q8.gguf"
    extra_ple.write_bytes(b"extra")
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "ambiguous PLE" in capsys.readouterr().err
    extra_ple.unlink()

    # Stub tokenizer
    tok_json = fx["raw_dir"] / "tokenizer" / "tokenizer.json"
    saved_tok = tok_json.read_text(encoding="utf-8")
    tok_json.write_text(json.dumps({"model": "gpt2"}), encoding="utf-8")
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "stub" in capsys.readouterr().err
    tok_json.write_text(saved_tok, encoding="utf-8")

    # Missing tool script
    tool = fx["tools_dir"] / "iq_pack.py"
    saved_tool = tool.read_text(encoding="utf-8")
    tool.unlink()
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "iq_pack.py" in capsys.readouterr().err
    tool.write_text(saved_tool, encoding="utf-8")

    # Insufficient disk space refuses --yes
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: shutil._ntuple_diskusage(100, 99, 1),
    )
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--yes"]) == 2
    assert "insufficient disk space" in capsys.readouterr().err


def test_selector_resolution_fallbacks_and_preserved_error(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    _apply_env(monkeypatch, fx["env"])
    monkeypatch.delenv("A770B_STRATA_ONEAPI_DEVICE_SELECTOR", raising=False)

    # Indexed global A770B_ONEAPI_DEVICE_SELECTOR
    monkeypatch.setenv("A770B_ONEAPI_DEVICE_SELECTOR", "level_zero:0")
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 0
    assert "level_zero:0 (A770B_ONEAPI_DEVICE_SELECTOR)" in capsys.readouterr().out

    # PCI match fallback via strata_managed.level_zero_pci_ids()
    monkeypatch.setenv("A770B_ONEAPI_DEVICE_SELECTOR", "level_zero:gpu")
    monkeypatch.setenv("A770B_CARD", "b70")
    monkeypatch.setattr(
        strata_managed,
        "level_zero_pci_ids",
        lambda: [(0x8086, 0x0000), (0x8086, 0xE223)],
    )
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 0
    assert "level_zero:1 (Level Zero PCI match (8086:e223))" in capsys.readouterr().out

    # Preserved level_zero_pci_ids() error message
    def _boom():
        raise ValueError("clear ZE_AFFINITY_MASK before selecting an indexed Level Zero card")

    monkeypatch.setattr(strata_managed, "level_zero_pci_ids", _boom)
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 0
    plan_out = capsys.readouterr().out
    assert "<set ONEAPI_DEVICE_SELECTOR>" in plan_out
    assert "clear ZE_AFFINITY_MASK" in plan_out

    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--yes"]) == 2
    err_out = capsys.readouterr().err
    assert "clear ZE_AFFINITY_MASK" in err_out
    assert "A770B_STRATA_ONEAPI_DEVICE_SELECTOR" in err_out


def test_lock_checkout_mismatch_falls_back_or_refuses(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    alt_dir = tmp_path / "other-engine"
    alt_dir.mkdir()
    alt_bin = alt_dir / "strata"
    alt_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    alt_bin.chmod(0o755)
    alt_sha = hashlib.sha256(alt_bin.read_bytes()).hexdigest()
    other_checkout = tmp_path / "other-install" / "src"
    other_checkout.mkdir(parents=True)

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "engines.lock.json").write_text(
        json.dumps({
            "schema": 1,
            "recipes": {
                "strata": {
                    "active_build": "v0.2.38",
                    "builds": {
                        "v0.2.38": {
                            "channel": "tested",
                            "built_at": "2026-12-30T00:00:00Z",
                            "ca_refreshed": False,
                            "checkout_dir": str(other_checkout),
                            "engine_bin": str(alt_bin),
                            "engine_sha256": alt_sha,
                        },
                    },
                },
            },
            "accepted_engines": {},
            "checks": {},
        }),
        encoding="utf-8",
    )
    env = dict(fx["env"])
    env["A770B_DATA"] = str(data_dir)
    _apply_env(monkeypatch, env)

    # With sibling engine present, warn and fall back to sibling.
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 0
    captured = capsys.readouterr()
    assert f"engine_bin:       {fx['engine_bin']}" in captured.out
    assert "differs from A770B_STRATA_ROOT" in captured.err

    # Without sibling engine, refuse naming both paths.
    fx["engine_bin"].unlink()
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    err = capsys.readouterr().err
    assert str(other_checkout) in err
    assert str(fx["strata_root"]) in err


def test_failed_prepare_config_preserves_prior_config(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    env = dict(fx["env"])
    env["A770B_STRATA_ENGINE_SHA256"] = "0" * 64  # guaranteed mismatch
    _apply_env(monkeypatch, env)

    out_dir = fx["models_root"] / "qwen-prepared"
    cfg_out = fx["models_root"] / "qwen.strata.json"
    cfg_out.write_text('{"keep": true}\n', encoding="utf-8")

    # Early engine hash check refuses before running converter scripts.
    rc = strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(out_dir),
        "--config-out", str(cfg_out),
        "--yes",
    ])
    captured = capsys.readouterr()
    assert rc == 2
    assert "A770B_STRATA_ENGINE_SHA256" in captured.err
    assert not fx["log_file"].exists()
    assert cfg_out.read_text(encoding="utf-8") == '{"keep": true}\n'

    # Also verify prepare_config failure on temp file preserves prior config.
    env["A770B_STRATA_ENGINE_SHA256"] = fx["engine_sha"]
    _apply_env(monkeypatch, env)

    def _fail_prepare(_path):
        raise ValueError("synthetic prepare_config failure")

    monkeypatch.setattr(strata_managed, "prepare_config", _fail_prepare)
    rc2 = strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(out_dir),
        "--config-out", str(cfg_out),
        "--yes",
    ])
    captured2 = capsys.readouterr()
    assert rc2 == 2
    assert "synthetic prepare_config failure" in captured2.err
    assert cfg_out.read_text(encoding="utf-8") == '{"keep": true}\n'
    leftovers = list(fx["models_root"].glob(".tmp-*"))
    assert leftovers == []


def test_local_build_sh_dispatches_strata_prep(tmp_path):
    fx = _make_fixture(tmp_path)
    data_dir = tmp_path / "data"
    env = dict(os.environ)
    env.update(fx["env"])
    env["A770B_DATA"] = str(data_dir)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")

    help_proc = subprocess.run(
        ["bash", str(LOCAL_BUILD), "strata-prep", "--help"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "--raw-dir" in help_proc.stdout
    assert "--vram-reserve-mib" in help_proc.stdout

    plan_proc = subprocess.run(
        ["bash", str(LOCAL_BUILD), "strata-prep", "--raw-dir", str(fx["raw_dir"]), "--plan"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert plan_proc.returncode == 0, plan_proc.stderr
    assert "strata-prep plan:" in plan_proc.stdout
    assert "level_zero:1" in plan_proc.stdout
    assert not data_dir.exists()
