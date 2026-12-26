#!/usr/bin/env python3
"""List the active card's profiles and the weights no profile names.

Read-only. A listing does not hash a weight, does not download, and does not
write. An estimate of fit is reported. It does not change this command's exit.

The VRAM figures are the ones harness/serve_compose.sh enforces after a load:
llama.cpp stops at A770B_VRAM_CAP_GIB, vLLM at 0.9 of A770B_CARD_VRAM_TOTAL,
SGLang at the card total. Strata has no image; it uses the same cap. Host RAM
is ram_gb_extra against MemTotal from host_memory.read_meminfo. A770B_MEMINFO,
when set, is that file. The default is /proc/meminfo.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from decimal import Decimal
from pathlib import Path

import cards
import engine_check
import engine_state
import host_memory
import model_resolve
import model_transfer
import profiles

FITNESS = {"reading": "not measured", "drafting": "not measured"}
SERVE_LIMITS = "harness/serve_compose.sh"
RAM_SOURCE = "host_memory.read_meminfo"
LISTED_ENGINES = ("llama.cpp", "vllm", "sglang", "strata")


def _decimal(value):
    """A finite number, or None when the value is missing or not numeric."""
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except Exception:
        return None
    if not number.is_finite():
        return None
    return number


def _mem_total_gib(env: dict) -> Decimal | None:
    """Host MemTotal in GiB. A missing line stays unknown and is not treated as zero."""
    path = env.get("A770B_MEMINFO") or "/proc/meminfo"
    info = host_memory.read_meminfo(path)
    kib = info.get("mem_total")
    if not isinstance(kib, int) or isinstance(kib, bool):
        return None
    return Decimal(kib) / Decimal(1024 ** 2)


def fit_rules(env: dict) -> dict:
    """The limit each engine is compared with, and the file that defines it."""
    cap = env.get("A770B_VRAM_CAP_GIB") or ""
    total = env.get("A770B_CARD_VRAM_TOTAL") or ""
    mem = _mem_total_gib(env)
    return {
        "llama.cpp": {
            "limit": "A770B_VRAM_CAP_GIB",
            "source": SERVE_LIMITS,
            "value": cap or None,
        },
        "strata": {
            "limit": "A770B_VRAM_CAP_GIB",
            "source": SERVE_LIMITS,
            "value": cap or None,
            "note": "Strata has no image. It uses the llama.cpp cap.",
        },
        "vllm": {
            "limit": "0.9 * A770B_CARD_VRAM_TOTAL",
            "source": SERVE_LIMITS,
            "value": total or None,
        },
        "sglang": {
            "limit": "A770B_CARD_VRAM_TOTAL",
            "source": SERVE_LIMITS,
            "value": total or None,
        },
        "ram": {
            "limit": "ram_gb_extra against MemTotal",
            "source": RAM_SOURCE,
            "value": None if mem is None else format(mem, "f"),
            "note": "An estimate only reports. It does not refuse the listing.",
        },
    }


def _vram_limit(engine: str, cap: Decimal | None, total: Decimal | None):
    """Return (limit GiB or None, the expression, the source file)."""
    if engine in ("llama.cpp", "strata"):
        return cap, "A770B_VRAM_CAP_GIB", SERVE_LIMITS
    if engine == "vllm":
        if total is None:
            return None, "0.9 * A770B_CARD_VRAM_TOTAL", SERVE_LIMITS
        return Decimal("0.9") * total, "0.9 * A770B_CARD_VRAM_TOTAL", SERVE_LIMITS
    if engine == "sglang":
        return total, "A770B_CARD_VRAM_TOTAL", SERVE_LIMITS
    return None, "", ""


def _fit(prof: dict, env: dict) -> tuple[list[str], bool]:
    """Reasons about fit, and whether the row is over a known limit.

    A missing input is named and is not treated as over the limit. Equality fits.
    """
    engine = engine_check._engine_of(prof)
    cap = _decimal(env.get("A770B_VRAM_CAP_GIB"))
    total = _decimal(env.get("A770B_CARD_VRAM_TOTAL"))
    reasons: list[str] = []
    over = False
    limit, expression, source = _vram_limit(engine, cap, total)
    if "vram_gib_after_load" not in prof:
        reasons.append("fit not estimated: vram_gib_after_load is absent")
    else:
        used = _decimal(prof.get("vram_gib_after_load"))
        if used is None:
            reasons.append("fit not estimated: vram_gib_after_load is not a number")
        elif limit is None:
            label = expression or "the VRAM limit"
            reasons.append(f"fit not estimated: {label} is unset ({source})")
        elif used > limit:
            over = True
            reasons.append(
                f"vram_gib_after_load {used} GiB is above the {engine} limit "
                f"{limit} GiB ({expression} from {source})"
            )
    skip_ram = (
        engine in profiles.NO_HOST_BUFFER_ENGINES and "ram_gb_extra" not in prof
    )
    if not skip_ram:
        if "ram_gb_extra" not in prof:
            reasons.append("fit not estimated: ram_gb_extra is absent")
        else:
            ram = _decimal(prof.get("ram_gb_extra"))
            mem = _mem_total_gib(env)
            if ram is None:
                reasons.append("fit not estimated: ram_gb_extra is not a number")
            elif mem is None:
                reasons.append(
                    "fit not estimated: MemTotal was not read (host_memory.read_meminfo)"
                )
            elif ram > mem:
                over = True
                reasons.append(
                    f"ram_gb_extra {ram} GiB is above MemTotal {mem} GiB "
                    "(host_memory.read_meminfo). The estimate does not refuse this listing."
                )
    return reasons, over


def _weight_place(model, models: str | None, store: str | None) -> str:
    """working, store, or absent. An empty expected hash set does not read the file."""
    if not isinstance(model, str) or not model:
        return "absent"
    try:
        found = model_resolve.locate(model, models or "", store or "", set(), [])
    except model_resolve.ResolveError:
        return "absent"
    path = found.path
    if not path or not os.path.exists(path):
        return "absent"
    return model_resolve.path_place(path, models, store)


def _can_fetch(name: str, prof: dict) -> bool:
    """True when the row's artifact is complete enough for fetch to plan a download."""
    if model_transfer._artifact_problems(name, prof):
        return False
    artifact = prof.get("artifact")
    if not isinstance(artifact, dict):
        return False
    if artifact.get("repo") == "local":
        return False
    return True


def _assess(name: str, env: dict):
    """The engine situation, or None when the lock cannot be read. No hash is written."""
    try:
        return engine_check.assess(name, env, hash_write=False), ""
    except engine_check.CheckError as exc:
        return None, f"engine state could not be read: {exc}"
    except engine_state.EngineStateError as exc:
        return None, str(exc)


def _model_var(name: str) -> str:
    """A770B_<PROFILE>_MODEL, the same spelling a770b_profile_var uses."""
    return model_resolve.profile_env_name(name, "MODEL")


def _resolved_model(name: str, prof: dict, env: dict) -> tuple[str, str]:
    """The model serve and doctor open, and the override variable when it differs.

    env.sh exports A770B_<PROFILE>_MODEL from the row only when that variable is
    unset. A value already in the environment is the file serve loads. It is
    labelled when it is not the row's model. It does not refuse the row.
    """
    registry = prof.get("model") if isinstance(prof.get("model"), str) else ""
    override = env.get(_model_var(name)) or ""
    if not isinstance(override, str):
        override = ""
    override = override.strip()
    if override and override != registry:
        return override, _model_var(name)
    if override:
        return override, ""
    return registry, ""


def _row_recipe(prof: dict) -> str:
    """engine_tested.recipe, the recipe report's profile record carries."""
    tested = prof.get("engine_tested") if isinstance(prof.get("engine_tested"), dict) else {}
    recipe = tested.get("recipe") if isinstance(tested.get("recipe"), str) else ""
    return recipe


def _opened_model(model: str, env: dict) -> str:
    """The path report opens, or "" when the name cannot be resolved."""
    if not isinstance(model, str) or not model:
        return ""
    try:
        return model_resolve.locate(
            model, env.get("A770B_MODELS"), env.get("A770B_MODEL_STORE"), set(), [],
        ).path
    except model_resolve.ResolveError:
        return ""


_IMAGE_VARS = {"A770B_LLAMA_IMAGE", "A770B_VLLM_IMAGE", "A770B_SGLANG_IMAGE"}
_IMAGE_VAR_FOR = {"vulkan": "A770B_LLAMA_IMAGE", "sycl": "A770B_LLAMA_IMAGE",
                  "vllm": "A770B_VLLM_IMAGE", "sglang": "A770B_SGLANG_IMAGE"}


def _image_absent(item: str) -> str:
    """The image name in a 'not present locally' reason, or ""."""
    prefix, suffix = "image ", " is not present locally"
    if item.startswith(prefix) and item.endswith(suffix):
        return item[len(prefix):-len(suffix)]
    return ""


def _unset_groups(reasons: list[str]) -> tuple[list[tuple[str, list[str]]], list[str], list[str]]:
    """Device settings, bare variables, and image variables named as unset."""
    files: list[tuple[str, list[str]]] = []
    bare: list[str] = []
    images: list[str] = []
    for item in reasons:
        marker = " or the environment: "
        single = " is not set in "
        if marker in item and item.startswith("not set in "):
            file, names = item.split(marker, 1)
            file = file[len("not set in "):]
            found = [part.strip().rstrip(",") for part in names.split(",") if part.strip()]
        elif single in item and item.endswith(" or the environment"):
            name, file = item.split(single, 1)
            file = file[: -len(" or the environment")]
            found = [name.strip()]
        elif " is not set" in item:
            name = item.split(" is not set", 1)[0].strip()
            if name in _IMAGE_VARS:
                images.append(name)
            elif name.startswith("A770B_"):
                bare.append(name)
            continue
        else:
            continue
        kept = [name for name in found if name not in _IMAGE_VARS]
        images.extend(name for name in found if name in _IMAGE_VARS)
        if kept:
            files.append((file, kept))
    return files, bare, images


def _setting_clause(files: list[tuple[str, list[str]]], bare: list[str]) -> str:
    parts = [f"set {', '.join(names)} in {file}" for file, names in files]
    parts += [f"set {name}" for name in bare]
    return "; ".join(parts)


def _image_unusable(reasons: list[str]) -> bool:
    return any(_image_absent(item) or "serve refuses it" in item for item in reasons)


def _unusable_image_action(resolved: dict, recipe: str, name: str, profiles_file: str) -> str:
    """What to do with the image resolve_image chose. A pull is not run."""
    source = resolved.get("source") or ""
    image = resolved.get("image") or "the image"
    var = resolved.get("var") or "the image variable"
    use_recipe = resolved.get("recipe") or recipe
    build = f"local-build.sh engine build {use_recipe}" if use_recipe else "local-build.sh engine build"
    if source == "env":
        return f"pull {image} or unset {var}. A pull is your decision."
    if source == "lock":
        active = resolved.get("build_id") or ""
        return f"{build} --build {active}" if active else build
    if source == "row":
        where = profiles_file or "the registry"
        return f"{build} or correct the pin, vllm_image of {name} in {where}"
    if source == "legacy":
        where = resolved.get("env_file") or "the env file"
        return f"{build} or correct the pin, {var} in {where}"
    return f"pull {image} or unset {var}. A pull is your decision."


def _engine_next(reasons: list[str], recipe: str, has_build: bool, _backend: str,
                 resolved: dict | None = None, name: str = "", profiles_file: str = "") -> str:
    """The next line for a needs-engine row. A pull is not run.

    An unusable image follows resolve_image's source, for a missing image and
    for one serve refuses. A missing setting and a missing image are both named.
    ``engine build`` without a source is only the case with no image and no build.
    """
    for item in reasons:
        if "could not list images" in item:
            return "Next: start docker"
    for item in reasons:
        if "is not on PATH" in item:
            command = item.split(" is not on PATH", 1)[0].strip() or "docker"
            return f"Next: put {command} on PATH"
    files, bare, image_names = _unset_groups(reasons)
    setting = _setting_clause(files, bare)
    if _image_unusable(reasons):
        action = _unusable_image_action(resolved or {}, recipe, name, profiles_file)
        return f"Next: {action}; {setting}" if setting else f"Next: {action}"
    for item in reasons:
        if "prepared config refused" in item or "could not be read as a JSON object" in item:
            return "Next: none applies; regenerate the Strata config on this host."
    build = ""
    if image_names and not has_build:
        build = f"local-build.sh engine build {recipe}" if recipe else "local-build.sh engine build"
    parts = [part for part in (setting, build) if part]
    if parts:
        return "Next: " + "; ".join(parts)
    return "Next: local-build.sh report"


def _engine_from_candidate(path: str, root_real: str | None = None) -> str:
    """Engine for a weight no profile names. A strata file or directory is strata.
    Any other directory is vllm. A GGUF file is llama.cpp."""
    if not path:
        return "llama.cpp"
    base = os.path.basename(path.rstrip(os.sep)).lower()
    if base.endswith(".strata.json") or base.endswith(".strata"):
        return "strata"
    if os.path.isdir(path):
        try:
            names = os.listdir(path)
        except OSError:
            names = []
        markers = [
            os.path.join(path, name)
            for name in names
            if name.lower().endswith((".strata", ".strata.json"))
        ]
        if "native_experts.txt" in names:
            markers.append(os.path.join(path, "native_experts.txt"))
        if "pack" in names:
            markers.append(os.path.join(path, "pack", "native_experts.txt"))
        if markers:
            bound = root_real if root_real else os.path.realpath(path)
            for marker in markers:
                if (
                    model_resolve._inside(bound, os.path.realpath(marker))
                    and os.path.isfile(marker)
                ):
                    return "strata"
        return "vllm"
    return "llama.cpp"


def _strata_config_hint(path: str) -> tuple[int, bool]:
    """Read (ctx, has_non_stub_tokenizer) from a prepared .strata.json config."""
    ctx = 32768
    has_tok = False
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ctx, has_tok
    if not isinstance(doc, dict):
        return ctx, has_tok
    args = doc.get("args")
    if isinstance(args, list):
        try:
            import strata_managed

            args = strata_managed.split_joined_args(args)
        except Exception:
            pass
        i = 0
        while i < len(args):
            item = args[i]
            if not isinstance(item, str):
                i += 1
                continue
            val = None
            if item == "--max-context" and i + 1 < len(args) and isinstance(args[i + 1], str):
                val = args[i + 1]
                i += 2
            elif item.startswith("--max-context="):
                val = item.split("=", 1)[1]
                i += 1
            else:
                i += 1
                continue
            if val and val.isdigit() and int(val) > 0:
                ctx = int(val)
                break
    tok = doc.get("eval_tokenizer")
    if not (isinstance(tok, str) and tok.strip()):
        tok = doc.get("tokenizer")
    if isinstance(tok, str) and tok.strip():
        try:
            import strata_managed

            has_tok = not strata_managed.is_strata_tokenizer_stub(tok.strip())
        except Exception:
            has_tok = False
    return ctx, has_tok


def _next_command(state: str, name: str, prof: dict, recipe: str, model: str, sit=None,
                  blocked: list[str] | None = None, resolved: dict | None = None,
                  profiles_file: str = "", root_real: str | None = None) -> str:
    """The command that moves this state. Every state names one."""
    engine = (
        engine_check._engine_of(prof)
        if prof
        else _engine_from_candidate(model, root_real=root_real)
    )
    if engine not in LISTED_ENGINES:
        engine = "llama.cpp"
    if state == "needs engine":
        backend = prof.get("backend") if isinstance(prof, dict) else ""
        if not isinstance(backend, str) or not backend:
            backend = "vulkan"
        return _engine_next(
            blocked or [], recipe, bool((sit or {}).get("build")) if isinstance(sit, dict) else False,
            backend, resolved, name, profiles_file,
        )
    if state == "needs check":
        found = sit.get("check") if isinstance(sit, dict) else None
        if isinstance(found, dict) and found.get("status") == "failed":
            tested_row = sit.get("tested") if isinstance(sit.get("tested"), dict) else {}
            tested = tested_row.get("build") or ""
            use_recipe = sit.get("recipe") or recipe
            lines = []
            if use_recipe and tested:
                lines.append(f"Next: local-build.sh engine build {use_recipe} --build {tested}")
            lines.append(f"Next: local-build.sh serve {name} --override-check")
            return "\n".join(lines)
        return f"Next: local-build.sh check {name}"
    if state == "in storage":
        return f"Next: local-build.sh swap in {name}"
    if state == "downloadable":
        return f"Next: local-build.sh fetch {name}"
    if state == "not downloadable":
        return f"Next: set {_model_var(name)} to a readable file"
    if state == "not eligible":
        cmd = f"Next: local-build.sh qualify start --engine {engine} --model {name}"
        if profiles_file:
            cmd += f" --profiles-file {shlex.quote(profiles_file)}"
        return cmd
    if state == "qualify only":
        if prof:
            cmd = f"Next: local-build.sh qualify start --engine {engine} --model {name}"
            if profiles_file:
                cmd += f" --profiles-file {shlex.quote(profiles_file)}"
            return cmd
        shown = model or name
        cleaned = shown.rstrip("/") or shown
        if shown.lower().endswith(".strata.json"):
            if (
                not os.path.islink(cleaned)
                and os.path.isfile(shown)
                and (not root_real or model_resolve._inside(root_real, os.path.realpath(shown)))
            ):
                ctx, has_tok = _strata_config_hint(shown)
                cmd = (
                    f"Next: local-build.sh qualify start --engine strata "
                    f"--model {shlex.quote(os.path.realpath(shown))} --ctx {ctx}"
                )
                if not has_tok:
                    cmd += " --tokenizer <hf-tokenizer-dir>"
                return cmd
            return (
                "Next: prepare a .strata.json config and candidate manifest, "
                "then run local-build.sh qualify start --candidate <candidate.json>"
            )
        if engine == "strata":
            return (
                "Next: prepare a .strata.json config and candidate manifest, "
                "then run local-build.sh qualify start --candidate <candidate.json>"
            )
        if engine == "llama.cpp":
            return (
                f"Next: local-build.sh qualify start --engine llama.cpp --model {shlex.quote(shown)} "
                "--ctx <ctx> --backend <vulkan|sycl> --tokenizer <hf-tokenizer-dir>"
            )
        return (
            "Next: write a candidate manifest and run "
            "local-build.sh qualify start --candidate <candidate.json>"
        )
    if state == "does not fit":
        # The estimate reports the limit. No command changes it, and serve is not one.
        return "Next: none applies. The recorded use is over this mode's limit."
    if state == "ready":
        return f"Next: local-build.sh serve {name}"
    return "Next: local-build.sh report"


def _row(name: str, state: str, reasons: list[str], needs: list[str], label: str) -> dict:
    return {
        "name": name,
        "state": state,
        "reasons": reasons,
        "needs": needs,
        "fitness": dict(FITNESS),
        "engine_label": label,
    }


def _numeric_8k(block) -> int | float | None:
    """The 8k rate when it is a number. A bool, null, or missing key is None."""
    if not isinstance(block, dict) or "8k" not in block:
        return None
    value = block.get("8k")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _measured_summary(prof: dict) -> dict:
    """Window, 8k speed, and suite counts already recorded on the row.

    Absent figures are left out, or stored as None. Nothing here is estimated.
    """
    extra: dict = {}
    ctx = prof.get("ctx")
    if isinstance(ctx, int) and not isinstance(ctx, bool):
        extra["ctx"] = ctx
    useful = prof.get("useful_ctx")
    if isinstance(useful, int) and not isinstance(useful, bool):
        extra["useful_ctx"] = useful
    speed = prof.get("speed")
    if isinstance(speed, dict) and (
        isinstance(speed.get("decode_tps"), dict) or isinstance(speed.get("prefill_tps"), dict)
    ):
        extra["speed_8k"] = {
            "decode_tps": _numeric_8k(speed.get("decode_tps")),
            "prefill_tps": _numeric_8k(speed.get("prefill_tps")),
        }
    suite = prof.get("suite")
    if isinstance(suite, dict):
        passed, runs = profiles._suite_pass_counts(suite)
        instrument = prof.get("instrument") or suite.get("instrument") or ""
        if not isinstance(instrument, str):
            instrument = ""
        extra["suite"] = {"passed": passed, "runs": runs, "instrument": instrument}
    return extra


def _rate_text(value) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—"
    number = float(value)
    if number.is_integer():
        return f"{int(number):,}"
    return f"{number:,.1f}"


def _useful_text(useful: int) -> str:
    """A window under 1,000 tokens is that count. A longer one is thousands."""
    if useful < 1000:
        return f"useful {useful:,}"
    return f"useful ~{useful // 1000}k"


def _summary_suffix(row: dict) -> str:
    """Compact measured figures for one profiled row. An empty row adds nothing."""
    parts: list[str] = []
    ctx = row.get("ctx")
    useful = row.get("useful_ctx")
    has_ctx = isinstance(ctx, int) and not isinstance(ctx, bool)
    has_useful = isinstance(useful, int) and not isinstance(useful, bool)
    if has_ctx and has_useful:
        parts.append(f"ctx {ctx:,} ({_useful_text(useful)})")
    elif has_ctx:
        parts.append(f"ctx {ctx:,}")
    elif has_useful:
        parts.append(_useful_text(useful))
    speed = row.get("speed_8k")
    if isinstance(speed, dict):
        decode = speed.get("decode_tps")
        prefill = speed.get("prefill_tps")
        decode_missing = isinstance(decode, bool) or not isinstance(decode, (int, float))
        prefill_missing = isinstance(prefill, bool) or not isinstance(prefill, (int, float))
        if decode_missing and prefill_missing:
            parts.append("8k speed not measured")
        elif decode_missing:
            parts.append(f"8k decode — / prefill {_rate_text(prefill)} tok/s")
        elif prefill_missing:
            parts.append(f"8k decode {_rate_text(decode)} / — tok/s")
        else:
            parts.append(f"8k decode {_rate_text(decode)} / prefill {_rate_text(prefill)} tok/s")
    suite = row.get("suite")
    if isinstance(suite, dict):
        passed = suite.get("passed")
        runs = suite.get("runs")
        if (
            isinstance(passed, int) and not isinstance(passed, bool)
            and isinstance(runs, int) and not isinstance(runs, bool)
        ):
            parts.append(f"suite {passed}/{runs}")
    if not parts:
        return ""
    return " · " + " · ".join(parts)


def classify_profile(name: str, prof: dict, env: dict, judge=None) -> dict:
    """One profile row. The state is the highest matching gate. reasons keeps each one.

    Ready requires the same per-row result as ``report``: no missing weights and
    no reason from ``ServeJudge.blocks``. The check gate is still
    engine_check.decide for a serve that does not accept or override.
    """
    reasons: list[str] = []
    needs: list[str] = []
    if not profiles._builder_class(prof):
        reasons.append("the task bar is not met")
        needs.append("kit")
    fit_reasons, over = _fit(prof, env)
    reasons.extend(fit_reasons)
    if over:
        needs.append("fit")
    model, override_var = _resolved_model(name, prof, env)
    if override_var:
        reasons.append(f"{override_var} overrides the profile's model")
    engine = engine_check._engine_of(prof)
    sit, note = _assess(name, env)
    label = ""
    proceed = True
    refusal = ""
    if sit is not None:
        proceed, label, refusal = engine_check.decide(
            sit, intent="serve", accept=False, override=False, attached=False,
        )
    elif note:
        proceed = False
        refusal = note
    else:
        sit = {}
    recipe = ""
    if isinstance(sit, dict):
        recipe = sit.get("recipe") or ""
    if not recipe:
        recipe = engine_check._recipe_of(prof, env)
    place = _weight_place(model, env.get("A770B_MODELS"), env.get("A770B_MODEL_STORE"))
    if place == "working":
        weight = "ready"
        reasons.append("weights are in a working directory")
    elif place == "outside":
        weight = "ready"
        reasons.append("weights are outside every configured directory")
    elif place == "store":
        weight = "in storage"
        reasons.append("weights are only in storage")
        needs.append("weights")
    elif _can_fetch(name, prof):
        weight = "downloadable"
        reasons.append("the artifact can be fetched")
        needs.append("weights")
    else:
        weight = "not downloadable"
        reasons.append("weights are absent and the artifact cannot be fetched")
        needs.append("weights")
    if judge is None:
        import report
        judge = report.ServeJudge.from_env(env)
    opened = _opened_model(model, env)
    block = judge.blocks({
        "name": name,
        "engine": engine,
        "backend": prof.get("backend") or "vulkan",
        "model": opened,
        "image": prof.get("vllm_image") if isinstance(prof.get("vllm_image"), str) else "",
        "recipe": _row_recipe(prof),
    })
    reasons.extend(block["reasons"])
    # An unusable engine outranks a missing weight. The weight reason stays.
    # report still files missing weights under weights_missing, so the row is
    # not ready either way.
    if block["reasons"]:
        needs.append("engine")
    no_image = any(
        "is not set in" in item or "is not present locally" in item or "could not list images" in item
        for item in block["reasons"]
    )
    if ("engine" in needs or no_image) and recipe and not (sit or {}).get("build"):
        reasons.append(f"recipe {recipe} has no active build")
    if not proceed and refusal:
        # decide's refusal already names check, qualify, engine build and serve.
        # A failed check must stay "check failed", not "not checked".
        reasons.append(refusal)
    if not profiles._builder_class(prof):
        state = "not eligible"
    elif over:
        state = "does not fit"
    elif "engine" in needs:
        state = "needs engine"
    elif place in ("working", "outside") and not proceed:
        state = "needs check"
        needs.append("check")
    else:
        state = weight
    if state == "ready":
        needs = []
    reasons.append(_next_command(
        state, name, prof, recipe, model, sit, blocked=list(reasons),
        resolved=block.get("resolved") if isinstance(block, dict) else {},
        profiles_file=env.get("A770B_PROFILES_FILE") or "",
    ))
    row = _row(name, state, _flatten(reasons), needs, label)
    row.update(_measured_summary(prof))
    return row


def _flatten(items: list[str]) -> list[str]:
    found: list[str] = []
    for item in items:
        for line in str(item).splitlines():
            text = line.strip()
            if text:
                found.append(text)
    return found


def menu_fields(name: str, prof: dict, env: dict, judge=None) -> dict:
    """needs, state and fitness for one eligible menu row."""
    row = classify_profile(name, prof, env, judge=judge)
    return {"needs": row["needs"], "state": row["state"], "fitness": row["fitness"]}


def env_for_menu(file_path: str, data_dir: str) -> dict:
    """The environment a menu classification reads. The lock is the passed data dir."""
    env = dict(os.environ)
    if file_path:
        env["A770B_PROFILES_FILE"] = str(file_path)
    if data_dir:
        env["A770B_DATA"] = data_dir
    else:
        env.pop("A770B_DATA", None)
    return env


def private_basename(path: str, card: str, mode: str, project: str) -> str:
    """The file's base name when it is not the shipped registry, else ""."""
    return profiles.private_registry_name(path, card, mode, project)


def _load_profiles(path: str) -> tuple[dict, str]:
    if not path or not Path(path).is_file():
        return {}, ""
    data, err = profiles._load(Path(path))
    if err:
        return {}, err
    rows = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        return {}, f"{path} has no profiles object"
    return rows, ""


def _local_card_without_shipped_rows(env: dict) -> bool:
    """True when the active card is only in the local overlay and has no shipped file."""
    card = env.get("A770B_CARD") or ""
    mode = env.get("A770B_CARD_MODE") or ""
    project = env.get("A770B_PROJECT") or ""
    if not card or not mode or not project:
        return False
    shipped_cards = Path(project) / "config" / "cards.json"
    config_home = env.get("XDG_CONFIG_HOME") or None
    try:
        loaded = cards.load_card_set(shipped_cards, config_home=config_home)
    except cards.CardsError:
        return False
    if card in loaded.shipped_ids or card not in loaded.cards:
        return False
    shipped = Path(project) / "config" / "registry" / f"{card}.{mode}.json"
    return not shipped.is_file()


def _suggestions(env: dict, already: set[str]) -> list[dict]:
    """Shipped profiles of this mode that can be qualified on a card with no shipped rows.

    A row whose recorded VRAM is over this card's known limit is left out. A missing
    limit keeps the row and says the fit was not estimated. The state stays qualify only.
    """
    project = env.get("A770B_PROJECT") or ""
    mode = env.get("A770B_CARD_MODE") or ""
    if not project or not mode:
        return []
    found = []
    registry = Path(project) / "config" / "registry"
    for path in sorted(registry.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("mode") != mode:
            continue
        profiles_doc = data.get("profiles")
        if not isinstance(profiles_doc, dict):
            continue
        source = str(data.get("card") or "")
        for name in sorted(profiles_doc):
            prof = profiles_doc[name]
            if not isinstance(prof, dict) or name in already:
                continue
            engine = engine_check._engine_of(prof)
            if engine not in LISTED_ENGINES:
                continue
            fit_reasons, over = _fit(prof, env)
            if over:
                continue
            model = prof.get("model") if isinstance(prof.get("model"), str) else ""
            reasons = [
                "no shipped row for this card; the profile is not measured here",
            ]
            reasons.extend(item for item in fit_reasons if item.startswith("fit not estimated"))
            reasons.append(_next_command("qualify only", name, prof, "", model, profiles_file=str(path)))
            row = _row(name, "qualify only", reasons, ["qualify"], "")
            row["source_card"] = source
            row["path"] = model
            found.append(row)
    found.sort(key=lambda item: (item.get("source_card") or "", item["name"]))
    return found


def _used_paths(rows: dict, env: dict) -> set[str]:
    """Real paths of profile weights that are present. Nothing is hashed."""
    used = set()
    models = env.get("A770B_MODELS")
    store = env.get("A770B_MODEL_STORE")
    for name, prof in rows.items():
        if not isinstance(prof, dict):
            continue
        model, _var = _resolved_model(name, prof, env)
        if _weight_place(model, models, store) == "absent":
            continue
        try:
            found = model_resolve.locate(model, models or "", store or "", set(), [])
        except model_resolve.ResolveError:
            continue
        if found.path and os.path.exists(found.path):
            used.add(os.path.realpath(found.path))
    return used


_TOKENIZER_NAMES = {"tokenizer.json", "tokenizer_config.json"}
_WEIGHT_WALK_DEPTH = 2


def _is_weight_filename(name: str) -> bool:
    lower = name.lower()
    if lower.endswith(".strata.json"):
        return True
    return lower.endswith((".safetensors", ".bin", ".pt", ".gguf", ".strata", ".index.json"))


def _dir_markers(directory: str, depth: int = 0) -> tuple[bool, bool]:
    """(has tokenizer file, has weight file). Direct entries are checked before children."""
    has_tokenizer = False
    has_weight = False
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return False, False
    children = []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            continue
        if is_dir:
            children.append(entry.path)
            continue
        if entry.name in _TOKENIZER_NAMES:
            has_tokenizer = True
        elif _is_weight_filename(entry.name):
            has_weight = True
        if has_tokenizer and has_weight:
            return True, True
    if has_weight or depth >= _WEIGHT_WALK_DEPTH:
        return has_tokenizer, has_weight
    for child in children:
        child_tokenizer, child_weight = _dir_markers(child, depth + 1)
        has_tokenizer = has_tokenizer or child_tokenizer
        has_weight = has_weight or child_weight
        if has_tokenizer and has_weight:
            return True, True
    return has_tokenizer, has_weight


def _is_tokenizer_only(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    has_tokenizer, has_weight = _dir_markers(path)
    return has_tokenizer and not has_weight


def _is_auxiliary_gguf(path: str) -> bool:
    base = os.path.basename(path).lower()
    return base.endswith(".gguf") and (base.startswith("mmproj-") or base.startswith("mtp-"))


_SIGNATURE_DEPTH = 8
_SIGNATURE_MAX_DIRS = 256


def _path_signature(path: str):
    """Size metadata that tells two same-named weights apart. No file is hashed.

    None means a size could not be read. The caller then keeps the candidate.
    """
    try:
        if os.path.isfile(path):
            match = model_resolve.SHARD_RE.search(os.path.basename(path))
            if match:
                shards = model_resolve._shard_set(path)
                return (
                    "shards",
                    int(match.group(2)),
                    tuple((os.path.basename(item), os.path.getsize(item)) for item in shards),
                )
            return ("file", os.path.getsize(path))
        if os.path.isdir(path):
            return ("dir", tuple(sorted(_directory_sizes(path))))
    except OSError:
        return None
    return None


def _directory_sizes(path: str) -> list[tuple[str, int]]:
    """Relative file names and sizes under path, following links. Raises OSError."""
    items: list[tuple[str, int]] = []
    in_stack: set[str] = set()
    dirs_visited = 0

    def walk(directory: str, depth: int) -> None:
        nonlocal dirs_visited
        real = os.path.realpath(directory)
        if real in in_stack:
            raise OSError(directory)
        dirs_visited += 1
        if dirs_visited > _SIGNATURE_MAX_DIRS:
            raise OSError(directory)
        if depth > _SIGNATURE_DEPTH:
            raise OSError(directory)
        in_stack.add(real)
        try:
            with os.scandir(directory) as it:
                ordered = sorted(it, key=lambda e: e.name)
            for entry in ordered:
                if entry.name.startswith("."):
                    continue
                if entry.is_symlink() and not os.path.exists(entry.path):
                    raise OSError(entry.path)
                if entry.is_dir(follow_symlinks=True):
                    walk(entry.path, depth + 1)
                    continue
                if entry.is_file(follow_symlinks=True):
                    relative = os.path.relpath(entry.path, path).replace(os.sep, "/")
                    items.append((relative, os.path.getsize(entry.path)))
        finally:
            in_stack.remove(real)

    walk(path, 0)
    return items


def _working_roots(models: str | None) -> list[str]:
    roots: list[str] = []
    seen: set[str] = set()
    for part in (models or "").split(os.pathsep):
        if not part or not os.path.isdir(part):
            continue
        real = os.path.realpath(part)
        if real in seen:
            continue
        seen.add(real)
        roots.append(real)
    return roots


def _under_working(path: str, roots: list[str]) -> bool:
    real = os.path.realpath(path)
    return any(real == root or real.startswith(root + os.sep) for root in roots)


def _weight_identity(path: str) -> tuple[str, object] | None:
    signature = _path_signature(path)
    if signature is None:
        return None
    return (os.path.basename(path.rstrip(os.sep)), signature)


def _unprofiled(rows: dict, env: dict) -> list[dict]:
    used = _used_paths(rows, env)
    models = env.get("A770B_MODELS")
    roots = _working_roots(models)
    working_identities: set[tuple[str, object]] = set()
    for used_path in used:
        if not _under_working(used_path, roots):
            continue
        identity = _weight_identity(used_path)
        if identity is not None:
            working_identities.add(identity)
    store = env.get("A770B_MODEL_STORE")
    all_roots = [
        root_real
        for _index, _kind, _raw, root_real in model_resolve.iter_roots(models, store)
        if root_real
    ]
    listed = []
    for path in model_resolve.scan_configured(models, store):
        in_working = _under_working(path, roots)
        identity = _weight_identity(path)
        if in_working and identity is not None:
            working_identities.add(identity)
        if _path_used(path, used):
            continue
        if _is_auxiliary_gguf(path) or _is_tokenizer_only(path):
            continue
        if not in_working and identity is not None and identity in working_identities:
            continue
        path_real = os.path.realpath(path)
        root_real = max(
            (r for r in all_roots if model_resolve._inside(r, path_real)),
            key=len,
            default=None,
        )
        name = os.path.basename(path.rstrip(os.sep))
        row = _row(
            name,
            "qualify only",
            [
                "no profile names this weight",
                _next_command("qualify only", name, {}, "", path, root_real=root_real),
            ],
            ["qualify"],
            "",
        )
        row["path"] = path
        listed.append(row)
    return listed


def _path_used(path: str, used: set[str]) -> bool:
    real = os.path.realpath(path)
    return any(
        real == item or real.startswith(item + os.sep) or item.startswith(real + os.sep)
        for item in used
    )


def _seat_and_switch(environ: dict) -> dict:
    """Lock and switch policy, only when one of them is set."""
    extra: dict = {}
    err = environ.get("A770B_SEAT_LOCK_ERROR") or ""
    profile = environ.get("A770B_SEAT_PROFILE") or ""
    source = environ.get("A770B_SEAT_PROFILE_SOURCE") or ""
    if err:
        extra["seat_lock"] = {"error": err}
    elif profile:
        extra["seat_lock"] = {"profile": profile, "source": source}
    switch = environ.get("A770B_SWITCH") or ""
    if switch:
        extra["switch"] = switch
    return extra


def build_listing(env: dict | None = None) -> tuple[dict, str]:
    """The listing document, and an error string when the registry cannot be read."""
    environ = dict(os.environ if env is None else env)
    path = environ.get("A770B_PROFILES_FILE") or ""
    rows, err = _load_profiles(path)
    if err:
        return {}, err
    card = environ.get("A770B_CARD") or ""
    mode = environ.get("A770B_CARD_MODE") or ""
    project = environ.get("A770B_PROJECT") or ""
    # One walk for every locate and scan this listing does. Pop even when a
    # row raises, so the next command does not reuse a stale tree.
    token = model_resolve.push_listing_index(
        environ.get("A770B_MODELS"), environ.get("A770B_MODEL_STORE"),
    )
    try:
        import report
        judge = report.ServeJudge.from_env(environ)
        listed = [
            classify_profile(name, prof, environ, judge=judge)
            for name, prof in rows.items() if isinstance(prof, dict)
        ]
        if _local_card_without_shipped_rows(environ):
            listed.extend(_suggestions(environ, {item["name"] for item in listed}))
        listed.extend(_unprofiled(rows, environ))
    finally:
        model_resolve.pop_listing_index(token)
    doc = {
        "card": card,
        "mode": mode,
        "registry": path,
        "models_dir": environ.get("A770B_MODELS") or "",
        "model_store": environ.get("A770B_MODEL_STORE") or "",
        "private_registry": private_basename(path, card, mode, project),
        "fit_rules": fit_rules(environ),
        "rows": listed,
    }
    doc.update(_seat_and_switch(environ))
    return doc, ""


def render_text(doc: dict) -> str:
    """One block: the fit rules, then each row's state and reasons."""
    lines = [
        f"card: {doc.get('card') or '(not set)'} · mode {doc.get('mode') or '(not set)'}",
        f"registry: {doc.get('registry') or '(none)'}",
        (
            f"models: {doc.get('models_dir') or '(not set)'} · "
            f"store: {doc.get('model_store') or '(not set)'}"
        ),
    ]
    lock = doc.get("seat_lock")
    if isinstance(lock, dict):
        if lock.get("error"):
            lines.append(f"seat lock: unusable ({lock['error']})")
        elif lock.get("profile"):
            lines.append(
                "seat lock: "
                + str(lock["profile"])
                + " (source: "
                + str(lock.get("source") or "environment")
                + ")"
            )
    switch = doc.get("switch") or ""
    if switch:
        lines.append(f"switch: {switch}")
    private = doc.get("private_registry") or ""
    if private:
        lines.append(f"private registry: {private}")
    lines.append(
        "fit: llama.cpp and strata use A770B_VRAM_CAP_GIB, the cap in "
        "harness/serve_compose.sh. Strata has no image and uses that cap. "
        "vLLM uses 0.9 * A770B_CARD_VRAM_TOTAL. SGLang uses A770B_CARD_VRAM_TOTAL. "
        "ram_gb_extra is compared with MemTotal from host_memory.read_meminfo. "
        "An estimate only reports. It does not refuse this listing."
    )
    for row in doc.get("rows") or []:
        lines.append(f"  {row['name']}: {row['state']}{_summary_suffix(row)}")
        for reason in row.get("reasons") or []:
            for line in str(reason).splitlines():
                text = line.strip()
                if text:
                    lines.append(f"    - {text}")
        label = row.get("engine_label") or ""
        if label:
            lines.append(f"    label: {label}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List models for the active card and mode")
    parser.add_argument("--json", action="store_true", help="Print the listing as JSON")
    parser.add_argument("--can-fetch", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.can_fetch:
        # doctor asks this before it suggests fetch. Exit 0 only when fetch can plan
        # that profile. Nothing is printed and nothing is downloaded.
        rows, err = _load_profiles(os.environ.get("A770B_PROFILES_FILE") or "")
        prof = rows.get(args.can_fetch) if not err else None
        if not isinstance(prof, dict) or not _can_fetch(args.can_fetch, prof):
            return 1
        return 0
    doc, err = build_listing(os.environ)
    if err:
        print(f"models: {err}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(doc, indent=2, sort_keys=True))
    else:
        print(render_text(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
