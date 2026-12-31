#!/usr/bin/env python3
"""Plan, status, and result helpers for the qualification runner.

The shell owns the process, the card lock, and the signals. This module owns
parsing, the profiling contract, and the files those decisions write. A run
records facts. The verdict is pass when every required check passed with no
missing statistics, and needs-review otherwise.
"""

from __future__ import annotations

import argparse
import calendar
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time

import cards
import profiling_contract
import prompt_budget
from compose_override import IMAGE_OPTION_ENV_ALLOWLIST
from strata_managed import AUDITED_PINS, is_strata_tokenizer_stub

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
PROFILES_PY = os.path.join(HERE, "profiles.py")

COMPACTION_PER_REQUESTS = 4
IDLE_VRAM_TOLERANCE_GIB = 0.5
HEARTBEAT_S = 30
VERDICT = "needs-review"
ROW_PEAK_SOURCE = "requests.max_prompt_tokens"
TERMINAL_MARKERS = ("DONE", "FAILED", "STOPPED")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ENGINE_MAP = {
    "llama": "llama.cpp",
    "llama.cpp": "llama.cpp",
    "vllm": "vllm",
    "sglang": "sglang",
    "strata": "strata",
}
NO_ROW = (
    "A model with no registry row yet on one of these engines has no kit path "
    "without a candidate definition (only a GGUF or a local .strata.json with "
    "--ctx is built directly): pass --candidate <manifest.json> or write the "
    "candidate row outside the checkout in the registry format and pass it with "
    "--profiles-file. Without a row, candidate, or file, this engine is refused."
)

# field, who writes it, conditional, source rung. Order matches kit/PROFILE.md §2.
REQUIRED_STATISTICS = (
    {"field": "ctx", "who": "human", "conditional": False, "source": "rung 1"},
    {"field": "useful_ctx", "who": "ladder", "conditional": False, "source": "rung 4"},
    {"field": "kv, kv_v", "who": "human", "conditional": False, "source": "rung 1"},
    {"field": "flash_attention", "who": "ladder", "conditional": False, "source": "rung 1"},
    {"field": "reasoning", "who": "human", "conditional": False, "source": "rung 1"},
    {"field": "extra", "who": "human", "conditional": False, "source": "rung 1"},
    {"field": "sampling", "who": "human", "conditional": False, "source": "card"},
    {"field": "output_tokens", "who": "human", "conditional": False, "source": "knob"},
    {"field": "timeout_s", "who": "human", "conditional": False, "source": "observed wall"},
    {"field": "vram_gib_after_load", "who": "ladder", "conditional": False, "source": "rung 1"},
    {"field": "ram_gb_extra", "who": "ladder", "conditional": True, "source": "rung 1"},
    {
        "field": "speed.decode_tps / speed.prefill_tps",
        "who": "ladder",
        "conditional": False,
        "source": "rung 3",
    },
    {"field": "speed.bench", "who": "ladder", "conditional": False, "source": "rung 3"},
    {"field": "speed.delivered", "who": "ladder", "conditional": False, "source": "rung 6"},
    {"field": "speed.far_end", "who": "ladder", "conditional": False, "source": "rung 4"},
    {"field": "depth_probe_100k", "who": "ladder", "conditional": True, "source": "rung 5"},
    {"field": "task_t1", "who": "human", "conditional": False, "source": "sibling instrument"},
    {"field": "suite", "who": "ladder", "conditional": False, "source": "rung 6"},
    {"field": "requests", "who": "ladder", "conditional": False, "source": "rung 6"},
    {"field": "measured_tasks", "who": "ladder", "conditional": False, "source": "rung 6"},
    {"field": "fit.code", "who": "ladder", "conditional": False, "source": "rung 6"},
    {"field": "fit.think, fit.write", "who": "human", "conditional": False, "source": "human"},
    {
        "field": "capability, capability_source",
        "who": "human",
        "conditional": False,
        "source": "model card",
    },
    {"field": "instrument", "who": "ladder", "conditional": False, "source": "rung 6"},
    {"field": "placement", "who": "human", "conditional": False, "source": "human"},
    {"field": "measured_on", "who": "human", "conditional": False, "source": "human"},
    {"field": "card", "who": "human", "conditional": False, "source": "host"},
    {"field": "backend", "who": "human", "conditional": False, "source": "host"},
    {"field": "tool_parser", "who": "human", "conditional": False, "source": "row"},
    {"field": "engine", "who": "human", "conditional": False, "source": "row"},
    {"field": "checkpoint", "who": "human", "conditional": True, "source": "row"},
    {"field": "kernel", "who": "human", "conditional": False, "source": "log"},
    {"field": "mode", "who": "human", "conditional": False, "source": "host"},
    {"field": "task", "who": "human", "conditional": False, "source": "human"},
    {"field": "evidence", "who": "ladder", "conditional": False, "source": "rung 6"},
    {"field": "builder_class", "who": "computed", "conditional": False, "source": "read time"},
    {"field": "comparable_with", "who": "computed", "conditional": False, "source": "read time"},
    {"field": "use_for", "who": "human", "conditional": False, "source": "human"},
    {"field": "useful_ctx_rule", "who": "ladder", "conditional": False, "source": "rung 4"},
    {"field": "absorb_max_s", "who": "ladder", "conditional": True, "source": "rung 4"},
    {"field": "speed.absorb_s", "who": "ladder", "conditional": False, "source": "rung 4"},
    {"field": "profiling", "who": "ladder", "conditional": False, "source": "serve"},
)

LADDER_HUMAN_NAMES = (
    "source",
    "family",
    "architecture",
    "quant",
    "category",
    "weight_class",
    "params_b",
    "capability_source",
    "sampling",
    "task",
    "measured_on",
    "task_t1",
    "fit.think",
)

NULL_DOTTED = (
    "requests.prefill_tps",
    "requests.decode_tps",
    "requests.length_stops",
    "speed.delivered",
)


class QualifyError(Exception):
    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


def required_statistic_fields(engine=None, backend=None):
    """Ladder fields a complete export must have. Conditional ones may be absent.

    ram_gb_extra is the exception: it is required unless the engine and backend
    both name one that prints no host-buffer figure.
    Strata has no flash-attention switch, and profiles.py rejects a null for
    that key, so a Strata export leaves the key out instead of writing null.
    """
    import profiles

    fields = [
        row["field"]
        for row in REQUIRED_STATISTICS
        if row["who"] == "ladder" and (not row["conditional"] or row["field"] == "ram_gb_extra")
    ]
    if profiles.may_omit_ram_gb_extra(engine, backend):
        fields.remove("ram_gb_extra")
    if engine == "strata":
        return [field for field in fields if field != "flash_attention"]
    return fields


def _plan_backend(plan: dict):
    """The backend the exported row will name: the profile row's, else the plan's."""
    return (plan.get("row_fields") or {}).get("backend") or plan.get("backend")


def counted_pass_bar() -> float:
    """The pass ratio profiles.py uses. Read from that function, not copied."""
    import inspect

    import profiles

    source = inspect.getsource(profiles._builder_class)
    match = re.search(r">=\s*(0\.\d+)", source)
    if not match:
        raise QualifyError("counted-stage pass bar is not in profiles.py")
    return float(match.group(1))


def canonical_engine(name: str) -> str:
    """Map the CLI spelling to the contract key. Unmapped names never reach it."""
    key = ENGINE_MAP.get(name)
    if key is None:
        raise QualifyError(f"unknown engine {name!r}")
    return key


def output_limit(ctx: int, profile_output, env_output) -> int:
    """The output cap a profile render would write. The rule is not changed here."""
    if profile_output not in (None, ""):
        if isinstance(profile_output, bool):
            raise QualifyError("output_tokens must be an integer")
        try:
            return int(profile_output)
        except (TypeError, ValueError) as exc:
            raise QualifyError("output_tokens must be an integer") from exc
    if env_output not in (None, ""):
        if isinstance(env_output, bool):
            raise QualifyError("output_tokens must be an integer")
        try:
            return int(env_output)
        except (TypeError, ValueError) as exc:
            raise QualifyError("output_tokens must be an integer") from exc
    output = int(ctx) // 2
    if output > 32000:
        return 32000
    if output < 4096 and int(ctx) >= 8192:
        return 4096
    return output


def far_end_and_gen(ctx: int, reasoning: str, budget) -> tuple[int, int]:
    """Same far end and reply budget as harness/ladder.sh."""
    gen = 320
    if reasoning == "on":
        if budget in (None, "", "-1", -1):
            gen = 4096
        else:
            try:
                number = int(budget)
            except (TypeError, ValueError):
                raise QualifyError(f"--reasoning-budget must be an integer (it is {budget!r})")
            if number == 0:
                gen = 320
            else:
                gen = number + 320
    head = max(gen + 64, 1024)
    end = min(100000, int(ctx) - head)
    return end, gen


def speed_sizes(ctx: int) -> list[int]:
    room = int(ctx) - 1024
    return [size for size in (8192, 32768, 65536, 100000) if size <= room]


def _positive_token(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _peak_from_row(row: dict | None, stages: list[str] | None) -> int | None:
    """The row's single-request peak over the counted stages, when a previous run recorded one.

    measured_tasks.context_tokens is the cumulative prompt total of a stage, not
    one request, so it is not read.
    """
    del stages
    if not isinstance(row, dict):
        return None
    requests = row.get("requests")
    if not isinstance(requests, dict):
        return None
    return _positive_token(requests.get("max_prompt_tokens"))


def _tokenizer_json(tokenizer: str | None) -> str | None:
    """A directory or a tokenizer.json file. A symlink to a real file is allowed."""
    raw = str(tokenizer or "").strip()
    if not raw:
        return None
    path = raw
    if os.path.isdir(path):
        path = os.path.join(path, "tokenizer.json")
    if os.path.isfile(path) and os.path.basename(path) == "tokenizer.json":
        return path
    return None


def _token_counts(tokenizer_json: str, texts: list[str]) -> list[int] | None:
    """Count each text. System python without tokenizers falls through to one uv child."""
    if not texts:
        return None
    try:
        from tokenizers import Tokenizer

        loaded = Tokenizer.from_file(tokenizer_json)
        # A saved truncation or padding would make the count a setting, not the text.
        loaded = prompt_budget._prepare_tokenizer(loaded)
        return [len(loaded.encode(text, add_special_tokens=False).ids) for text in texts]
    except ImportError:
        pass
    except (OSError, ValueError, RuntimeError):
        return None
    if os.environ.get("A770B_QUALIFY_TOKENIZERS_CHILD") or shutil.which("uv") is None:
        return None
    script = (
        "import json,sys\n"
        "from tokenizers import Tokenizer\n"
        "raw=json.load(sys.stdin)\n"
        "loaded=Tokenizer.from_file(raw['tokenizer'])\n"
        "if hasattr(loaded, 'no_truncation'): loaded.no_truncation()\n"
        "else: loaded.truncation = None\n"
        "if hasattr(loaded, 'no_padding'): loaded.no_padding()\n"
        "else: loaded.padding = None\n"
        "if hasattr(loaded, 'compile') and not hasattr(loaded, 'encode'): loaded = loaded.compile()\n"
        "json.dump([len(loaded.encode(text, add_special_tokens=False).ids) for text in raw['texts']], sys.stdout)\n"
    )
    try:
        run = subprocess.run(
            ["uv", "run", "--with", "tokenizers", "python3", "-c", script],
            input=json.dumps({"tokenizer": tokenizer_json, "texts": texts}),
            capture_output=True,
            text=True,
            timeout=prompt_budget.limit_seconds("A770B_TOKENIZE_MAX_TIME"),
            env={**os.environ, "A770B_QUALIFY_TOKENIZERS_CHILD": "1"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if run.returncode != 0:
        return None
    try:
        counts = json.loads(run.stdout)
    except ValueError:
        return None
    if not isinstance(counts, list) or len(counts) != len(texts):
        return None
    if any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in counts):
        return None
    return counts


def _project_text(path: str) -> str | None:
    """Read a kit file. The resolved path must stay inside this project."""
    if not path or not os.path.isfile(path):
        return None
    root = os.path.realpath(PROJECT)
    real = os.path.realpath(path)
    if real != root and not real.startswith(root + os.sep):
        return None
    try:
        return open(real, encoding="utf-8", errors="replace").read()
    except OSError:
        return None


def _directory_text(directory: str) -> str:
    if not directory or not os.path.isdir(directory):
        return ""
    root = os.path.realpath(PROJECT)
    parts = []
    for dirpath, dirnames, filenames in os.walk(directory):
        dirnames[:] = [name for name in dirnames if not name.startswith(".") and name != "__pycache__"]
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if not os.path.isfile(full):
                continue
            real = os.path.realpath(full)
            if real != root and not real.startswith(root + os.sep):
                continue
            text = _project_text(full)
            if text:
                parts.append(text)
    return "\n".join(parts)


def _kit_stage_records(wanted: set[str]) -> list[dict]:
    records = []
    suite_path = os.path.join(PROJECT, "kit", "suite.json")
    reference_path = os.path.join(PROJECT, "kit", "reference", "reference.json")
    try:
        suite = _load_json(suite_path)
    except (OSError, ValueError, QualifyError):
        suite = {}
    for stage in suite.get("stages") or []:
        if isinstance(stage, dict):
            records.append(stage)
    try:
        reference = _load_json(reference_path)
    except (OSError, ValueError, QualifyError):
        reference = {}
    for stage in reference.get("entries") or []:
        if isinstance(stage, dict):
            records.append(stage)
    if not wanted:
        return [stage for stage in records if not str(stage.get("id") or "").startswith("ref-")]
    return [stage for stage in records if stage.get("id") in wanted]


def _tokenize_kit(stages: list[str] | None, tokenizer: str | None) -> tuple[int | None, str]:
    """The largest single stage prompt: brief, seat or exercise, and the wrapper.

    Each stage starts a fresh session, so the budget is the max, not the sum.
    """
    path = _tokenizer_json(tokenizer)
    if path is None:
        return None, ""
    wanted = set(stages or [])
    selected = _kit_stage_records(wanted)
    if not selected:
        return None, ""
    try:
        from render_profile import DEFAULT_PROMPT
    except ImportError:
        return None, ""
    seat_cache: dict[str, str] = {}
    texts = []
    for stage in selected:
        brief = stage.get("brief")
        if not isinstance(brief, str) or not brief:
            continue
        brief_path = brief if os.path.isabs(brief) else os.path.join(PROJECT, brief)
        brief_text = _project_text(brief_path)
        if brief_text is None:
            continue
        parts = [brief_text, DEFAULT_PROMPT]
        seat = stage.get("seat") or "kit/seat"
        if not str(stage.get("id") or "").startswith("ref-"):
            seat_path = seat if os.path.isabs(str(seat)) else os.path.join(PROJECT, str(seat))
            if seat_path not in seat_cache:
                seat_cache[seat_path] = _directory_text(seat_path)
            if seat_cache[seat_path]:
                parts.append(seat_cache[seat_path])
        else:
            spec = stage.get("spec")
            if isinstance(spec, str) and spec:
                spec_path = spec if os.path.isabs(spec) else os.path.join(PROJECT, spec)
                spec_text = _project_text(spec_path)
                if spec_text:
                    parts.append(spec_text)
            language = stage.get("language")
            slug = stage.get("slug")
            if isinstance(language, str) and isinstance(slug, str):
                exercise = os.path.join(PROJECT, "kit", "reference", language, slug)
                exercise_text = _directory_text(exercise)
                if exercise_text:
                    parts.append(exercise_text)
        texts.append("\n".join(parts))
    if not texts:
        return None, ""
    counts = _token_counts(path, texts)
    if not counts:
        return None, ""
    return max(counts), "max tokenized stage (brief, seat or exercise, OpenCode wrapper)"


def kit_prompt_budget(stages: list[str] | None = None, row: dict | None = None, tokenizer: str | None = None) -> tuple[int | None, str]:
    """The admission figure and its source, or unknown. This does not invent a token count.

    The declared kit prompt, else the tokenized kit, else the row's recorded peak.
    """
    raw = os.environ.get("A770B_QUALIFY_KIT_PROMPT_TOKENS")
    if raw is not None and raw != "":
        if not re.fullmatch(r"[1-9][0-9]*", raw):
            raise QualifyError(
                "A770B_QUALIFY_KIT_PROMPT_TOKENS must be a positive integer "
                f"(it is {raw!r})"
            )
        return int(raw), "A770B_QUALIFY_KIT_PROMPT_TOKENS"
    counted, source = _tokenize_kit(stages, tokenizer)
    if counted is not None:
        return counted, source
    peak = _peak_from_row(row, stages)
    if peak is not None:
        return peak, ROW_PEAK_SOURCE
    return None, "no measured kit prompt total"


def window_plan(ctx: int, profile_output, stages: list[str] | None = None, row: dict | None = None, tokenizer: str | None = None) -> dict:
    """Usable window against the prompt that must be sent.

    Only a declared or tokenized kit prompt above the usable window is refused.
    The row's recorded peak is reported and never refuses.
    """
    limit = output_limit(ctx, profile_output, os.environ.get("A770B_OUTPUT_TOKENS"))
    usable = int(ctx) - limit
    kit, kit_source = kit_prompt_budget(stages, row, tokenizer)
    peak = _peak_from_row(row, stages)
    left = None if kit is None else usable - kit
    sizes = f"served ctx {ctx}, output limit {limit}"
    note = ""
    if peak is not None:
        above = ", above the usable window" if peak > usable else ""
        note = f"; the row's recorded peak prompt is {peak}{above} (never refuses)"
    if kit is None:
        action = "unknown"
        message = (
            f"kit prompt budget is unknown ({kit_source}); "
            f"{sizes}, usable window {usable}"
        )
    elif kit_source == ROW_PEAK_SOURCE:
        action = "ok"
        message = (
            f"no kit prompt count, so the recorded peak admits the run; "
            f"usable window {usable}, {sizes}{note}"
        )
    elif kit > usable:
        action = "refuse"
        message = (
            f"usable window {usable} tokens cannot hold the kit prompt {kit}; "
            f"{sizes}{note}"
        )
    else:
        action = "ok"
        message = f"usable window {usable} holds kit prompt {kit}; {sizes}{note}"
    return {
        "served_ctx": int(ctx),
        "output_limit": limit,
        "usable": usable,
        "kit_tokens": kit,
        "kit_source": kit_source,
        "row_peak_tokens": peak,
        "headroom_left": left,
        "action": action,
        "message": message,
    }


def _positive_int(text: str, label: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]*", text or ""):
        raise QualifyError(f"{label} must be a positive integer (it is {text!r})")
    return int(text)


def _split_extra(text: str) -> list[str]:
    if not text:
        return []
    try:
        parsed = shlex.split(text)
    except ValueError as exc:
        raise QualifyError(f"could not parse --extra ({exc})") from exc
    raw_ws_tokens = text.split()
    if len(parsed) == len(raw_ws_tokens):
        out = []
        for raw, tok in zip(raw_ws_tokens, parsed):
            payload = raw
            if raw.startswith("--") and "=" in raw:
                payload = raw.split("=", 1)[1]
            keep_raw = False
            if payload.startswith(("{", "[")):
                try:
                    json.loads(payload)
                except ValueError:
                    keep_raw = False
                else:
                    keep_raw = True
            out.append(raw if keep_raw else tok)
        return out
    return parsed


def _option_name(token: str) -> str:
    """Long options compare with '_' folded to '-', the way vLLM and SGLang do."""
    head = token.split("=", 1)[0]
    if head.startswith("--"):
        return "--" + head[2:].replace("_", "-")
    return head


def _refuse_key(tokens: list[str], where: str) -> None:
    for token in tokens:
        name = _option_name(token)
        if name == "--api-key":
            raise QualifyError(
                f"{where} must not carry --api-key; the harness owns "
                "authentication through its key file"
            )


def _refuse_contract(engine: str, tokens: list[str], where: str) -> None:
    message = profiling_contract.refusal(engine, tokens)
    if message:
        raise QualifyError(f"{where}: {message}")


def _load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise QualifyError(f"{path} is not a JSON object")
    return data


def _registry_files(profiles_file: str | None) -> list[str]:
    if profiles_file:
        return [profiles_file]
    directory = os.path.join(PROJECT, "config", "registry")
    return sorted(glob.glob(os.path.join(directory, "*.json")))


def find_profile(name: str, profiles_file: str | None) -> tuple[dict | None, str | None]:
    """Return the row and the file that holds it, or (None, None)."""
    for path in _registry_files(profiles_file):
        if not os.path.isfile(path):
            continue
        try:
            data = _load_json(path)
        except (OSError, ValueError) as exc:
            raise QualifyError(f"cannot read profiles file {path}: {exc}") from exc
        profiles = data.get("profiles")
        if isinstance(profiles, dict) and name in profiles and isinstance(profiles[name], dict):
            return profiles[name], path
    return None, None


def _check_profiles_file(path: str) -> None:
    if os.path.islink(path):
        raise QualifyError(f"profiles file is a symlink: {path}")
    run = subprocess.run(
        [sys.executable, PROFILES_PY, "check", "--file", path],
        capture_output=True,
        text=True,
    )
    if run.returncode != 0:
        detail = (run.stderr or run.stdout or "profiles check failed").strip()
        raise QualifyError(f"profiles file failed check: {detail}")


def _reference_ids() -> set[str]:
    path = os.path.join(PROJECT, "kit", "reference", "reference.json")
    try:
        data = _load_json(path)
    except (OSError, ValueError, QualifyError):
        return set()
    found = set()
    for entry in data.get("entries") or []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            found.add(entry["id"])
    return found


class _PlanParser(argparse.ArgumentParser):
    def error(self, message):
        raise QualifyError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _PlanParser(prog="qualify start", add_help=False)
    parser.add_argument("--candidate")
    parser.add_argument("--engine", required=False)
    parser.add_argument("--model", required=False)
    parser.add_argument("--profiles-file")
    parser.add_argument("--ctx")
    parser.add_argument("--backend", choices=("vulkan", "sycl"))
    parser.add_argument("--tokenizer")
    parser.add_argument("--kv")
    parser.add_argument("--kv-v")
    parser.add_argument("--extra", default="")
    parser.add_argument("--reasoning", choices=("on", "off"))
    parser.add_argument("--reasoning-budget")
    parser.add_argument("--stages")
    parser.add_argument("--refs-repeat", default="1")
    parser.add_argument("--absorb-max-s")
    parser.add_argument("--skip-window", action="store_true")
    parser.add_argument("--no-suite", action="store_true")
    parser.add_argument("--fit-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--foreground", action="store_true")
    return parser


def _model_host_path(name: str) -> str:
    if not name:
        return ""
    import model_resolve

    try:
        return model_resolve.resolve_name(name)
    except model_resolve.ResolveError as exc:
        raise QualifyError(str(exc)) from exc


def _directory_tokenizer(path: str) -> str | None:
    if not path or os.path.islink(path) or not os.path.isdir(path):
        return None
    if os.path.isfile(os.path.join(path, "tokenizer.json")) or os.path.isfile(os.path.join(path, "tokenizer_config.json")):
        return path
    return None


def _resolve_plan_tokenizer(explicit: str | None, engine: str, row: dict | None) -> str | None:
    """Same order as qualify.sh resolve_tokenizer, at plan time."""
    chosen: str | None = None
    explicit_clean = explicit.strip() if isinstance(explicit, str) else ""
    if explicit_clean:
        chosen = explicit_clean
    elif os.environ.get("A770B_TOKENIZER_DIR", "").strip():
        chosen = os.environ.get("A770B_TOKENIZER_DIR", "").strip()
    else:
        row_tok = None
        if isinstance(row, dict):
            raw_eval = row.get("eval_tokenizer")
            raw_tok = row.get("tokenizer")
            if isinstance(raw_eval, str) and raw_eval.strip():
                row_tok = raw_eval.strip()
            elif isinstance(raw_tok, str) and raw_tok.strip():
                row_tok = raw_tok.strip()
        if row_tok:
            chosen = row_tok
        else:
            model = ""
            if isinstance(row, dict) and isinstance(row.get("model"), str):
                model = row["model"]
            host = _model_host_path(model)
            if engine == "strata" and host and os.path.isfile(host) and not os.path.islink(host):
                try:
                    cfg = _load_json(host)
                except QualifyError:
                    cfg = {}
                if isinstance(cfg, dict):
                    tok = cfg.get("eval_tokenizer")
                    if not (isinstance(tok, str) and tok.strip()):
                        tok = cfg.get("tokenizer")
                    if isinstance(tok, str) and tok.strip():
                        chosen = tok.strip()
            if not chosen:
                chosen = _directory_tokenizer(host)
    if chosen and is_strata_tokenizer_stub(chosen):
        raise QualifyError(
            f"tokenizer at {chosen} is a Strata pack stub, not a Hugging Face tokenizer; "
            "pass --tokenizer, set A770B_TOKENIZER_DIR, or add eval_tokenizer to the prepared Strata config"
        )
    return chosen


THINKING_FIELDS = ("mode", "effort", "budget", "budget_message", "preserve")

CANDIDATE_REQUIRED_KEYS = frozenset({"engine", "model", "ctx"})
CANDIDATE_OPTIONAL_KEYS = frozenset({
    "name", "backend", "kv", "kv_v", "extra", "reasoning", "reasoning_budget",
    "thinking", "output_tokens", "eval_tokenizer", "tokenizer", "quant", "family",
    "architecture", "category", "weight_class", "params_b", "source", "checkpoint",
    "sampling", "capability", "capability_source", "tool_parser", "reasoning_parser",
    "vllm_image", "artifact", "engine_tested", "image_options", "task", "use_for",
    "measured_on", "card", "mode", "fit", "task_t1",
})
CANDIDATE_ALLOWED_KEYS = CANDIDATE_REQUIRED_KEYS | CANDIDATE_OPTIONAL_KEYS
_CANDIDATE_NON_ROW_KEYS = frozenset({"name", "eval_tokenizer", "tokenizer", "reasoning_budget"})
_META_COPY_KEYS = (
    "params_b", "architecture", "category", "weight_class", "source", "checkpoint",
    "sampling", "capability", "capability_source", "task", "use_for", "measured_on",
    "task_t1",
)


def _is_filled_meta(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip()) and "__TODO__" not in value
    if isinstance(value, dict):
        return bool(value) and all(_is_filled_meta(v) for v in value.values())
    if isinstance(value, list):
        return bool(value) and all(_is_filled_meta(v) for v in value)
    return True


def _candidate_profile_name(raw_name, model: str) -> str:
    if raw_name is not None:
        if not isinstance(raw_name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", raw_name.strip()):
            raise QualifyError(
                f"invalid candidate name {raw_name!r}: must match ^[a-z][a-z0-9-]{{0,47}}$"
            )
        return raw_name.strip()
    base = os.path.basename(str(model).rstrip("/"))
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    if not slug or not slug[0].isalpha():
        slug = "cand-" + slug if slug else "candidate-row"
    return slug[:48].rstrip("-") or "candidate-row"


def _normalize_candidate_extra(value, engine: str) -> list[str]:
    if value is None:
        tokens: list[str] = []
    elif isinstance(value, str):
        tokens = _split_extra(value)
        if any(any(ch.isspace() for ch in tok) for tok in tokens):
            raise QualifyError("candidate extra tokens must not contain whitespace")
    elif isinstance(value, list):
        tokens = []
        for item in value:
            if not isinstance(item, str) or not item:
                raise QualifyError("candidate extra list items must be non-empty strings")
            if any(ch.isspace() for ch in item):
                raise QualifyError("candidate extra list items must not contain whitespace")
            tokens.append(item)
        if tokens:
            _split_extra(" ".join(tokens))
    else:
        raise QualifyError("candidate extra must be a string or list of strings")
    _refuse_key(tokens, "candidate extra")
    _refuse_contract(engine, tokens, "candidate extra")
    return tokens


def _strata_config_kv(host: str) -> str | None:
    """Read --kv or --kv-type from a prepared .strata.json config's args, if present."""
    if not host or not os.path.isfile(host) or os.path.islink(host):
        return None
    try:
        doc = _load_json(host)
    except (OSError, ValueError, QualifyError):
        return None
    args = doc.get("args")
    if not isinstance(args, list):
        return None
    from strata_managed import split_joined_args

    split = split_joined_args(args)
    for i, item in enumerate(split):
        if not isinstance(item, str):
            continue
        flag, equal, inline = item.partition("=")
        if flag not in ("--kv", "--kv-type"):
            continue
        if equal and inline.strip():
            return inline.strip()
        if i + 1 < len(split) and isinstance(split[i + 1], str) and split[i + 1].strip():
            return split[i + 1].strip()
    return None


def _infer_config_quant(model_dir: str) -> str | None:
    """Infer quantization_config.quant_method from a model directory's config.json."""
    cfg_path = os.path.join(model_dir, "config.json")
    if not os.path.isfile(cfg_path) or os.path.islink(cfg_path):
        return None
    try:
        doc = _load_json(cfg_path)
    except (OSError, ValueError, QualifyError):
        return None
    qc = doc.get("quantization_config")
    if isinstance(qc, dict):
        method = qc.get("quant_method")
        if isinstance(method, str) and method.strip():
            return method.strip()
    return None


def _resolve_ephemeral_model(model: str, engine: str) -> tuple[str, str]:
    """Resolve an ephemeral candidate model inside configured roots and verify its basename."""
    import model_resolve

    cleaned = model.rstrip("/") or model
    if os.path.islink(cleaned):
        raise QualifyError(f"candidate model is a symlink: {model}")
    host = _model_host_path(cleaned)
    if not host:
        raise QualifyError(f"candidate model not found: {model}")
    if os.path.islink(host.rstrip("/") or host):
        raise QualifyError(f"candidate model is a symlink: {model}")
    if not os.path.exists(host):
        raise QualifyError(f"candidate model not found: {model}")
    real_host = os.path.realpath(host)
    roots = [
        root_real
        for _idx, _kind, _raw, root_real in model_resolve.iter_roots(
            os.environ.get("A770B_MODELS"),
            os.environ.get("A770B_MODEL_STORE"),
        )
        if root_real
    ]
    matching_root = next(
        (root_real for root_real in roots if model_resolve._inside(root_real, real_host)),
        None,
    )
    if matching_root is None:
        raise QualifyError(f"candidate model {model!r} is outside configured model roots")
    if engine in ("vllm", "sglang"):
        if not os.path.isdir(real_host):
            raise QualifyError(f"{engine} candidate model {model!r} must be a model directory")
        if not model_resolve._is_model_dir(real_host, root_real=matching_root):
            raise QualifyError(f"{engine} candidate model {model!r} is not a valid model directory")
    elif engine == "strata":
        if not (os.path.isfile(real_host) and real_host.lower().endswith(".strata.json")):
            raise QualifyError(f"strata candidate model {model!r} must be a .strata.json file")
    elif engine == "llama.cpp":
        if not os.path.isfile(real_host):
            raise QualifyError(f"llama.cpp candidate model {model!r} must be a regular file")
    base = os.path.basename(host.rstrip("/"))
    if not base:
        raise QualifyError(f"candidate model {model!r} has no basename")
    try:
        by_base = model_resolve.resolve_name(base)
    except model_resolve.ResolveError as exc:
        raise QualifyError(f"candidate model basename {base!r} cannot be resolved: {exc}") from exc
    if not by_base or not os.path.exists(by_base) or os.path.realpath(by_base) != real_host:
        raise QualifyError(
            f"candidate model basename {base!r} resolves to a different path ({by_base})"
        )
    return real_host, base


def _load_candidate(path: str, args) -> tuple[dict, str, str, str, int, list[str]]:
    """Validate a candidate manifest and check CLI flags against it."""
    if os.path.islink(path):
        raise QualifyError(f"candidate file is a symlink: {path}")
    parent = os.path.dirname(os.path.abspath(path)) or "."
    if os.path.islink(parent):
        raise QualifyError(f"candidate parent directory is a symlink: {parent}")
    try:
        cand = _load_json(path)
    except OSError as exc:
        raise QualifyError(f"cannot read candidate file {path}: {exc}") from exc
    except ValueError as exc:
        raise QualifyError(f"cannot parse candidate file {path}: {exc}") from exc

    unknown = sorted(set(cand) - CANDIDATE_ALLOWED_KEYS)
    if unknown:
        raise QualifyError(f"unknown candidate key(s): {', '.join(unknown)}")
    missing = sorted(CANDIDATE_REQUIRED_KEYS - set(cand))
    if missing:
        raise QualifyError(f"candidate manifest missing required key(s): {', '.join(missing)}")

    if not isinstance(cand["engine"], str):
        raise QualifyError("candidate engine must be a string")
    engine = canonical_engine(cand["engine"])
    model = cand["model"]
    if not isinstance(model, str) or not model.strip():
        raise QualifyError("candidate model must be a non-empty string")
    model = model.strip()
    ctx = cand["ctx"]
    if isinstance(ctx, bool) or not isinstance(ctx, int) or ctx < 1:
        raise QualifyError("candidate ctx must be a positive integer")

    if "output_tokens" in cand and cand["output_tokens"] is not None:
        ot = cand["output_tokens"]
        if isinstance(ot, bool) or not isinstance(ot, int) or ot < 1:
            raise QualifyError("output_tokens must be an integer")

    cand_fit = cand.get("fit")
    if cand_fit is not None:
        if not isinstance(cand_fit, dict):
            raise QualifyError("candidate fit must be an object")
        bad_fit_keys = sorted(set(cand_fit) - {"think", "write"})
        if bad_fit_keys:
            raise QualifyError(
                f"candidate fit allows only think and write (got {', '.join(bad_fit_keys)})"
            )
        for fk, fv in cand_fit.items():
            if not isinstance(fv, str) or not fv.strip() or "__TODO__" in fv:
                raise QualifyError(f"candidate fit.{fk} must be a non-empty string without __TODO__")

    if args.engine is not None and canonical_engine(args.engine) != engine:
        raise QualifyError(f"--engine {canonical_engine(args.engine)} is not the candidate engine {engine}")
    if args.model is not None and args.model != model:
        raise QualifyError(f"--model {args.model} is not the candidate model {model}")
    if args.ctx is not None:
        asked_ctx = _positive_int(args.ctx, "--ctx")
        if asked_ctx != ctx:
            raise QualifyError(f"--ctx {asked_ctx} is not the candidate ctx {ctx}")

    extra_tokens = _normalize_candidate_extra(cand.get("extra"), engine)
    if args.extra:
        cli_extra = _split_extra(args.extra)
        if cand.get("extra") is not None and cli_extra != extra_tokens:
            raise QualifyError("--extra is not the candidate extra")
        if any(any(ch.isspace() for ch in tok) for tok in cli_extra):
            raise QualifyError("--extra tokens must not contain whitespace")
        extra_tokens = cli_extra

    thinking_raw = cand.get("thinking")
    if thinking_raw is not None and not isinstance(thinking_raw, dict):
        raise QualifyError("candidate thinking must be an object")
    thinking = dict(thinking_raw) if isinstance(thinking_raw, dict) else {}

    cand_reasoning = cand.get("reasoning")
    if cand_reasoning is not None and cand_reasoning not in ("on", "off"):
        raise QualifyError("candidate reasoning must be 'on' or 'off'")
    if cand_reasoning is not None and thinking.get("mode") is not None and str(thinking.get("mode")) != str(cand_reasoning):
        raise QualifyError("candidate reasoning conflicts with candidate thinking.mode")
    if "mode" not in thinking and cand_reasoning is not None:
        thinking["mode"] = cand_reasoning

    cand_budget = cand.get("reasoning_budget")
    if cand_budget is not None:
        if isinstance(cand_budget, bool) or not isinstance(cand_budget, int):
            raise QualifyError("candidate reasoning_budget must be an integer")
        if thinking.get("budget") is not None and str(thinking.get("budget")) != str(cand_budget):
            raise QualifyError("candidate reasoning_budget conflicts with candidate thinking.budget")
        thinking.setdefault("budget", cand_budget)

    cand_tok = None
    eval_tok = cand.get("eval_tokenizer")
    plain_tok = cand.get("tokenizer")
    if eval_tok is not None and (not isinstance(eval_tok, str) or not eval_tok.strip()):
        raise QualifyError("candidate eval_tokenizer must be a non-empty string")
    if plain_tok is not None and (not isinstance(plain_tok, str) or not plain_tok.strip()):
        raise QualifyError("candidate tokenizer must be a non-empty string")
    if isinstance(eval_tok, str) and isinstance(plain_tok, str) and eval_tok.strip() != plain_tok.strip():
        raise QualifyError("candidate eval_tokenizer conflicts with candidate tokenizer")
    if isinstance(eval_tok, str):
        cand_tok = eval_tok.strip()
    elif isinstance(plain_tok, str):
        cand_tok = plain_tok.strip()
    if args.tokenizer is not None and cand_tok is not None and args.tokenizer.strip() != cand_tok:
        raise QualifyError(f"--tokenizer {args.tokenizer} is not the candidate tokenizer {cand_tok}")

    backend = cand.get("backend")
    if backend is not None and not isinstance(backend, str):
        raise QualifyError("candidate backend must be a string")
    if isinstance(backend, str):
        backend = backend.strip() or None
    if args.backend is not None and backend is not None and args.backend != backend:
        raise QualifyError(f"--backend {args.backend} is not the candidate backend {backend}")
    if backend is None:
        backend = args.backend
    if engine in ("strata", "vllm", "sglang") and backend is None:
        backend = engine
    if engine == "llama.cpp" and backend is None:
        backend = os.environ.get("A770B_SERVED_BACKEND") or None
    if engine == "llama.cpp" and backend not in ("vulkan", "sycl"):
        raise QualifyError("llama.cpp needs --backend vulkan|sycl or A770B_SERVED_BACKEND")

    row = {
        key: value
        for key, value in cand.items()
        if key not in _CANDIDATE_NON_ROW_KEYS
    }
    row["engine"] = engine
    row["model"] = model
    row["ctx"] = ctx
    row["extra"] = " ".join(extra_tokens)
    if backend is not None:
        row["backend"] = backend
    if thinking:
        row["thinking"] = thinking
    if cand_reasoning is not None:
        row["reasoning"] = cand_reasoning
    elif thinking.get("mode") in ("on", "off"):
        row["reasoning"] = thinking["mode"]
    if cand_tok is not None:
        row["eval_tokenizer"] = cand_tok

    cand_name = _candidate_profile_name(cand.get("name"), model)
    return row, engine, model, cand_name, ctx, extra_tokens


def _direct_non_gguf_candidate(engine: str, model: str, args) -> dict | None:
    """Build an ephemeral candidate row for a local .strata.json file only."""
    if not args.ctx or engine != "strata":
        return None
    cleaned = model.rstrip("/") or model
    if os.path.islink(cleaned):
        return None
    try:
        host = _model_host_path(cleaned)
    except QualifyError:
        return None
    if not host or os.path.islink(host.rstrip("/") or host):
        return None
    if not (os.path.isfile(host) and host.lower().endswith(".strata.json")):
        return None
    ctx = _positive_int(args.ctx, "--ctx")
    extra_tokens = _split_extra(args.extra)
    row = {
        "engine": engine,
        "model": model,
        "ctx": ctx,
        "backend": args.backend or engine,
        "extra": " ".join(extra_tokens),
        "kv": args.kv if args.kv is not None else (_strata_config_kv(os.path.realpath(host)) or "int8"),
    }
    if args.reasoning is not None:
        row["reasoning"] = args.reasoning
    if args.kv_v is not None:
        row["kv_v"] = args.kv_v
    if args.reasoning_budget is not None:
        if isinstance(args.reasoning_budget, bool) or not re.fullmatch(r"-?[0-9]+", str(args.reasoning_budget)):
            raise QualifyError(f"--reasoning-budget must be an integer (it is {args.reasoning_budget!r})")
        budget_int = int(args.reasoning_budget)
        row["thinking"] = {"budget": budget_int}
        if args.reasoning is not None:
            row["thinking"]["mode"] = args.reasoning
    return row


def _build_ephemeral_profiles_doc(row: dict, cand_name: str, card: str | None, mode: str | None) -> dict:
    """Synthesize a schema-1 registry document for an ephemeral candidate run."""
    eff_card = card or row.get("card") or os.environ.get("A770B_CARD") or ""
    if not eff_card:
        raise QualifyError("A770B_CARD is not set (set A770B_CARD or card in candidate manifest)")
    eff_mode = mode or row.get("mode") or os.environ.get("A770B_CARD_MODE") or "inference"
    doc_row = {
        key: value
        for key, value in row.items()
        if key not in _CANDIDATE_NON_ROW_KEYS
    }
    doc_row["model"] = os.path.basename(str(row["model"]).rstrip("/"))
    doc_row["card"] = eff_card
    doc_row["mode"] = eff_mode
    doc_row["instrument"] = "seat: candidate"
    if doc_row.get("engine") == "strata":
        doc_row.pop("flash_attention", None)
    fill_quant = doc_row.get("engine") not in ("vllm", "sglang")
    check_row = _sentinel_row(doc_row, allow_incomplete=True, fill_quant=fill_quant, fill_kv=False)
    if check_row.get("engine") == "strata":
        check_row.pop("flash_attention", None)
    check_row["card"] = eff_card
    check_row["mode"] = eff_mode
    return {
        "schema": 1,
        "card": eff_card,
        "mode": eff_mode,
        "profiles": {cand_name: check_row},
    }


def _validate_ephemeral_profiles_doc(ephemeral_doc: dict) -> None:
    """Validate a synthesized ephemeral registry document with profiles.py check."""
    card = ephemeral_doc.get("card")
    mode = ephemeral_doc.get("mode")
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg_dir = os.path.join(tmpdir, "config")
        reg_dir = os.path.join(cfg_dir, "registry")
        os.makedirs(reg_dir, mode=0o700, exist_ok=True)
        _install_scratch_cards(cfg_dir)
        engines_src = os.environ.get("A770B_ENGINES_FILE") or os.path.join(PROJECT, "config", "engines.json")
        if engines_src and os.path.isfile(engines_src) and not os.path.islink(engines_src):
            shutil.copy(engines_src, os.path.join(cfg_dir, "engines.json"))
        reg_path = os.path.join(reg_dir, f"{card}.{mode}.json")
        _write_private(reg_path, json.dumps(ephemeral_doc, indent=2) + "\n")
        code, errors = _run_check(tmpdir)
    if code != 0:
        raise QualifyError("candidate failed profile validation: " + " | ".join(errors))


def _refuse_row_thinking(args, row: dict, thinking: dict) -> None:
    """Suite launches use the row's values, so a different flag would split the run."""
    mode = thinking.get("mode")
    if mode is None:
        mode = row.get("reasoning")
    for flag, asked, have in (
        ("--reasoning", args.reasoning, mode),
        ("--reasoning-budget", args.reasoning_budget, thinking.get("budget")),
    ):
        if asked is None or (have is not None and str(asked) == str(have)):
            continue
        shown = "none" if have is None else have
        raise QualifyError(f"{flag} {asked} is not the profile value {shown}")


def build_plan(argv: list[str]) -> dict:
    """Validate a start line. Creates nothing. Unmapped engines never hit the contract."""
    parser = _parser()
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        raise QualifyError(f"unknown qualify option {unknown[0]}")
    if args.candidate and args.profiles_file:
        raise QualifyError("--candidate and --profiles-file cannot be used together")
    refs = _positive_int(args.refs_repeat, "--refs-repeat")
    if args.absorb_max_s is None:
        absorb = None
    else:
        absorb = profiling_contract.parse_absorb_limit(args.absorb_max_s)

    ephemeral = False
    cand_name = None
    row = None
    row_file = None
    if args.candidate:
        row, engine, model, cand_name, ctx, extra_tokens = _load_candidate(args.candidate, args)
        ephemeral = True
        gguf = model.lower().endswith(".gguf")
    else:
        if not args.engine:
            raise QualifyError("the following arguments are required: --engine")
        if not args.model:
            raise QualifyError("the following arguments are required: --model")
        engine = canonical_engine(args.engine)
        model = args.model
        extra_tokens = _split_extra(args.extra)
        _refuse_key(extra_tokens, "--extra")
        _refuse_contract(engine, extra_tokens, "--extra")
        gguf = model.lower().endswith(".gguf")
        if args.profiles_file:
            _check_profiles_file(args.profiles_file)
        if engine != "llama.cpp" or not gguf:
            row, row_file = find_profile(model, args.profiles_file)
            if row is None and not args.profiles_file and not gguf:
                direct = _direct_non_gguf_candidate(engine, model, args)
                if direct is not None:
                    row = direct
                    ephemeral = True
                    cand_name = _candidate_profile_name(None, model)
            if row is None:
                if engine != "llama.cpp":
                    raise QualifyError(NO_ROW)
                raise QualifyError(f"no registry row named {model!r}")
        if row and isinstance(row.get("engine"), str) and row["engine"] != engine:
            raise QualifyError(
                f"--engine {engine} is not the profile engine {row['engine']}"
            )
        if gguf and engine != "llama.cpp":
            if row is None:
                raise QualifyError(NO_ROW)
        if gguf and engine == "llama.cpp" and not args.ctx and row is None:
            raise QualifyError("a bare GGUF needs --ctx")

        ctx = int(row["ctx"]) if row and isinstance(row.get("ctx"), int) else None
        if args.ctx:
            asked = _positive_int(args.ctx, "--ctx")
            if ctx is not None and asked != ctx:
                raise QualifyError(f"--ctx {asked} is not the profile ctx {ctx}")
            ctx = asked
        if ctx is None:
            raise QualifyError("ctx is not set")

    def _same(flag, asked, have):
        if asked is None:
            return have
        if have is not None and str(asked) != str(have):
            raise QualifyError(f"{flag} {asked} is not the profile value {have}")
        return asked

    kv = _same("--kv", args.kv, row.get("kv") if row else None)
    have_kv_v = None
    if row:
        have_kv_v = row.get("kv_v")
        if have_kv_v is None:
            have_kv_v = row.get("kv")
    kv_v = _same("--kv-v", args.kv_v, have_kv_v)
    row_extra = row.get("extra") if row else None
    if row_extra is None:
        row_extra = ""
    if not isinstance(row_extra, str):
        raise QualifyError("profile extra is not a string")
    if args.extra and row and not ephemeral and _split_extra(row_extra) != extra_tokens:
        raise QualifyError("--extra is not the profile extra")
    if row and not args.extra and not ephemeral:
        extra_tokens = _split_extra(row_extra)
    _refuse_key(extra_tokens, "profile extra")
    _refuse_contract(engine, extra_tokens, "profile extra")

    real_ephemeral_host = None
    if ephemeral and row is not None:
        real_ephemeral_host, base_model = _resolve_ephemeral_model(model, engine)
        row["model"] = base_model
        model = base_model

    backend = args.backend
    if row and isinstance(row.get("backend"), str):
        if backend and backend != row["backend"] and row["backend"] in ("vulkan", "sycl"):
            raise QualifyError(
                f"--backend {backend} is not the profile backend {row['backend']}"
            )
        if backend is None and (row["backend"] in ("vulkan", "sycl") or ephemeral):
            backend = row["backend"]
    if engine == "llama.cpp" and backend is None:
        backend = os.environ.get("A770B_SERVED_BACKEND") or None
    if engine == "llama.cpp" and backend not in ("vulkan", "sycl"):
        raise QualifyError(
            "llama.cpp needs --backend vulkan|sycl or A770B_SERVED_BACKEND"
        )

    tokenizer = _resolve_plan_tokenizer(args.tokenizer, engine, row)
    if gguf and engine == "llama.cpp" and not tokenizer:
        raise QualifyError(
            "a bare GGUF needs --tokenizer or A770B_TOKENIZER_DIR"
        )

    thinking = dict(row.get("thinking")) if row and isinstance(row.get("thinking"), dict) else {}
    if ephemeral and row is not None:
        if thinking.get("mode") is None and row.get("reasoning") is None and args.reasoning is not None:
            row["reasoning"] = args.reasoning
            thinking["mode"] = args.reasoning
            row["thinking"] = thinking
        if "budget" not in thinking and args.reasoning_budget is not None:
            if isinstance(args.reasoning_budget, bool) or not re.fullmatch(r"-?[0-9]+", str(args.reasoning_budget)):
                raise QualifyError(f"--reasoning-budget must be an integer (it is {args.reasoning_budget!r})")
            thinking["budget"] = int(args.reasoning_budget)
            row["thinking"] = thinking
    if row is not None:
        _refuse_row_thinking(args, row, thinking)
    reasoning = args.reasoning
    if reasoning is None and thinking.get("mode") in ("on", "off"):
        reasoning = thinking["mode"]
    if reasoning is None and row and row.get("reasoning") in ("on", "off"):
        reasoning = row["reasoning"]
    if reasoning is None:
        reasoning = "off"
    budget = args.reasoning_budget
    if budget is None and "budget" in thinking:
        budget = thinking.get("budget")
    if ephemeral and row is not None:
        if engine == "llama.cpp":
            if kv is None:
                kv = "q8_0"
            row["kv"] = kv
        elif engine == "strata":
            if kv is None:
                kv = _strata_config_kv(real_ephemeral_host or "") or "int8"
            row["kv"] = kv
        elif engine in ("vllm", "sglang"):
            if not _is_filled_meta(row.get("quant")):
                inferred = _infer_config_quant(real_ephemeral_host or "")
                if inferred:
                    row["quant"] = inferred
                else:
                    raise QualifyError(
                        f"{engine} candidate requires quant (or quantization_config.quant_method in config.json)"
                    )
            if not isinstance(kv, str) or not kv.strip():
                raise QualifyError(f"{engine} candidate requires kv")
            tool_parser = row.get("tool_parser")
            if not isinstance(tool_parser, str) or not tool_parser.strip():
                raise QualifyError(f"{engine} candidate requires tool_parser")
            reasoning_parser = row.get("reasoning_parser")
            if engine == "sglang":
                if not isinstance(reasoning_parser, str) or not reasoning_parser.strip():
                    raise QualifyError("sglang candidate requires reasoning_parser")
            elif engine == "vllm":
                if reasoning == "on" and (not isinstance(reasoning_parser, str) or not reasoning_parser.strip()):
                    raise QualifyError("vllm candidate with reasoning on requires reasoning_parser")
                if reasoning == "off" and reasoning_parser is not None:
                    raise QualifyError("vllm candidate with reasoning off must not set reasoning_parser")
    # A named row is served with its own settings; a bare GGUF with the plan's.
    if row is not None:
        served_thinking = {key: thinking.get(key) for key in THINKING_FIELDS}
    else:
        served_thinking = dict.fromkeys(THINKING_FIELDS)
        served_thinking.update(mode=reasoning, budget=args.reasoning_budget)
    end, gen = far_end_and_gen(ctx, reasoning, budget)
    if end <= 8000:
        raise QualifyError(
            f"the served window ({ctx}) leaves a far end of {end} tokens, "
            "at or below the sweep's 8000-token shallow point"
        )
    profile_output = row.get("output_tokens") if row else None
    stages = [part for part in (args.stages or "").split(",") if part]
    window = window_plan(ctx, profile_output, stages, row, tokenizer)
    fit_only = bool(args.fit_only)
    suite_skipped = fit_only or bool(args.no_suite)
    if window["action"] in ("refuse", "unknown") and not suite_skipped and not args.dry_run:
        raise QualifyError(window["message"])

    ref_ids = _reference_ids()
    refs_apply = True
    if stages and not any(stage in ref_ids or stage.startswith("ref-") for stage in stages):
        refs_apply = False
    reference_stages = []
    for ref in sorted(ref_ids):
        prefix = ref.split("-", 1)[0]
        if not stages or ref in stages or prefix in stages:
            reference_stages.append(ref)
    flags = profiling_contract.flags(engine)
    serve_argv = ["serve", model, "--ctx", str(ctx)]
    if backend:
        serve_argv += ["--backend", backend]
    serve_argv += extra_tokens
    serve_argv += flags
    phases = ["preflight", "pre-hook", "serve", "smoke", "speed"]
    if not args.skip_window:
        phases.append("window")
    gguf_bare = bool(gguf and engine == "llama.cpp" and not ephemeral)
    reuse_server = bool(not gguf_bare and not fit_only and not args.no_suite)
    phases += ["depth", "memory"]
    if reuse_server:
        phases += ["suite", "stop-server"]
    else:
        phases.append("stop-server")
        if not fit_only and not args.no_suite:
            phases.append("suite")
    phases += ["summarise", "post-hook"]
    slug_src = f"{engine}-{os.path.basename(model)}".lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug_src).strip("-")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    job_id = f"{stamp}-{slug}"[:64].strip("-")
    instrument = _recorded_instrument(_plan_instrument())
    ephemeral_doc = None
    if ephemeral and row is not None and cand_name:
        ephemeral_row = dict(row)
        ephemeral_row["extra"] = " ".join(extra_tokens)
        ephemeral_row["reasoning"] = reasoning
        if backend is not None:
            ephemeral_row["backend"] = backend
        if kv is not None:
            ephemeral_row["kv"] = kv
        if kv_v is not None and kv_v != kv:
            ephemeral_row["kv_v"] = kv_v
        ephemeral_doc = _build_ephemeral_profiles_doc(
            ephemeral_row,
            cand_name,
            row.get("card"),
            row.get("mode"),
        )
        _validate_ephemeral_profiles_doc(ephemeral_doc)
    profile_name = cand_name if ephemeral else (None if row is None else model)
    plan = {
        "engine": engine,
        "engine_cli": args.engine or engine,
        "model": model,
        "gguf": gguf_bare,
        "reuse_server": reuse_server,
        "profile": profile_name,
        "profiles_file": None if ephemeral else (args.profiles_file or row_file),
        "ctx": ctx,
        "backend": backend,
        "tokenizer": tokenizer,
        "kv": kv,
        "kv_v": kv_v,
        "extra": extra_tokens,
        "reasoning": reasoning,
        "reasoning_budget": budget,
        "thinking": served_thinking,
        "stages": stages,
        "refs_repeat": refs,
        "refs_apply": refs_apply,
        "reference_stages": reference_stages,
        "absorb_max_s": absorb,
        "skip_window": bool(args.skip_window),
        "no_suite": bool(args.no_suite),
        "fit_only": fit_only,
        "dry_run": bool(args.dry_run),
        "foreground": bool(args.foreground),
        "profiling": {"flags": flags},
        "serve_argv": serve_argv,
        "speed_sizes": speed_sizes(ctx),
        "far_end": end,
        "gen": gen,
        "window": window,
        "phases": phases,
        "hooks": {
            "pre": os.environ.get("A770B_QUALIFY_PRE") or None,
            "post": os.environ.get("A770B_QUALIFY_POST") or None,
        },
        "row_fields": _row_fields(row),
        "job_id": job_id,
        "useful_ctx_rule": profiling_contract.RULE_NAME,
        "reference_ids": sorted(ref_ids),
        "artifact": row.get("model") if row and isinstance(row.get("model"), str) else os.path.basename(model),
    }
    if args.candidate:
        plan["candidate_file"] = args.candidate
    if ephemeral_doc is not None:
        plan["ephemeral_profiles_doc"] = ephemeral_doc
    if instrument:
        plan["instrument"] = instrument
    return plan


def _plan_instrument() -> str | None:
    """The kit version at the moment a plan is built. Later reads must not call this again."""
    try:
        import profiles

        return profiles.kit_instrument()
    except (OSError, ValueError, ImportError):
        return None


def _recorded_instrument(*values) -> str | None:
    """A version a run wrote down. Empty and unknown are not a version."""
    for value in values:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if text and text != "unknown":
            return text
    return None


def _suite_ran(suite) -> bool:
    """True when a suite note exists. The empty assemble placeholder did not run."""
    if not isinstance(suite, dict):
        return False
    if isinstance(suite.get("unmerged"), str) and suite["unmerged"].strip():
        return True
    if isinstance(suite.get("kept_attempts"), list) and suite["kept_attempts"]:
        return True
    stages = suite.get("stages")
    if isinstance(stages, list) and any(isinstance(stage, dict) for stage in stages):
        return True
    if suite.get("completed") is True or suite.get("completed") is False:
        return True
    source = suite.get("source")
    return isinstance(source, str) and bool(source.strip())


def _run_instrument(_plan, suite) -> str | None:
    """The version this run recorded.

    The suite note wins. Once a suite ran, a missing recording is not filled
    from the plan, and an unmerged note has no single version. The live tree
    is not consulted. The plan's own value is not a recorded result: callers
    that may show it say that it is planned, and only when the suite never ran.
    """
    if not isinstance(suite, dict):
        return None
    if isinstance(suite.get("unmerged"), str) and suite["unmerged"].strip():
        return None
    recorded = _recorded_instrument(suite.get("instrument"))
    if _suite_ran(suite):
        return recorded
    return None


def _row_fields(row: dict | None) -> dict:
    if not row:
        return {}
    keep = (
        "model",
        "quant",
        "tool_parser",
        "reasoning",
        "reasoning_parser",
        "vllm_image",
        "ctx",
        "kv",
        "kv_v",
        "extra",
        "card",
        "backend",
        "mode",
        "engine",
        "family",
        "output_tokens",
        "artifact",
        "engine_tested",
        "image_options",
        "params_b",
        "architecture",
        "category",
        "weight_class",
        "source",
        "checkpoint",
        "sampling",
        "capability",
        "capability_source",
        "task",
        "use_for",
        "measured_on",
        "task_t1",
        "fit",
    )
    return {key: row.get(key) for key in keep if key in row}


def format_plan(plan: dict) -> str:
    """One readable plan. Measurement switches appear only in the serve argv."""
    lines = [
        "qualify dry-run" if plan.get("dry_run") else "qualify plan",
        f"engine: {plan['engine']}",
        f"instrument: {_recorded_instrument(plan.get('instrument')) or 'not recorded'}",
        f"model: {plan['model']}",
        "phases: " + ", ".join(plan["phases"]),
        "serve-argv: " + " ".join(shlex.quote(str(part)) for part in plan["serve_argv"]),
        f"speed sizes: {plan['speed_sizes']} (each size is at most ctx-1024)",
        f"far end: {plan['far_end']} tokens (generation budget {plan['gen']})",
        f"window: {plan['window']['message']}",
        f"hooks: pre={plan['hooks']['pre'] or 'unset'} post={plan['hooks']['post'] or 'unset'}",
        f"job id would be: {plan['job_id']}",
        "starts nothing" if plan.get("dry_run") else "ready",
    ]
    if plan.get("absorb_max_s") is not None:
        lines.append(f"absorb max: {plan['absorb_max_s']} seconds")
    else:
        lines.append("absorb max: no limit (decode is not read)")
    if plan.get("fit_only"):
        lines.append("fit-only: the suite is skipped")
    return "\n".join(lines) + "\n"


def cmd_plan(argv: list[str]) -> int:
    emit = None
    if argv and argv[0] == "--emit":
        if len(argv) < 2:
            raise QualifyError("plan --emit needs a path")
        emit = argv[1]
        argv = argv[2:]
    plan = build_plan(argv)
    if plan["dry_run"]:
        sys.stdout.write(format_plan(plan))
        return 0
    if plan["window"]["action"] in ("refuse", "unknown") and not plan["fit_only"] and not plan["no_suite"]:
        raise QualifyError(plan["window"]["message"])
    payload = json.dumps(plan, indent=2) + "\n"
    if emit:
        if os.path.islink(emit):
            raise QualifyError("refusing to write a symlink")
        _write_private(emit, payload)
    else:
        sys.stdout.write(payload)
    return 0


def _write_private(path: str, text: str) -> None:
    """Create or replace a 0600 file. A symlink is left untouched."""
    if os.path.islink(path):
        raise QualifyError(f"refusing to write a symlink: {path}")
    parent = os.path.dirname(path) or "."
    if os.path.islink(parent):
        raise QualifyError(f"refusing to write through a symlink: {parent}")
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=parent)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if os.path.islink(path):
            raise QualifyError(f"refusing to write a symlink: {path}")
        os.replace(tmp, path)
        os.chmod(path, 0o600)
        tmp = ""
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _read_status(path: str) -> dict:
    data = _read_safe_json(path, check_parent=True)
    if not isinstance(data, dict):
        data = {}
    data.setdefault("trips", [])
    return data


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def status_merge(job: str, patch: dict) -> dict:
    """Lock, merge, and replace status.json. A terminal marker blocks writers."""
    if os.path.islink(job):
        raise QualifyError("refusing a symlink job directory")
    os.makedirs(job, mode=0o700, exist_ok=True)
    lock_path = os.path.join(job, ".status.lock")
    if os.path.islink(lock_path):
        raise QualifyError("refusing a symlink status lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        status_path = os.path.join(job, "status.json")
        if os.path.islink(status_path):
            raise QualifyError("refusing a symlink status file")
        current = _read_status(status_path)
        marked = any(os.path.exists(os.path.join(job, name)) for name in TERMINAL_MARKERS)
        if marked and not patch.get("_allow_terminal"):
            return current
        trip = patch.get("trip")
        event = patch.get("event")
        data = {
            key: value
            for key, value in patch.items()
            if key not in ("trip", "_allow_terminal", "event")
        }
        current.update(data)
        current["updated"] = _now()
        if "heartbeat" not in data:
            current.setdefault("heartbeat", current["updated"])
        if event:
            _append_event(job, f"{current['updated']} {event}")
        if trip:
            current.setdefault("trips", [])
            current["trips"].append(trip)
            _append_event(job, f"{trip.get('time', current['updated'])} {trip.get('rule', '')} {trip.get('line', '')}")
        current.setdefault("trips", [])
        _write_private(status_path, json.dumps(current, indent=2) + "\n")
        return current
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _append_event(job: str, line: str) -> None:
    path = os.path.join(job, "events.log")
    if os.path.islink(path):
        raise QualifyError("refusing a symlink events log")
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, (line.rstrip("\n") + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def proc_starttime(pid) -> str | None:
    try:
        with open(f"/proc/{int(pid)}/stat", encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, ValueError):
        return None
    # comm can contain ")". The state is the first field after the last ")".
    tail = text.rsplit(")", 1)[-1].split()
    if len(tail) < 20:
        return None
    if tail[0] in ("Z", "X"):
        return None
    return tail[19]


def pid_matches(pid, starttime) -> bool:
    if pid in (None, "", 0) or starttime in (None, ""):
        return False
    return proc_starttime(pid) == str(starttime)


def cmdline(pid) -> str:
    return " ".join(cmdline_argv(pid))


def cmdline_argv(pid) -> list[str]:
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as handle:
            raw = handle.read()
    except (OSError, ValueError):
        return []
    parts = raw.split(b"\0")
    return [part.decode("utf-8", "replace") for part in parts if part]


def runner_identity(pid, starttime, project: str, job: str | None = None) -> bool:
    """True when pid is this project's qualify.sh run and the start time matches."""
    if not pid_matches(pid, starttime):
        return False
    argv = cmdline_argv(pid)
    script = os.path.join(project, "harness", "qualify.sh")
    if len(argv) < 4:
        return False
    if os.path.basename(argv[0]) != "bash":
        return False
    if os.path.realpath(argv[1]) != os.path.realpath(script):
        return False
    if argv[2] != "run":
        return False
    if job is not None:
        if len(argv) < 5 or argv[3] != "--job":
            return False
        if os.path.realpath(argv[4]) != os.path.realpath(job):
            return False
    return True


def _terminal(job: str) -> str | None:
    for name in TERMINAL_MARKERS:
        if os.path.exists(os.path.join(job, name)):
            return name
    return None


def _age_seconds(stamp) -> float | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        parsed = time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return time.time() - calendar.timegm(parsed)


def _systemd_unit_active(job: str) -> bool:
    """True only when this job's unit is active. A missing systemctl is not active."""
    path = os.path.join(job, "job.json")
    if not os.path.isfile(path) or os.path.islink(path):
        return False
    try:
        document = _load_json(path)
    except QualifyError:
        return False
    if document.get("launch") != "systemd":
        return False
    unit = "qualify-" + os.path.basename(job.rstrip("/"))
    try:
        run = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return run.returncode == 0 and run.stdout.strip() == "active"


def status_show(job: str) -> dict:
    """Read status. A dead running pid is lost. A queued pid-less job has a handshake grace."""
    path = os.path.join(job, "status.json")
    current = _read_status(path)
    state = current.get("state")
    if state not in ("queued", "running"):
        return current
    if pid_matches(current.get("pid"), current.get("pid_starttime")):
        return current
    if _terminal(job):
        # The runner writes its marker before its last status. It is dead now, so a
        # second read is final.
        current = _read_status(path)
        if current.get("state") not in ("queued", "running"):
            return current
        return status_merge(job, {
            "state": "lost",
            "reason": "runner exited after its terminal marker",
            "_allow_terminal": True,
        })
    # init_job writes queued with no pid. status during the 10s handshake must not call it lost.
    if state == "queued" and not current.get("pid"):
        age = _age_seconds(current.get("started"))
        if age is None or age <= 15:
            return current
        if _systemd_unit_active(job):
            return current
    if current.get("state") != "lost":
        current = status_merge(job, {"state": "lost", "reason": "runner pid is gone"})
    return current


_SUITE_STAGE_LINE_RE = re.compile(r"^stage ([^:\s]+):\s*(.*)$")
_SUITE_PASS_LOG_RE = re.compile(r"^suite-pass-([0-9]+)\.log$")


def _read_safe_text(path: str, *, check_parent: bool = False) -> str | None:
    """Read a regular non-symlink file, returning None on any link or error."""
    if not path or os.path.islink(path):
        return None
    if check_parent:
        parent = os.path.dirname(os.path.abspath(path))
        if os.path.islink(parent):
            return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", "replace")


def _read_safe_json(path: str, *, check_parent: bool = False) -> dict | None:
    text = _read_safe_text(path, check_parent=check_parent)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _parse_iso_utc(stamp) -> float | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        parsed = time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return float(calendar.timegm(parsed))


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes > 0:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _read_mem_available_gib() -> str:
    text = _read_safe_text("/proc/meminfo")
    if text is None:
        return "unavailable"
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    kb = int(parts[1])
                except ValueError:
                    return "unavailable"
                return f"{kb / (1024.0 * 1024.0):.2f} GiB"
    return "unavailable"


def _planned_suite_total(plan: dict | None) -> int | None:
    """Count kit stages and reference exercises selected by plan['stages']."""
    suite_doc = _read_safe_json(os.path.join(PROJECT, "kit", "suite.json"))
    if not isinstance(suite_doc, dict) or not isinstance(suite_doc.get("stages"), list):
        return None
    ref_path = os.path.join(PROJECT, "kit", "reference", "reference.json")
    ref_items: list[dict] = []
    if os.path.lexists(ref_path):
        ref_doc = _read_safe_json(ref_path)
        if not isinstance(ref_doc, dict) or not isinstance(ref_doc.get("entries"), list):
            return None
        ref_items = [x for x in ref_doc["entries"] if isinstance(x, dict)]
    raw_stages = plan.get("stages") if isinstance(plan, dict) else None
    filt = [s for s in raw_stages if isinstance(s, str) and s] if isinstance(raw_stages, list) else []

    def _selected(sid: str) -> bool:
        return not filt or any(sid == f or sid.startswith(f + "-") for f in filt)

    count = 0
    for item in suite_doc["stages"]:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and _selected(item["id"]):
            count += 1
    for item in ref_items:
        sid = item.get("id")
        if isinstance(sid, str) and _selected(sid):
            count += 1
    return count if count > 0 else None


def _suite_progress(job: str, plan: dict | None) -> tuple[int, int, int | None, bool]:
    """Return (completed, passed, total, has_artifacts) without mutating files."""
    phases_dir = os.path.join(job, "phases")
    evidence_dir = os.path.join(job, "evidence")
    seen: dict[str, bool] = {}
    has_artifacts = False

    if not os.path.islink(phases_dir) and os.path.isdir(phases_dir):
        logs: list[tuple[int, str]] = []
        try:
            entries = os.listdir(phases_dir)
        except OSError:
            entries = []
        for entry in entries:
            match = _SUITE_PASS_LOG_RE.match(entry)
            if match:
                logs.append((int(match.group(1)), os.path.join(phases_dir, entry)))
        if logs:
            has_artifacts = True
        for _pass_no, log_path in sorted(logs):
            text = _read_safe_text(log_path)
            if text is None:
                continue
            for line in text.splitlines():
                m = _SUITE_STAGE_LINE_RE.match(line)
                if not m:
                    continue
                stage_id, rest = m.group(1), m.group(2)
                seen[stage_id] = bool(re.search(r"\bworking=true\b", rest))

    suite_data = None
    if not os.path.islink(evidence_dir) and os.path.isdir(evidence_dir):
        suite_path = os.path.join(evidence_dir, "suite.json")
        if os.path.lexists(suite_path):
            has_artifacts = True
        suite_data = _read_safe_json(suite_path)

    if not seen and isinstance(suite_data, dict):
        stages_list = suite_data.get("stages")
        if isinstance(stages_list, list):
            for idx, item in enumerate(stages_list):
                if not isinstance(item, dict):
                    continue
                key = str(item.get("id") or f"#{idx}")
                seen[key] = item.get("working") is True

    total = _planned_suite_total(plan)
    completed = len(seen)
    passed = sum(1 for ok in seen.values() if ok)
    return completed, passed, total, has_artifacts


def _strata_run_log_path(value: str) -> str | None:
    candidate = value.strip()
    if not candidate or os.path.islink(candidate):
        return None
    if os.path.isdir(candidate) or not candidate.endswith(".log"):
        candidate = os.path.join(candidate, "engine.log")
    if os.path.islink(candidate):
        return None
    return candidate


def _extract_strata_log(data: dict | None, keys: tuple[str, ...]) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in keys:
        val = data.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        if key in ("log_dir", "run"):
            candidate = _strata_run_log_path(val)
        else:
            candidate = val.strip()
            if os.path.islink(candidate):
                continue
        if candidate:
            return candidate
    return None


def _status_engine_log(
    job: str,
    state: str,
    engine: str | None,
    started_epoch: float | None = None,
) -> str:
    if state == "running" and engine == "strata":
        data_root = os.environ.get("A770B_DATA", "")
        if data_root and not os.path.islink(data_root):
            logs_dir = os.path.join(data_root, "logs")
            if not os.path.islink(logs_dir) and os.path.isdir(logs_dir):
                instance = _read_safe_json(os.path.join(logs_dir, "strata-instance.json"), check_parent=True)
                found = _extract_strata_log(instance, ("run",))
                if found:
                    return found
                pointer_text = _read_safe_text(os.path.join(logs_dir, "serve-evidence.path"), check_parent=True)
                if pointer_text and started_epoch is not None:
                    target = pointer_text.splitlines()[0].strip()
                    if target and not os.path.islink(target) and not os.path.islink(os.path.dirname(os.path.abspath(target))):
                        try:
                            target_st = os.lstat(target)
                        except OSError:
                            target_st = None
                        if (
                            target_st is not None
                            and stat.S_ISREG(target_st.st_mode)
                            and target_st.st_mtime >= started_epoch
                        ):
                            target_doc = _read_safe_json(target, check_parent=True)
                            found = _extract_strata_log(target_doc, ("log_path", "engine_log", "log_dir"))
                            if found:
                                return found
    phases_dir = os.path.join(job, "phases")
    if not os.path.islink(phases_dir) and os.path.isdir(phases_dir):
        for name in ("engine.log", "serve.log"):
            candidate = os.path.join(phases_dir, name)
            if not os.path.islink(candidate) and os.path.isfile(candidate):
                return candidate
    return "none"


def status_human(job: str) -> str:
    """Format a concise human-readable status summary.

    Delegates to status_show, which may mark a dead runner lost; finished jobs
    and live runners are never modified.
    """
    job_doc = _read_safe_json(os.path.join(job, "job.json"), check_parent=True)
    job_id = os.path.basename(job.rstrip("/")) or str((job_doc or {}).get("job_id") or "")
    status_path = os.path.join(job, "status.json")
    if os.path.lexists(status_path) and _read_safe_json(status_path, check_parent=True) is None:
        return f"job: {job_id} (unknown, reason: unreadable status.json)\n"
    current = status_show(job)
    plan = _read_safe_json(os.path.join(job, "plan.json"), check_parent=True)

    state = str(current.get("state") or "unknown")
    reason = current.get("reason")
    reason_suffix = f", reason: {reason}" if reason else ""
    lines = [f"job: {job_id} ({state}{reason_suffix})"]

    engine = None
    if isinstance(plan, dict):
        engine = plan.get("engine") if isinstance(plan.get("engine"), str) else None
        model = plan.get("model") if isinstance(plan.get("model"), str) else None
        ctx = plan.get("ctx")
        if engine and model and ctx is not None:
            target = f"target: {engine} · {model} · ctx {ctx}"
            profile = plan.get("profile")
            if isinstance(profile, str) and profile:
                target += f" · profile {profile}"
            lines.append(target)

    phases_list = plan.get("phases") if isinstance(plan, dict) and isinstance(plan.get("phases"), list) else []
    phase = str(current.get("phase") or "unknown")
    phase_index = f" ({phases_list.index(phase) + 1}/{len(phases_list)})" if phase in phases_list else ""
    now_epoch = time.time()
    started_epoch = _parse_iso_utc(current.get("started"))
    if state in ("finished", "failed", "stopped", "lost"):
        ended_epoch = _parse_iso_utc(current.get("updated"))
    elif state in ("queued", "running"):
        ended_epoch = now_epoch
    else:
        ended_epoch = None
    elapsed_s = (ended_epoch - started_epoch) if (started_epoch is not None and ended_epoch is not None) else None
    lines.append(f"phase: {phase}{phase_index} · elapsed {_format_duration(elapsed_s)}")

    if "suite" in phases_list:
        completed, passed, total, has_artifacts = _suite_progress(job, plan)
        if has_artifacts or phase == "suite":
            if total is not None:
                suite_line = f"suite: {completed}/{total} stages completed"
            else:
                suite_line = f"suite: {completed} stages completed"
            if completed > 0 or passed > 0:
                suite_line += f" ({passed} passed)"
            if state == "running" and phase == "suite":
                stage_start_text = _read_safe_text(os.path.join(job, "stage-start"), check_parent=True)
                if stage_start_text:
                    raw_epoch = stage_start_text.strip()
                    if re.fullmatch(r"[0-9]+", raw_epoch):
                        suite_line += f" · suite elapsed {_format_duration(now_epoch - int(raw_epoch))}"
            lines.append(suite_line)

    lines.append(f"engine log: {_status_engine_log(job, state, engine, started_epoch)}")

    evidence_dir = os.path.join(job, "evidence")
    serve_data = None
    if not os.path.islink(evidence_dir) and os.path.isdir(evidence_dir):
        serve_data = _read_safe_json(os.path.join(evidence_dir, "serve.json"))
    vram_after = serve_data.get("vram_after_load") if isinstance(serve_data, dict) else None
    vram_cap = serve_data.get("vram_cap") if isinstance(serve_data, dict) else None
    after_ok = isinstance(vram_after, (int, float)) and not isinstance(vram_after, bool)
    cap_ok = isinstance(vram_cap, (int, float)) and not isinstance(vram_cap, bool)
    if after_ok and cap_ok:
        vram_text = f"{float(vram_after):.2f}/{float(vram_cap):.2f} GiB"
    elif after_ok:
        vram_text = f"{float(vram_after):.2f} GiB"
    else:
        vram_text = "not recorded"
    lines.append(f"memory: VRAM {vram_text} · MemAvailable {_read_mem_available_gib()}")

    floor_text = _read_safe_text(os.path.join(job, "strata-floor.json"), check_parent=True)
    floor_nonempty = bool(floor_text and floor_text.strip())
    trips = current.get("trips") if isinstance(current.get("trips"), list) else []
    if floor_nonempty:
        trips_text = "strata_floor_stop"
    elif not trips:
        trips_text = "none"
    else:
        latest = trips[-1] if isinstance(trips[-1], dict) else {}
        rule = str(latest.get("rule") or "unknown")
        if rule == "strata_floor_stop":
            trips_text = "strata_floor_stop"
        else:
            raw_line = " ".join(str(latest.get("line") or "").split())
            if len(raw_line) > 120:
                raw_line = raw_line[:120]
            trips_text = f"{len(trips)} ({rule}: {raw_line})" if raw_line else f"{len(trips)} ({rule})"
    lines.append(f"trips: {trips_text}")
    return "\n".join(lines) + "\n"


def job_dir(data_root: str, job_id: str) -> str:
    if not JOB_ID_RE.match(job_id or "") or ".." in job_id:
        raise QualifyError(f"refusing job id {job_id!r}")
    return os.path.join(data_root, "qualify", job_id)


def scrub_argv(argv: list) -> list:
    """Drop key switches. Underscores fold the same way vLLM and SGLang do."""
    cleaned = []
    skip = False
    for token in argv:
        text = str(token)
        if skip:
            skip = False
            continue
        name = _option_name(text)
        if name == "--api-key":
            if "=" not in text:
                skip = True
            continue
        cleaned.append(token)
    return cleaned


def git_revision(project: str) -> dict:
    try:
        rev = subprocess.run(
            ["git", "-C", project, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        dirty = subprocess.run(
            ["git", "-C", project, "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"revision": "unknown", "dirty": "unknown"}
    revision = rev.stdout.strip() if rev.returncode == 0 else "unknown"
    flag = "unknown" if dirty.returncode != 0 else bool(dirty.stdout.strip())
    return {"revision": revision, "dirty": flag}


def opencode_version(project: str) -> str:
    """Version from the project helper after its version-1 check. Else unknown."""
    forced = os.environ.get("A770B_QUALIFY_OPENCODE_VERSION")
    if forced:
        return forced
    script = """
set -uo pipefail
source "$1/harness/env.sh" || exit 1
if ! a770b_opencode_v1_ok; then
  share=${A770B_OPENCODE_HOME:-}
  if [ -n "$share" ] && [ -x "$share/opencode" ]; then
    A770B_OPENCODE_BIN=$share
    export A770B_OPENCODE_BIN
  fi
fi
a770b_opencode_v1_ok || exit 1
bin=$(a770b_opencode_bin) || exit 1
OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1 "$bin/opencode" --version | head -n 1
"""
    try:
        run = subprocess.run(
            ["bash", "-c", script, "oc", project],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if run.returncode != 0:
        return "unknown"
    return run.stdout.strip() or "unknown"


def init_job(job: str, plan: dict, launch: str) -> None:
    """Write job.json and the first status. The directory already exists."""
    if os.path.islink(job):
        raise QualifyError("refusing a symlink job directory")
    for name in ("evidence", "scratch", "phases"):
        path = os.path.join(job, name)
        if os.path.islink(path):
            raise QualifyError(f"refusing a symlink: {path}")
        os.makedirs(path, mode=0o700, exist_ok=True)
    started = _now()
    document = {
        "inputs": {
            "engine": plan["engine"],
            "model": plan["model"],
            "ctx": plan["ctx"],
            "backend": plan["backend"],
            "kv": plan["kv"],
            "kv_v": plan["kv_v"],
            "extra": plan["extra"],
            "reasoning": plan["reasoning"],
            "reasoning_budget": plan["reasoning_budget"],
            "stages": plan["stages"],
            "refs_repeat": plan["refs_repeat"],
            "absorb_max_s": plan["absorb_max_s"],
            "fit_only": plan["fit_only"],
            "skip_window": plan["skip_window"],
            "no_suite": plan["no_suite"],
            "tokenizer": plan["tokenizer"],
            "row_fields": plan.get("row_fields") or {},
        },
        "argv": scrub_argv(plan["serve_argv"]),
        "profiling": {"flags": list(plan["profiling"]["flags"])},
        "git": git_revision(PROJECT),
        "image": "unknown",
        "opencode": opencode_version(PROJECT),
        "started": started,
        "engine": plan["engine"],
        "window": plan["window"],
        "launch": launch,
        "phases": plan["phases"],
        "useful_ctx_rule": plan["useful_ctx_rule"],
        "far_end": plan["far_end"],
        "speed_sizes": plan["speed_sizes"],
    }
    label = os.environ.get("A770B_HOST_LABEL")
    if label:
        document["host_label"] = label
    _write_private(os.path.join(job, "job.json"), json.dumps(document, indent=2) + "\n")
    _write_private(os.path.join(job, "plan.json"), json.dumps(plan, indent=2) + "\n")
    status_merge(
        job,
        {
            "state": "queued",
            "phase": "preflight",
            "started": started,
            "heartbeat": started,
            "pid": None,
            "pid_starttime": None,
            "reason": None,
            "trips": [],
        },
    )


def free_gib(path: str) -> float:
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize / float(1024 ** 3)


def preflight(job: str) -> dict:
    """Free-space floor and, for a GGUF, the weights file. The gate is the shell's."""
    plan = _load_json(os.path.join(job, "plan.json"))
    data = os.environ.get("A770B_DATA") or os.path.dirname(os.path.dirname(job))
    floor = float(os.environ.get("A770B_QUALIFY_MIN_FREE_GIB") or "2")
    free = free_gib(data)
    if free < floor:
        raise QualifyError(
            f"free space {free:.2f} GiB on the data directory is below {floor} GiB"
        )
    weights = "not-a-gguf"
    if plan.get("gguf"):
        import model_resolve

        try:
            # The mount check refuses a symlink a container would follow outside
            # the configured directory. A host-only lookup does not.
            weights = str(model_resolve.resolve_mount(os.path.basename(plan["model"]))["resolved"])
        except model_resolve.ResolveError as exc:
            raise QualifyError(str(exc)) from exc
        if not os.path.isfile(weights) or os.path.islink(weights):
            raise QualifyError("weights are not a regular file under the models directory")
    report = {
        "free_gib": round(free, 3),
        "floor_gib": floor,
        "weights": os.path.basename(weights) if weights != "not-a-gguf" else weights,
        "revision": git_revision(PROJECT),
        "window": plan.get("window"),
    }
    _write_private(
        os.path.join(job, "evidence", "preflight.json"),
        json.dumps(report, indent=2) + "\n",
    )
    return report


def confirm_server(job: str, log_text: str, host: str, port: int) -> dict:
    """Call confirm_started and store the receipt. Pending is not invented."""
    plan = _load_json(os.path.join(job, "plan.json"))
    engine = plan["engine"]
    confirmed = profiling_contract.confirm_started(
        engine,
        host,
        int(port),
        log_text,
        os.environ.get("A770B_API_KEY_FILE"),
    )
    body = profiling_contract.receipt(engine, confirmed)
    path = os.path.join(job, "evidence", "profiling-start.json")
    profiling_contract.write_receipt(path, body)
    os.chmod(path, 0o600)
    return body


def _figure(value, unit: str, depth, source: str, reason: str | None = None) -> dict:
    if value is None or value == "unknown":
        return {
            "value": "unknown",
            "unit": unit,
            "depth_tokens": depth,
            "source": source,
            "reason": reason or "not measured",
        }
    return {
        "value": value,
        "unit": unit,
        "depth_tokens": depth,
        "source": source,
    }


def _check(name, result, evidence, rule, reason=None) -> dict:
    item = {"name": name, "result": result, "evidence": evidence, "rule": rule}
    if result not in ("pass", "fail", "unknown", "skipped"):
        item["result"] = "unknown"
        item["reason"] = "bad check value"
        return item
    if result in ("pass", "fail") and not evidence:
        item["result"] = "unknown"
        item["reason"] = "no evidence path"
    elif reason:
        item["reason"] = reason
    elif result == "unknown":
        item["reason"] = "not established"
    return item


def _compute_verdict(
    plan: dict,
    checks: list[dict],
    missing: list[str],
    *,
    job: str | None = None,
    abort_reason: str | None = None,
) -> str:
    """Return 'pass' when every non-skipped check passed and no statistic is missing."""
    if abort_reason or plan.get("fit_only") or plan.get("no_suite") or plan.get("skip_window") or missing:
        return VERDICT
    if job:
        status_state = _read_status(os.path.join(job, "status.json")).get("state")
        if status_state in ("failed", "stopped", "lost"):
            return VERDICT
        if (
            os.path.exists(os.path.join(job, "FAILED"))
            or os.path.exists(os.path.join(job, "STOPPED"))
            or os.path.exists(os.path.join(job, "STOP_REQUESTED"))
        ):
            return VERDICT
    non_skipped = [item for item in checks if item.get("result") != "skipped"]
    if non_skipped and all(item.get("result") == "pass" for item in non_skipped):
        return "pass"
    return VERDICT


def _switches(engine: str, receipt: dict | None) -> dict:
    if not isinstance(receipt, dict) or "confirmed" not in receipt:
        return _check(
            "switches-confirmed",
            "unknown",
            None,
            "every contract confirm key is present and true",
            "absent or pending receipt",
        )
    confirmed = receipt.get("confirmed")
    if not isinstance(confirmed, dict):
        confirmed = {}
    if any(value == "pending" for value in confirmed.values()):
        return _check(
            "switches-confirmed",
            "unknown",
            "evidence/profiling-start.json",
            "every contract confirm key is present and true",
            "pending receipt",
        )
    expected = profiling_contract.TABLE[engine]["confirm"]
    ok = all(confirmed.get(key) is True for key in expected)
    return _check(
        "switches-confirmed",
        "pass" if ok else "fail",
        "evidence/profiling-start.json",
        "every contract confirm key is present and true",
    )


def _apply_nulls(engine: str, receipt, requests: dict, delivered) -> dict:
    """Return the four dotted fields after the verbosity rule. Others stay put."""
    row = {
        "profiling": receipt if isinstance(receipt, dict) else {"engine": engine},
        "requests": dict(requests),
        "speed": {"delivered": delivered},
    }
    if not isinstance(row["profiling"], dict):
        row["profiling"] = {"engine": engine}
    row["profiling"].setdefault("engine", engine)
    profiling_contract.null_unconfirmed_verbosity(row)
    req = row.get("requests") or {}
    speed = row.get("speed") or {}
    return {
        "requests.prefill_tps": req.get("prefill_tps", "unknown"),
        "requests.decode_tps": req.get("decode_tps", "unknown"),
        "requests.length_stops": req.get("length_stops", "unknown"),
        "speed.delivered": speed.get("delivered", "unknown"),
    }


def _compaction(stages) -> dict:
    """Fail when a stage averages more than one compaction per four requests."""
    if not isinstance(stages, list) or not stages:
        return _check(
            "no-compaction-storm",
            "unknown",
            None,
            f"at most one compaction per {COMPACTION_PER_REQUESTS} requests",
            "the suite did not record compaction lines",
        )
    worst = 0.0
    have = False
    any_missing = False
    storm = False
    for stage in stages:
        if not isinstance(stage, dict):
            continue
        lines = stage.get("compaction_lines")
        requests = stage.get("requests")
        # bool is an int. A flag is not a count.
        if isinstance(lines, bool) or isinstance(requests, bool):
            any_missing = True
            continue
        if lines is None or requests in (None, 0, "unknown"):
            any_missing = True
            continue
        try:
            lines_n = float(lines)
            requests_n = float(requests)
        except (TypeError, ValueError):
            any_missing = True
            continue
        if requests_n <= 0:
            any_missing = True
            continue
        have = True
        ratio = lines_n / requests_n
        worst = max(worst, ratio)
        if lines_n * COMPACTION_PER_REQUESTS > requests_n:
            storm = True
    if storm:
        return _check(
            "no-compaction-storm",
            "fail",
            "evidence/suite.json",
            f"at most one compaction per {COMPACTION_PER_REQUESTS} requests",
        )
    if any_missing or not have:
        return _check(
            "no-compaction-storm",
            "unknown",
            "evidence/suite.json",
            f"at most one compaction per {COMPACTION_PER_REQUESTS} requests",
            "no stage recorded compaction",
        )
    ok = worst * COMPACTION_PER_REQUESTS <= 1.0
    return _check(
        "no-compaction-storm",
        "pass" if ok else "fail",
        "evidence/suite.json",
        f"at most one compaction per {COMPACTION_PER_REQUESTS} requests",
    )


_PHASE_ORDER = ("preflight", "pre-hook", "serve", "smoke", "speed", "window", "depth", "suite")
_CHECK_PHASE = {
    "load-ok": "serve",
    "fit-under-cap": "serve",
    "smoke-tool-call": "smoke",
    "window-no-resets": "window",
    "depth-probe": "depth",
    "suite-completed": "suite",
    "counted-stages-pass": "suite",
    "references-pass": "suite",
    "switches-confirmed": "serve",
    "no-compaction-storm": "suite",
}


def _floor_stop(job: str, abort_reason: str | None, stages) -> bool:
    """A host-memory floor stop is its own outcome, on the job or on one stage."""
    if abort_reason == "strata_floor_stop":
        return True
    if _read_status(os.path.join(job, "status.json")).get("reason") == "strata_floor_stop":
        return True
    return any(
        isinstance(stage, dict) and stage.get("outcome") == "strata_floor_stop"
        for stage in stages or []
    )


def _abort_phase(job: str, abort_reason: str | None = None) -> str | None:
    if abort_reason:
        reason = abort_reason
    else:
        status = _read_status(os.path.join(job, "status.json"))
        if status.get("state") != "failed":
            return None
        reason = status.get("reason")
    if reason == "load":
        return "serve"
    if reason == "strata_floor_stop":
        # The runner publishes the terminal reason after summarise. The phase
        # already on the status is the one that wrote the floor file.
        phase = _read_status(os.path.join(job, "status.json")).get("phase")
        if isinstance(phase, str) and phase:
            return phase
        return None
    if reason in _PHASE_ORDER:
        return reason
    return None


def _note_skipped(
    job: str,
    result: dict,
    checks: list,
    by_phase: dict,
    annotated: set,
    abort_reason: str | None = None,
) -> None:
    """Name the phase that aborted when a later check never ran."""
    abort = _abort_phase(job, abort_reason)
    if abort not in _PHASE_ORDER:
        return
    start = _PHASE_ORDER.index(abort)
    later = set(_PHASE_ORDER[start:])
    unmeasured = result.get("unmeasured") if isinstance(result.get("unmeasured"), list) else []
    have = {item.get("phase") for item in unmeasured if isinstance(item, dict)}
    for phase in _PHASE_ORDER[start + 1:]:
        if phase in have:
            continue
        if _phase_measured(phase, _evidence(job, f"{phase}.json")):
            continue
        item = {
            "command": "not run",
            "rc": 0,
            "log": f"phases/{phase}.log",
            "reason": f"skipped because {abort} failed",
            "phase": phase,
        }
        unmeasured.append(item)
        by_phase[phase] = item
        have.add(phase)
    result["unmeasured"] = unmeasured
    for check in checks:
        if check.get("result") != "unknown" or check.get("name") in annotated:
            continue
        phase = _CHECK_PHASE.get(check.get("name") or "")
        if phase not in later:
            continue
        why = by_phase.get(phase) or {
            "command": "not run",
            "rc": 0,
            "log": f"phases/{phase}.log",
            "reason": f"skipped because {abort} failed",
        }
        check["reason"] = (
            f"{why.get('reason')} (command {why.get('command')}, "
            f"exit {why.get('rc')}, log {why.get('log')})"
        )


def summarise(job: str, abort_reason: str | None = None) -> dict:
    """Build result.json and report.md from the job's evidence."""
    plan = _load_json(os.path.join(job, "plan.json"))
    job_doc = _load_json(os.path.join(job, "job.json"))
    collected_path = os.path.join(job, "evidence", "collected.json")
    collected = _load_json(collected_path) if os.path.isfile(collected_path) else {}
    receipt = None
    receipt_path = os.path.join(job, "evidence", "profiling-start.json")
    if os.path.isfile(receipt_path):
        try:
            receipt = _load_json(receipt_path)
        except QualifyError:
            receipt = None
    engine = plan["engine"]
    ctx = plan["ctx"]
    fit_only = bool(plan.get("fit_only"))
    window = plan.get("window") or {}
    depth = window.get("served_ctx", ctx)

    def unknown(unit, reason, source):
        return _figure("unknown", unit, depth, source, reason)

    yields = profiling_contract.TABLE[engine]["yields"]
    cannot_prefill = "prefill_tps" not in yields and engine != "llama.cpp"
    if engine == "strata":
        cannot_prefill = True
    speed_rows = collected.get("speed") if isinstance(collected.get("speed"), list) else []
    rendered_speed = []
    for row in speed_rows:
        if not isinstance(row, dict):
            continue
        at = row.get("depth_tokens")
        rendered_speed.append(
            {
                "depth_tokens": at,
                "engine_prefill": _figure(
                    row.get("engine_prefill"),
                    "tok/s",
                    at,
                    row.get("engine_source") or "engine",
                    row.get("engine_reason"),
                ),
                "engine_decode": _figure(
                    row.get("engine_decode"),
                    "tok/s",
                    at,
                    row.get("engine_source") or "engine",
                    row.get("engine_reason"),
                ),
                "client_prefill": _figure(
                    row.get("client_prefill"),
                    "tok/s",
                    at,
                    "bench client",
                ),
                "client_decode": _figure(
                    row.get("client_decode"),
                    "tok/s",
                    at,
                    "bench client",
                ),
            }
        )
    if engine == "strata":
        for row in rendered_speed:
            for key in ("engine_prefill", "engine_decode"):
                row[key] = _figure("unknown", "tok/s", row["depth_tokens"], "usage object", "usage object only")

    requests = collected.get("requests") if isinstance(collected.get("requests"), dict) else {}
    for key in ("prefill_tps", "decode_tps", "length_stops", "max_prompt_tokens", "max_completion_tokens"):
        requests.setdefault(key, None if engine == "llama.cpp" else "unknown")
    if engine == "strata":
        requests["prefill_tps"] = None
        requests["decode_tps"] = None
    delivered = collected.get("delivered", "unknown")
    dotted = _apply_nulls(engine, receipt, requests, delivered)

    suite = collected.get("suite") if isinstance(collected.get("suite"), dict) else {}
    if isinstance(collected.get("requests"), dict) and collected.get("requests"):
        suite = dict(suite)
        suite["requests"] = collected["requests"]
    stages = suite.get("stages") if isinstance(suite.get("stages"), list) else []
    bar = counted_pass_bar()
    counted = [s for s in stages if isinstance(s, dict) and s.get("counts_toward_pass", True) is not False]
    floor_stopped = _floor_stop(job, abort_reason, stages)
    if floor_stopped:
        # working null would otherwise count as a failed stage. The floor is
        # not a quality result, so the ratio is left unknown.
        passed = sum(1 for s in counted if s.get("working") is True) if counted else None
        ratio = None
        counted_result = "unknown"
        counted_reason = "strata floor stop"
    elif counted:
        passed = sum(1 for s in counted if s.get("working") is True)
        ratio = passed / len(counted)
        counted_result = "pass" if ratio >= bar else "fail"
        counted_reason = None
    else:
        passed = None
        ratio = None
        counted_result = "unknown"
        counted_reason = "no counted stages" if not fit_only else "suite skipped"
    refs = suite.get("references") if isinstance(suite.get("references"), dict) else {}
    attempts = refs.get("attempts")
    ref_passed = refs.get("passed")
    if not plan.get("refs_apply"):
        ref_check = _check("references-pass", "unknown", None, "every reference attempt passed", "no reference stage selected")
    elif attempts in (None, "unknown"):
        ref_check = _check("references-pass", "unknown", "evidence/suite.json" if suite else None, "every reference attempt passed", "reference attempts were not recorded")
    elif attempts == 0:
        ref_check = _check("references-pass", "unknown", "evidence/suite.json", "every reference attempt passed", "no reference attempt")
    else:
        ok = ref_passed == attempts
        ref_check = _check(
            "references-pass",
            "pass" if ok else "fail",
            "evidence/suite.json",
            "every reference attempt passed",
            None if ok else f"{ref_passed} of {attempts} passed",
        )

    hooks = collected.get("hooks") if isinstance(collected.get("hooks"), dict) else {}
    hooks_present = os.path.isfile(os.path.join(job, "evidence", "hooks.json")) or ("pre_started" in hooks)
    if not hooks_present:
        post = _check("post-hook-ok", "unknown", None, "post-hook exit", "no hook record")
    elif not hooks.get("pre_started"):
        post = _check("post-hook-ok", "skipped", None, "post-hook exit", "not-run")
    else:
        code = hooks.get("post_code")
        if code == 0:
            post = _check("post-hook-ok", "pass", "evidence/hooks.json", "post-hook exit")
        elif isinstance(code, int):
            post = _check("post-hook-ok", "fail", "evidence/hooks.json", "post-hook exit", hooks.get("post_line"))
        else:
            post = _check("post-hook-ok", "unknown", "evidence/hooks.json", "post-hook exit", "post-hook result missing")

    vram = collected.get("vram_after_load")
    cap = collected.get("vram_cap")
    if isinstance(vram, (int, float)) and isinstance(cap, (int, float)) and not isinstance(vram, bool):
        fit = _check(
            "fit-under-cap",
            "pass" if vram <= cap else "fail",
            "evidence/serve.json",
            "VRAM after load is at or under the cap recorded in the serve evidence",
        )
    else:
        fit = _check(
            "fit-under-cap",
            "unknown",
            "evidence/serve.json" if os.path.isfile(os.path.join(job, "evidence", "serve.json")) else None,
            "VRAM after load is at or under the cap recorded in the serve evidence",
            "serve evidence has no VRAM reading or no cap",
        )
    load_ok = collected.get("load_ok")
    if load_ok is True:
        load = _check("load-ok", "pass", "evidence/serve.json", "the server became healthy")
    elif load_ok is False:
        load = _check("load-ok", "fail", "evidence/serve.json", "the server became healthy")
    else:
        load = _check("load-ok", "unknown", None, "the server became healthy", "no serve health record")
    smoke = collected.get("smoke") if isinstance(collected.get("smoke"), dict) else {}
    if smoke.get("tool") is True:
        smoke_check = _check("smoke-tool-call", "pass", "evidence/smoke.json", "one tool call returned")
    elif smoke.get("tool") is False:
        smoke_check = _check("smoke-tool-call", "fail", "evidence/smoke.json", "one tool call returned")
    else:
        smoke_check = _check("smoke-tool-call", "unknown", None, "one tool call returned", "smoke did not record a tool call")
    resets = collected.get("window_resets")
    if plan.get("skip_window"):
        window_check = _check("window-no-resets", "unknown", None, "the sweep recorded no reset", "window sweep skipped")
    elif isinstance(resets, int) and not isinstance(resets, bool) and resets <= 0:
        # kernel_resets_since can report -1 when an older reset ages out of the window.
        window_check = _check("window-no-resets", "pass", "evidence/window.json", "the sweep recorded no new reset")
    elif isinstance(resets, int) and not isinstance(resets, bool):
        window_check = _check("window-no-resets", "fail", "evidence/window.json", "the sweep recorded no new reset")
    else:
        window_check = _check("window-no-resets", "unknown", None, "the sweep recorded no reset", "no sweep record")
    if collected.get("depth_pass") is True:
        depth_check = _check("depth-probe", "pass", "evidence/depth.json", "the depth probe scored a pass")
    elif collected.get("depth_pass") is False:
        depth_check = _check("depth-probe", "fail", "evidence/depth.json", "the depth probe scored a pass")
    elif collected.get("depth_not_measured"):
        depth_check = _check(
            "depth-probe",
            "unknown",
            "evidence/depth.json",
            "the depth probe scored a pass",
            str(collected.get("depth_not_measured")),
        )
    else:
        depth_check = _check("depth-probe", "unknown", None, "the depth probe scored a pass", "no depth score")
    if fit_only or plan.get("no_suite"):
        suite_check = _check("suite-completed", "unknown", None, "the scheduled suite finished", "suite skipped")
    elif suite.get("completed") is True:
        suite_check = _check("suite-completed", "pass", "evidence/suite.json", "the scheduled suite finished")
    elif suite.get("completed") is False:
        suite_check = _check("suite-completed", "fail", "evidence/suite.json", "the scheduled suite finished")
    else:
        suite_check = _check("suite-completed", "unknown", None, "the scheduled suite finished", "no suite record")
    trips = _read_status(os.path.join(job, "status.json")).get("trips") or []
    fence = [t for t in trips if isinstance(t, dict)]
    if fence:
        fence_check = _check("no-fence-trips", "fail", "events.log", "the watchdog recorded no trip")
    else:
        fence_check = _check("no-fence-trips", "pass", "events.log", "the watchdog recorded no trip")
    hold = window.get("action")
    # Admitted on a recorded peak above the usable window: not refused, and not shown to hold.
    unshown = hold == "ok" and (window.get("headroom_left") or 0) < 0
    if hold == "ok" and not unshown:
        hold_check = _check(
            "usable-window-holds-kit",
            "pass",
            "job.json",
            "usable window holds the kit prompt",
        )
    elif hold == "refuse":
        hold_check = _check(
            "usable-window-holds-kit",
            "fail",
            "job.json",
            "usable window holds the kit prompt",
        )
    else:
        hold_check = _check(
            "usable-window-holds-kit",
            "unknown",
            "job.json",
            "usable window holds the kit prompt",
            window.get("message"),
        )
    card = collected.get("card_free") if isinstance(collected.get("card_free"), dict) else {}
    containers = card.get("containers")
    idle = card.get("idle_gib")
    now_vram = card.get("vram_gib")
    if containers == 0 and now_vram is None:
        card_check = _check(
            "card-free-after",
            "pass",
            "evidence/card.json",
            "no project container is running; VRAM is at or below idle plus tolerance when a reading exists",
            "no nvtop reading",
        )
    elif containers == 0 and isinstance(now_vram, (int, float)) and isinstance(idle, (int, float)) and not isinstance(now_vram, bool) and not isinstance(idle, bool):
        ok = now_vram <= idle + IDLE_VRAM_TOLERANCE_GIB
        card_check = _check(
            "card-free-after",
            "pass" if ok else "fail",
            "evidence/card.json",
            f"VRAM at or below idle plus {IDLE_VRAM_TOLERANCE_GIB} GiB and no project container",
        )
    elif containers == 0 and isinstance(now_vram, (int, float)) and not isinstance(now_vram, bool) and idle is None:
        card_check = _check(
            "card-free-after",
            "unknown",
            "evidence/card.json",
            "VRAM at or below idle plus tolerance",
            "no idle VRAM baseline",
        )
    elif containers not in (0, None):
        card_check = _check(
            "card-free-after",
            "fail",
            "evidence/card.json",
            "no project container is running",
        )
    else:
        card_check = _check(
            "card-free-after",
            "unknown",
            None,
            "no project container is running",
            "container state was not recorded",
        )

    useful, absorb_pair, limit = profiling_contract.absorb_window(
        ctx,
        plan.get("far_end"),
        collected.get("ttft_8k"),
        collected.get("ttft_far"),
        plan.get("absorb_max_s"),
        collected.get("depth_pass") if collected.get("depth_pass") is not None else None,
        bool(collected.get("unanswered")),
    )
    measured = dict(collected)
    if isinstance(absorb_pair, dict):
        measured["absorb"] = absorb_pair
    statistics = _statistics_from(measured, plan, dotted, useful)
    checks = [
        fit,
        load,
        smoke_check,
        window_check,
        depth_check,
        suite_check,
        _check(
            "counted-stages-pass",
            counted_result,
            "evidence/suite.json" if counted else None,
            f"counted stage pass ratio >= {bar}",
            counted_reason,
        ),
        ref_check,
        fence_check,
        _switches(engine, receipt),
        hold_check,
        _compaction(stages),
        post,
        card_check,
    ]
    missing = [
        field
        for field in required_statistic_fields(engine, _plan_backend(plan))
        if statistics.get(field) in (None, "unknown") or field not in statistics
    ]
    result = {
        "verdict": _compute_verdict(plan, checks, missing, job=job, abort_reason=abort_reason),
        "fit_result": fit_only,
        "engine": engine,
        "model": plan["model"],
        "ctx": ctx,
        "useful_ctx": useful if useful is not None else "unknown",
        "useful_ctx_rule": profiling_contract.RULE_NAME,
        "absorb_max_s": plan.get("absorb_max_s"),
        "absorb": absorb_pair,
        "decode_not_used_for_window": True,
        "window": window,
        "peak_prompt_tokens": collected.get("peak_prompt_tokens", "unknown"),
        "headroom_left": window.get("headroom_left"),
        "compaction": [
            {
                "stage": s.get("id"),
                "compaction_lines": s.get("compaction_lines", "unknown"),
                "requests": s.get("requests", "unknown"),
            }
            for s in stages
            if isinstance(s, dict)
        ],
        "speed": rendered_speed,
        "vram_after_load": _figure(vram, "GiB", depth, _vram_origin("serve evidence", collected.get("vram_source"))) if isinstance(vram, (int, float)) else unknown("GiB", "no reading", "serve evidence"),
        "vram_peak": _figure(collected.get("vram_peak"), "GiB", depth, _vram_origin("nvtop", collected.get("vram_peak_source"))) if isinstance(collected.get("vram_peak"), (int, float)) else unknown("GiB", "no reading", "nvtop"),
        "vram_cap": _figure(cap, "GiB", depth, "serve evidence") if isinstance(cap, (int, float)) else unknown("GiB", "cap not in serve evidence", "serve evidence"),
        "load_time_s": _figure(collected.get("load_s"), "s", depth, "serve") if isinstance(collected.get("load_s"), (int, float)) else unknown("s", "no load time", "serve"),
        "depth_score": collected.get("depth_score", "unknown"),
        "depth_tokens": collected.get("depth_tokens", plan.get("far_end")),
        "suite": suite,
        "counted": {"passed": passed, "runs": len(counted) if counted else 0, "bar": bar},
        "trips": trips,
        "profiling": receipt,
        "hooks": hooks,
        "revision": job_doc.get("git"),
        "checks": checks,
        "statistics": statistics,
        "missing_statistics": missing,
        "image": collected.get("image") or job_doc.get("image") or "unknown",
        "opencode": job_doc.get("opencode", "unknown"),
        "artifact": plan.get("artifact") or os.path.basename(str(plan.get("model") or "")),
        "instrument": _run_instrument(plan, suite) or "unknown",
        "ram_gb_extra": collected.get("ram_gb_extra", "unknown"),
        "thinking": plan.get("thinking"),
        "timeout_s": _timeout_seconds(stages),
        "profile_speed": collected.get("profile_speed") if isinstance(collected.get("profile_speed"), dict) else {},
        "depth_not_measured": collected.get("depth_not_measured"),
        "card_free": collected.get("card_free") if isinstance(collected.get("card_free"), dict) else {},
    }
    for key, value in dotted.items():
        result[key] = value
    unmeasured = collected.get("unmeasured") if isinstance(collected.get("unmeasured"), list) else []
    result["unmeasured"] = unmeasured
    result["bench"] = collected.get("bench")
    result["far_speed"] = collected.get("far_end")
    result["measured_tasks"] = collected.get("measured_tasks")
    empties = [
        {
            "stage": stage.get("id"),
            "label": stage.get("label"),
            "evidence": stage.get("empty_patch"),
        }
        for stage in stages
        if isinstance(stage, dict) and stage.get("outcome") == "empty_patch"
    ]
    result["empty_patches"] = empties
    by_phase = {}
    for item in unmeasured:
        if isinstance(item, dict) and item.get("phase"):
            by_phase[item["phase"]] = item
    annotated = {"counted-stages-pass"} if floor_stopped else set()
    for check in checks:
        if check.get("result") != "unknown" or check.get("name") in annotated:
            continue
        why = by_phase.get(_CHECK_PHASE.get(check.get("name") or ""))
        if not isinstance(why, dict) or not why.get("reason"):
            continue
        check["reason"] = (
            f"{why.get('reason')} (command {why.get('command')}, "
            f"exit {why.get('rc')}, log {why.get('log')})"
        )
        annotated.add(check.get("name"))
    _note_skipped(job, result, checks, by_phase, annotated, abort_reason)
    if result.get("instrument") in (None, "unknown") and not _suite_ran(suite):
        planned = _recorded_instrument(plan.get("instrument"))
        if planned:
            result["planned_instrument"] = planned
    _write_private(os.path.join(job, "result.json"), json.dumps(result, indent=2) + "\n")
    _write_private(os.path.join(job, "report.md"), render_report(job, result, floor_stop=floor_stopped))
    return result


def _timeout_seconds(stages) -> int | str:
    """The longest counted stage wall, when the suite recorded one. Else unknown."""
    walls = []
    for stage in stages:
        if not isinstance(stage, dict):
            continue
        wall = stage.get("wall_s")
        if stage.get("counts_toward_pass", True) is False:
            continue
        if isinstance(wall, bool) or not isinstance(wall, int) or wall < 1:
            continue
        walls.append(wall)
    if not walls:
        return "unknown"
    return max(walls)


def _stat_unknown(value) -> bool:
    return value in (None, "unknown")


def _fill_stat(stats: dict, key: str, value) -> None:
    """A supplied statistics dict wins. A real measurement fills only an unknown."""
    if not _stat_unknown(stats.get(key)) or _stat_unknown(value):
        return
    stats[key] = value


def _statistics_from(collected, plan, dotted, useful) -> dict:
    """One entry per required field. Unknown stays unknown, never zero."""
    stats = {row["field"]: "unknown" for row in REQUIRED_STATISTICS}
    given = collected.get("statistics")
    if isinstance(given, dict):
        stats.update(given)
    if useful is not None:
        stats["useful_ctx"] = useful
    stats["useful_ctx_rule"] = profiling_contract.RULE_NAME
    if plan.get("absorb_max_s") is not None:
        stats["absorb_max_s"] = plan["absorb_max_s"]
    if collected.get("profiling_ok") is True:
        _fill_stat(stats, "profiling", "recorded")
    vram = collected.get("vram_after_load")
    if isinstance(vram, (int, float)) and not isinstance(vram, bool) and vram > 0:
        _fill_stat(stats, "vram_gib_after_load", vram)
    ram = collected.get("ram_gb_extra")
    if isinstance(ram, (int, float)) and not isinstance(ram, bool) and ram >= 0:
        _fill_stat(stats, "ram_gb_extra", ram)
    engine = plan.get("engine")
    if engine and engine != "strata":
        extra = " ".join(plan.get("extra") or [])
        flash = "off" if re.search(r"(?:^|\s)-fa\s+off(?:\s|$)", extra) else "on"
        _fill_stat(stats, "flash_attention", flash)
    profile = collected.get("profile_speed") if isinstance(collected.get("profile_speed"), dict) else {}
    have_rate = False
    for side in ("decode_tps", "prefill_tps"):
        cells = profile.get(side)
        if isinstance(cells, dict) and any(_number(value) is not None for value in cells.values()):
            have_rate = True
    if have_rate:
        _fill_stat(stats, "speed.decode_tps / speed.prefill_tps", "recorded")
    if isinstance(collected.get("bench"), dict):
        _fill_stat(stats, "speed.bench", "recorded")
    far = collected.get("far_end")
    if isinstance(far, dict) and _number(far.get("ttft_s")) is not None:
        _fill_stat(stats, "speed.far_end", "recorded")
    delivered = collected.get("delivered")
    if isinstance(delivered, dict) and _number(delivered.get("prefill_tps")) and _number(delivered.get("decode_tps")):
        _fill_stat(stats, "speed.delivered", "recorded")
    suite = collected.get("suite") if isinstance(collected.get("suite"), dict) else {}
    exported_suite = _export_suite({"suite": suite})
    if exported_suite is not None:
        _fill_stat(stats, "suite", "recorded")
        _fill_stat(stats, "fit.code", "recorded")
    requests = collected.get("requests") if isinstance(collected.get("requests"), dict) else {}
    if isinstance(requests.get("max_prompt_tokens"), int):
        _fill_stat(stats, "requests", "recorded")
    if isinstance(collected.get("measured_tasks"), dict) and collected.get("measured_tasks"):
        _fill_stat(stats, "measured_tasks", "recorded")
    absorb = collected.get("absorb")
    if isinstance(absorb, dict) and (absorb.get("8k") is not None or absorb.get("far_end") is not None):
        _fill_stat(stats, "speed.absorb_s", "recorded")
    claim = _row_instrument({"suite": suite})
    _fill_stat(stats, "instrument", _run_instrument(plan, suite))
    if claim:
        _fill_stat(stats, "evidence", "recorded")
    return stats


def _report_floor_stop(job: str, result: dict) -> bool:
    """True when the job or a stage stopped because host RAM crossed the floor."""
    if any(
        isinstance(item, dict) and item.get("reason") == "strata floor stop"
        for item in result.get("checks") or []
    ):
        return True
    suite = result.get("suite") if isinstance(result.get("suite"), dict) else {}
    if any(
        isinstance(stage, dict) and stage.get("outcome") == "strata_floor_stop"
        for stage in suite.get("stages") or []
    ):
        return True
    return _read_status(os.path.join(job, "status.json")).get("reason") == "strata_floor_stop"


def render_report(job: str, result: dict, floor_stop: bool = False) -> str:
    """The same facts as result.json, each rate or memory figure naming its depth."""
    lines = []
    if floor_stop or _report_floor_stop(job, result):
        lines.append("STRATA_FLOOR_STOP")
    if result.get("fit_result"):
        lines.append("FIT RESULT. This is a fit measurement, never a quality pass.")
        lines.append("")
    lines.append(f"verdict: {result.get('verdict') or VERDICT}")
    lines.append(
        f"engine {result.get('engine')} model {result.get('model')} "
        f"at {result.get('ctx')} served tokens"
    )
    lines.append(_instrument_report_line(result))
    suite_note = result.get("suite") if isinstance(result.get("suite"), dict) else {}
    reason = suite_note.get("unmerged")
    if isinstance(reason, str) and reason.strip():
        lines.append(f"unmerged: {reason}")
        kept = suite_note.get("kept_attempts")
        if isinstance(kept, list):
            for index, attempt in enumerate(kept, start=1):
                if not isinstance(attempt, dict):
                    continue
                name = _recorded_instrument(attempt.get("instrument")) or "not recorded"
                ids = [
                    stage.get("id")
                    for stage in attempt.get("stages") or []
                    if isinstance(stage, dict) and stage.get("id")
                ]
                joined = ", ".join(str(item) for item in ids) if ids else "none"
                lines.append(f"kept attempt {index}: instrument {name}; stages {joined}")
    window = result.get("window") or {}
    lines.append(
        f"usable window {window.get('usable')} tokens at served ctx {window.get('served_ctx')} "
        f"(output limit {window.get('output_limit')} tokens)"
    )
    lines.append(f"useful_ctx: {result.get('useful_ctx')} at served ctx {result.get('ctx')} ({result.get('useful_ctx_rule')})")
    for row in result.get("speed") or []:
        for key in ("engine_prefill", "engine_decode", "client_prefill", "client_decode"):
            fig = row.get(key) or {}
            value = fig.get("value")
            depth = fig.get("depth_tokens")
            if value == "unknown" or value is None:
                lines.append(f"{key}: unknown at {depth} tokens ({fig.get('reason', 'not measured')})")
            else:
                lines.append(f"{key}: {value} {fig.get('unit', 'tok/s')} at {depth} tokens")
    for label in ("vram_after_load", "vram_peak", "vram_cap", "load_time_s"):
        fig = result.get(label) or {}
        value = fig.get("value")
        depth = fig.get("depth_tokens")
        if value == "unknown" or value is None:
            lines.append(f"{label}: unknown at {depth} tokens ({fig.get('reason', 'not measured')})")
        else:
            lines.append(f"{label}: {value} {fig.get('unit', '')} at {depth} tokens".replace("  ", " "))
    for key in NULL_DOTTED:
        value = result.get(key)
        lines.append(f"{key}: {value if value is not None else 'null'} at served ctx {result.get('ctx')}")
    lines.append("checks:")
    for item in result.get("checks") or []:
        reason = f" ({item['reason']})" if item.get("reason") else ""
        lines.append(f"- {item['name']}: {item['result']}{reason}")
    if _number(result.get("ram_gb_extra")) is None:
        lines.append(
            f"ram_gb_extra: unknown at served ctx {result.get('ctx')} "
            "(not measured: no host buffer figure in the engine's evidence)"
        )
    missing = result.get("missing_statistics") or []
    if missing:
        lines.append("missing statistics: " + ", ".join(missing))
    job_id = os.path.basename(job.rstrip("/"))
    plan_card = None
    plan_mode = None
    plan_path = os.path.join(job, "plan.json")
    if os.path.isfile(plan_path) and not os.path.islink(plan_path):
        try:
            fields = _load_json(plan_path).get("row_fields") or {}
            plan_card = fields.get("card")
            plan_mode = fields.get("mode")
        except QualifyError:
            plan_card = None
            plan_mode = None
    card = plan_card or os.environ.get("A770B_CARD") or "<card>"
    mode = plan_mode or os.environ.get("A770B_CARD_MODE") or "inference"
    empties = result.get("empty_patches") or []
    if empties:
        lines.append("empty patch (the model ran and changed nothing):")
        for item in empties:
            lines.append(f"- {item.get('stage')}: {item.get('evidence')}")
    unmeasured = result.get("unmeasured") or []
    if unmeasured:
        lines.append("unmeasured:")
        for item in unmeasured:
            if isinstance(item, dict):
                lines.append(
                    f"- {item.get('phase')}: {item.get('reason')} "
                    f"(exit {item.get('rc')}, log {item.get('log')})"
                )
    lines.append("")
    lines.append(f"Export with: local-build.sh qualify export {job_id}")
    lines.append(f"Registry file for a later merge: config/registry/{card}.{mode}.json")
    lines.append("Merging is a deliberate act. This runner does not add the profile.")
    lines.append("")
    return "\n".join(lines)


# Human fields the checker may see filled. The written row keeps __TODO__.
# Runner measurements are not in this map. allow_incomplete is the only
# path that may fill a missing runner field, and only on the check copy.
_HUMAN_FILL = {
    "task": "code-edit",
    "capability": {"published": 1},
    "source": "model card",
    "family": "family",
    "architecture": "arch",
    "quant": "Q4_K_M",
    "category": "dense",
    "weight_class": "9b",
    "params_b": {"total": 1, "active": 1},
    "capability_source": "model card",
    "sampling": {"temperature": 0.6, "source": "model card"},
    "measured_on": "operator card and build at 8192 tokens",
    "use_for": "to be written by hand",
    "task_t1": "not measured",
    "timeout_s": 60,
    "fit": {"code": "not measured", "think": "not measured", "write": "not measured"},
}
_RUNNER_FILL = {
    "ctx": 8192,
    "useful_ctx": 8192,
    "vram_gib_after_load": 1.0,
    "ram_gb_extra": 0.0,
    "kv": "q8_0",
    "flash_attention": "on",
    "reasoning": "off",
    "extra": "",
    "card": "a770",
    "backend": "vulkan",
    "mode": "inference",
    "depth_probe_100k": "not measured",
}


def _needs_fill(current) -> bool:
    if current is None:
        return True
    if isinstance(current, str) and "__TODO__" in current:
        return True
    return False


def _sentinel_row(
    row: dict,
    allow_incomplete: bool = False,
    *,
    fill_quant: bool = True,
    fill_kv: bool = True,
    fill_parsers: bool = False,
) -> dict:
    """A check copy. Human TODO fields are filled. Runner fields stay unless incomplete."""
    check = json.loads(json.dumps(row))
    import profiles

    required = profiles.PROFILE_KEYS - profiles.OPTIONAL_KEYS
    if check.get("engine") == "strata":
        required = set(required) - {"flash_attention"}
    if profiles.may_omit_ram_gb_extra(check.get("engine"), check.get("backend")):
        required = set(required) - {"ram_gb_extra"}
    for key, value in _HUMAN_FILL.items():
        if key == "quant" and not fill_quant:
            continue
        if key not in check and key not in required:
            continue
        if key not in check or _needs_fill(check.get(key)):
            check[key] = value
    if allow_incomplete:
        for key, value in _RUNNER_FILL.items():
            if key == "kv" and not fill_kv:
                continue
            if key not in check and key not in required:
                continue
            if key not in check or check.get(key) is None or _needs_fill(check.get(key)):
                check[key] = value
        if fill_parsers and check.get("backend") == "sglang":
            for p_key in ("tool_parser", "reasoning_parser"):
                if p_key not in check or _needs_fill(check.get(p_key)):
                    check[p_key] = "placeholder"
    if not isinstance(check.get("capability"), dict) and (
        "capability" not in check or _needs_fill(check.get("capability")) or allow_incomplete
    ):
        if "capability" in required or "capability" in check:
            check["capability"] = {"published": 1}
    speed = check.get("speed")
    if not isinstance(speed, dict):
        check["speed"] = {
            "decode_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
            "prefill_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
        }
    else:
        for key in ("bench", "far_end", "absorb_s", "delivered"):
            if speed.get(key) is None:
                speed.pop(key, None)
        speed.pop("decode_tps / speed.prefill_tps", None)
    for key in ("suite", "requests", "measured_tasks", "fit"):
        if check.get(key) is None:
            check.pop(key, None)
    return check


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _registry_stage(stage: dict) -> dict | None:
    working = stage.get("working")
    wall = stage.get("wall_s")
    name = stage.get("id")
    if not isinstance(working, bool) or not isinstance(name, str) or not name:
        return None
    if isinstance(wall, bool) or not isinstance(wall, (int, float)):
        return None
    axes = stage.get("axes")
    if not isinstance(axes, list) or not all(isinstance(item, str) for item in axes):
        axes = []
    lines = stage.get("lines")
    budget = stage.get("budget_lines")
    conformance = stage.get("conformance")
    if not isinstance(conformance, bool):
        cexit = stage.get("conformance_exit")
        if isinstance(cexit, int) and not isinstance(cexit, bool):
            conformance = cexit == 0
        else:
            conformance = None
    return {
        "id": name,
        "working": working,
        "conformance": conformance,
        "lines": lines if isinstance(lines, int) and not isinstance(lines, bool) else None,
        "budget_lines": budget if isinstance(budget, int) and not isinstance(budget, bool) else None,
        "maintainable": stage.get("maintainable") if stage.get("maintainable") in (0, 3, 5) else None,
        "usable": stage.get("usable") if stage.get("usable") in (0, 3, 5) else None,
        "wall_s": wall,
        "axes": axes,
        "counts_toward_pass": stage.get("counts_toward_pass") is not False,
    }


def _export_suite(result: dict) -> dict | None:
    suite = result.get("suite") if isinstance(result.get("suite"), dict) else {}
    stages = [stage for stage in suite.get("stages") or [] if isinstance(stage, dict)]
    if not stages:
        return None
    import suite_report

    totals = suite_report.totals({"stages": stages}, "qualification")
    runs = totals.get("runs")
    briefs = totals.get("briefs")
    if not isinstance(runs, int) or isinstance(runs, bool) or runs < 1:
        return None
    if not isinstance(briefs, int) or isinstance(briefs, bool) or briefs < 1:
        return None
    body = {
        "briefs": briefs,
        "runs": runs,
        "passed": totals.get("passed") if isinstance(totals.get("passed"), int) else 0,
        "source": "qualification",
    }
    if isinstance(totals.get("timeouts"), int) and not isinstance(totals.get("timeouts"), bool):
        body["timeouts"] = totals["timeouts"]
    if isinstance(totals.get("mean_wall_s"), (int, float)) and not isinstance(totals.get("mean_wall_s"), bool):
        body["mean_wall_s"] = totals["mean_wall_s"]
    recorded = _recorded_instrument(suite.get("instrument"))
    if recorded:
        body["instrument"] = recorded
    copied = [item for item in (_registry_stage(stage) for stage in stages) if item]
    if copied:
        body["stages"] = copied
    return body


def _row_instrument(result: dict) -> str | None:
    """The instrument a written row may name.

    Set only when the exported suite carries that instrument. An unmerged suite,
    a suite that recorded none, and the plan's version are not a claim.
    """
    suite = result.get("suite") if isinstance(result.get("suite"), dict) else {}
    if isinstance(suite.get("unmerged"), str) and suite["unmerged"].strip():
        return None
    exported = _export_suite(result)
    if not isinstance(exported, dict):
        return None
    return _recorded_instrument(exported.get("instrument"))


def _instrument_report_line(result: dict) -> str:
    """Recorded version, or the plan's version labelled as planned when no suite ran."""
    recorded = _recorded_instrument(result.get("instrument"))
    if recorded:
        return f"instrument: {recorded}"
    suite = result.get("suite") if isinstance(result.get("suite"), dict) else {}
    if isinstance(suite.get("unmerged"), str) and suite["unmerged"].strip():
        return "instrument: not recorded"
    planned = _recorded_instrument(result.get("planned_instrument"))
    if planned:
        return f"instrument: {planned} (planned; the suite did not run)"
    return "instrument: not recorded"


def _export_tasks(result: dict, plan: dict) -> dict | None:
    suite = result.get("suite") if isinstance(result.get("suite"), dict) else {}
    thinking = "on" if plan.get("reasoning") == "on" else "off"
    tasks = {}
    for stage in suite.get("stages") or []:
        if not isinstance(stage, dict) or stage.get("counts_toward_pass", True) is False:
            continue
        if stage.get("working") not in (True, False):
            continue
        wall = stage.get("wall_s")
        name = stage.get("id")
        if not isinstance(name, str) or not name:
            continue
        if isinstance(wall, bool) or not isinstance(wall, int) or wall < 1:
            continue
        tokens = stage.get("prompt_tokens")
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 1:
            tokens = None
        tasks[name] = {
            "quality": "pass" if stage.get("working") is True else "fail",
            "wall_s": wall,
            "context_tokens": tokens,
            "thinking": thinking,
        }
    return tasks or None


# The llama-benchy options that describe a measurement: the value each accepts, and
# whether it takes several. None means a switch. An exported row is published, so
# anything not named here (paths, URL, key words, result file) stays in the job.
_BENCH_COUNT = r"[0-9]+"
_BENCH_OPTIONS = {
    "--pp": (_BENCH_COUNT, True),
    "--tg": (_BENCH_COUNT, True),
    "--depth": (_BENCH_COUNT, True),
    "--runs": (_BENCH_COUNT, False),
    "--concurrency": (_BENCH_COUNT, True),
    "--no-cache": None,
    "--skip-coherence": None,
    "--latency-mode": (r"[a-z_]+", False),
    "--extra-body": (r"[a-z_]+=(?:true|false|null|[0-9]+(?:\.[0-9]+)?)", True),
}


def _public_bench_flags(flags) -> str:
    """The measurement options of a benchmark command line, or "default" if none."""
    if not isinstance(flags, str):
        return "default"
    try:
        words = shlex.split(flags)
    except ValueError:
        words = flags.split()
    kept = []
    index = 0
    while index < len(words):
        name = words[index]
        index += 1
        if name not in _BENCH_OPTIONS:
            continue
        if _BENCH_OPTIONS[name] is None:
            kept.append(name)
            continue
        pattern, several = _BENCH_OPTIONS[name]
        values = []
        while index < len(words) and (several or not values) and re.fullmatch(pattern, words[index]):
            values.append(words[index])
            index += 1
        if values:
            kept += [name, *values]
    return " ".join(kept) or "default"


def _load_engine_evidence(job: str) -> dict | None:
    """Load job/evidence/engine-evidence.json if it is a regular JSON object."""
    path = os.path.join(job, "evidence", "engine-evidence.json")
    if not os.path.isfile(path) or os.path.islink(path):
        return None
    try:
        return _load_json(path)
    except (QualifyError, OSError, ValueError):
        return None


def _norm_build(text: str) -> str:
    """Collapse internal whitespace and strip a leading b/B only before digits."""
    return re.sub(r"^[bB](?=\d)", "", re.sub(r"\s+", " ", text.strip()))


def _evidence_matches_engine(ev: dict, engine_tested: dict) -> bool:
    """True when engine-evidence.json confirms engine_tested build and optional commit."""
    if not isinstance(ev, dict) or not isinstance(engine_tested, dict):
        return False
    expected_build = engine_tested.get("build")
    if not isinstance(expected_build, str):
        return False
    expected = expected_build.strip()
    if not expected:
        return False

    observed = ev.get("build")
    obs = observed.strip() if isinstance(observed, str) else ""
    if not obs and ev.get("engine") == "strata" and isinstance(ev.get("source_commit"), str):
        pins_lower = {k.lower(): v for k, v in AUDITED_PINS.items()}
        obs = pins_lower.get(ev["source_commit"].strip().lower(), "")
    m_obs = re.match(r"^[bB]?(\d+)(?:\s*\(([0-9a-fA-F]+)\))?$", obs) if obs else None

    version = ev.get("version")
    build_matched = False
    if isinstance(version, str) and version.strip() == expected:
        build_matched = True
    elif obs:
        if obs == expected or _norm_build(obs) == _norm_build(expected):
            build_matched = True
        else:
            m_exp = re.fullmatch(r"[bB]?(\d+)", expected)
            if m_exp and m_obs and m_exp.group(1) == m_obs.group(1):
                build_matched = True

    if not build_matched:
        return False

    expected_commit = engine_tested.get("commit")
    if isinstance(expected_commit, str) and expected_commit.strip():
        exp_hex = expected_commit.strip().lower()
        obs_commits = []
        if m_obs and m_obs.group(2):
            obs_commits.append(m_obs.group(2).lower())
        for commit_key in ("commit", "source_commit"):
            ev_commit = ev.get(commit_key)
            if isinstance(ev_commit, str) and ev_commit.strip():
                obs_commits.append(ev_commit.strip().lower())
        if ev.get("engine") == "strata" and not obs_commits:
            return False
        for obs_hex in obs_commits:
            if not (obs_hex.startswith(exp_hex) or exp_hex.startswith(obs_hex)):
                return False

    return True


def _evidence_matches_artifact(ev: dict, artifact: dict) -> bool:
    """True when engine-evidence.json weight_hashes confirms every file in artifact.files."""
    if not isinstance(ev, dict) or not isinstance(artifact, dict):
        return False
    weight_hashes = ev.get("weight_hashes")
    if not isinstance(weight_hashes, list) or not weight_hashes:
        return False
    files = artifact.get("files")
    if not isinstance(files, list) or not files:
        return False
    observed_entries: list[tuple[set[str], int, str]] = []
    for entry in weight_hashes:
        if not isinstance(entry, dict):
            continue
        wh_path = entry.get("path")
        wh_bytes = entry.get("bytes")
        wh_sha = entry.get("sha256")
        if (
            isinstance(wh_path, str)
            and wh_path
            and isinstance(wh_bytes, int)
            and not isinstance(wh_bytes, bool)
            and isinstance(wh_sha, str)
            and wh_sha
        ):
            observed_entries.append(({wh_path, os.path.basename(wh_path)}, wh_bytes, wh_sha))
    if not observed_entries:
        return False
    for f in files:
        if not isinstance(f, dict):
            return False
        f_path = f.get("path")
        f_local = f.get("local_path")
        f_bytes = f.get("bytes")
        f_sha = f.get("sha256")
        if (
            not isinstance(f_path, str)
            or not f_path
            or not isinstance(f_bytes, int)
            or isinstance(f_bytes, bool)
            or not isinstance(f_sha, str)
            or not f_sha
        ):
            return False
        names = {f_path, os.path.basename(f_path)}
        if isinstance(f_local, str) and f_local:
            names.add(f_local)
            names.add(os.path.basename(f_local))
        if not any(
            obs_bytes == f_bytes and obs_sha == f_sha and bool(names & obs_names)
            for obs_names, obs_bytes, obs_sha in observed_entries
        ):
            return False
    return True


def _norm_image_options(obj: object) -> dict | None:
    """Return canonical {'env': ..., 'unset': ...} dict or None if malformed."""
    if not isinstance(obj, dict):
        return None
    if set(obj) - {"env", "unset"}:
        return None
    out: dict = {}
    env = obj.get("env")
    if env is not None:
        if not isinstance(env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in env.items()
        ):
            return None
        if env:
            out["env"] = dict(sorted(env.items()))
    unset = obj.get("unset")
    if unset is not None:
        if not isinstance(unset, list) or not all(isinstance(k, str) for k in unset):
            return None
        if unset:
            out["unset"] = sorted(set(unset))
    return out


def _evidence_matches_image_options(ev: dict, expected: dict) -> bool:
    """True when serve evidence confirms applied image_options match expected."""
    exp_norm = _norm_image_options(expected)
    obs_norm = _norm_image_options(ev.get("image_options"))
    if not exp_norm or not obs_norm:
        return False
    return obs_norm == exp_norm


def _copy_confirmed_engine_tested(
    row: dict,
    candidate: dict,
    engine_evidence: dict | None,
    warnings: list[str] | None,
    todo_fields: list[str] | None,
    *,
    warn: bool = True,
) -> bool:
    """Copy engine_tested when serve evidence confirms it, and warn the same way when it does not."""
    expected_build = candidate.get("build")
    expected_commit = candidate.get("commit")
    if engine_evidence is not None and _evidence_matches_engine(engine_evidence, candidate):
        # base_digest is carried over unconfirmed against image_id because base_digest is the base manifest digest while image_id is the local container image id.
        row["engine_tested"] = candidate
        return True
    if not warn:
        return False
    if todo_fields is not None and "engine_tested" not in todo_fields:
        todo_fields.append("engine_tested")
    if warnings is None:
        return False
    if expected_build and isinstance(expected_commit, str) and expected_commit.strip():
        warnings.append(
            f"engine_tested omitted: serve evidence did not confirm build {expected_build!r} commit {expected_commit!r}"
        )
    elif expected_build:
        warnings.append(f"engine_tested omitted: serve evidence did not confirm build {expected_build!r}")
    else:
        warnings.append("engine_tested omitted: serve evidence did not confirm build")
    return False


def _copy_confirmed_artifact(
    row: dict,
    candidate: dict,
    engine_evidence: dict | None,
    warnings: list[str] | None,
    *,
    warn: bool = True,
) -> bool:
    """Copy artifact when weight hashes confirm it, and warn the same way when they do not."""
    if engine_evidence is not None and _evidence_matches_artifact(engine_evidence, candidate):
        row["artifact"] = candidate
        return True
    if warn and warnings is not None:
        # Omitted optional artifact is reported in todo["warnings"] rather than todo["fields"] because it has no stand-in value.
        warnings.append("artifact omitted: weight_hashes missing or mismatched")
    return False


def _copy_confirmed_image_options(
    row: dict,
    candidate: object,
    engine_evidence: dict | None,
    warnings: list[str] | None,
    *,
    warn: bool = True,
) -> bool:
    """Copy image_options when serve evidence confirms them, and warn the same way when it does not."""
    if (
        isinstance(candidate, dict)
        and isinstance(engine_evidence, dict)
        and _evidence_matches_image_options(engine_evidence, candidate)
    ):
        row["image_options"] = candidate
        return True
    if warn and warnings is not None:
        warnings.append("image_options omitted: serve evidence did not confirm image_options")
    return False


def _apply_confirmed(result_value, profile_value, offered, copy) -> None:
    """Copy a confirmed result, else a confirmed profile value, else warn once.

    An unconfirmed result-level field must not hide a confirmed profile-level one.
    """
    if offered(result_value) and copy(result_value, False):
        return
    if offered(profile_value) and copy(profile_value, False):
        return
    if offered(result_value):
        copy(result_value, True)
    elif offered(profile_value):
        copy(profile_value, True)


def _base_row(
    plan: dict,
    result: dict,
    engine_evidence: dict | None = None,
    warnings: list[str] | None = None,
    todo_fields: list[str] | None = None,
) -> dict:
    """Copy measured fields. A missing measurement is omitted, never a stand-in number."""
    ctx = int(plan["ctx"])
    rates = {"8k": None, "32k": None, "64k": None, "100k": None}
    fields = plan.get("row_fields") or {}
    artifact_name = (
        (result.get("artifact") if isinstance(result.get("artifact"), str) else None)
        or (plan.get("artifact") if isinstance(plan.get("artifact"), str) else None)
        or os.path.basename(str(plan.get("model") or ""))
    )
    engine = plan["engine"]
    extra = " ".join(plan.get("extra") or [])
    # llama.cpp's serve sends -ctk/-ctv q8_0 when the plan did not set KV. That is the
    # server input, not a copied measurement. Other engines omit an unknown cache type.
    kv = plan.get("kv")
    if not kv and engine == "llama.cpp":
        kv = "q8_0"
    flash = None
    if engine != "strata":
        flash = "off" if re.search(r"(?:^|\s)-fa\s+off(?:\s|$)", extra) else "on"
    useful = result.get("useful_ctx")
    if not isinstance(useful, int) or isinstance(useful, bool):
        useful = None
    vram = result.get("vram_after_load")
    vram_value = _number(vram.get("value")) if isinstance(vram, dict) else _number(vram)
    ram = _number(result.get("ram_gb_extra"))
    timeout = result.get("timeout_s")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1:
        timeout = "__TODO__ — longest observed stage wall"
    card = fields.get("card") or os.environ.get("A770B_CARD") or None
    suite = result.get("suite") if isinstance(result.get("suite"), dict) else {}
    instrument = _row_instrument(result)
    row = {
        "model": os.path.basename(str(artifact_name)),
        "ctx": ctx,
        "reasoning": plan.get("reasoning") or "off",
        "extra": extra,
        "useful_ctx_rule": profiling_contract.RULE_NAME,
        "speed": {"decode_tps": dict(rates), "prefill_tps": dict(rates)},
        "task": "__TODO__ — the task class this row wins",
        "measured_on": "__TODO__ — the card and build this was measured on",
        "use_for": "__TODO__ — write by hand from what this run showed",
        "capability": "__TODO__ — published evaluation, quoted verbatim",
        "source": "__TODO__",
        "family": "__TODO__",
        "architecture": "__TODO__",
        "quant": "__TODO__",
        "category": "__TODO__",
        "weight_class": "__TODO__",
        "capability_source": "__TODO__",
        "engine": engine,
    }
    if instrument:
        row["instrument"] = instrument
        row["evidence"] = instrument + " qualification result"
    if kv:
        row["kv"] = kv
    if plan.get("kv_v") and plan.get("kv_v") != kv:
        row["kv_v"] = plan["kv_v"]
    if flash is not None:
        row["flash_attention"] = flash
    row["timeout_s"] = timeout
    if useful is not None:
        row["useful_ctx"] = useful
    if vram_value is not None and vram_value > 0:
        row["vram_gib_after_load"] = vram_value
    if ram is not None and ram >= 0:
        row["ram_gb_extra"] = ram
    if card:
        row["card"] = card
    backend = _plan_backend(plan)
    if backend:
        row["backend"] = backend
    mode = fields.get("mode") or os.environ.get("A770B_CARD_MODE")
    if mode:
        row["mode"] = mode
    for key in ("quant", "tool_parser", "reasoning_parser", "vllm_image", "family"):
        if _is_filled_meta(fields.get(key)):
            row[key] = fields[key]
    for key in _META_COPY_KEYS:
        if key in fields and _is_filled_meta(fields.get(key)):
            row[key] = fields[key]
    def _offered_dict(value) -> bool:
        return isinstance(value, dict)

    _apply_confirmed(
        result.get("row_artifact"),
        fields.get("artifact"),
        _offered_dict,
        lambda candidate, do_warn: _copy_confirmed_artifact(
            row, candidate, engine_evidence, warnings, warn=do_warn
        ),
    )
    _apply_confirmed(
        result.get("engine_tested"),
        fields.get("engine_tested"),
        _offered_dict,
        lambda candidate, do_warn: _copy_confirmed_engine_tested(
            row, candidate, engine_evidence, warnings, todo_fields, warn=do_warn
        ),
    )
    _apply_confirmed(
        result.get("image_options") if isinstance(result.get("image_options"), dict) else None,
        fields.get("image_options"),
        lambda value: value is not None,
        lambda candidate, do_warn: _copy_confirmed_image_options(
            row, candidate, engine_evidence, warnings, warn=do_warn
        ),
    )
    profile_speed = result.get("profile_speed") if isinstance(result.get("profile_speed"), dict) else {}
    for side in ("decode_tps", "prefill_tps"):
        cells = profile_speed.get(side)
        if not isinstance(cells, dict):
            continue
        for label in rates:
            number = _number(cells.get(label))
            if number is not None:
                row["speed"][side][label] = number
    suite = result.get("suite") if isinstance(result.get("suite"), dict) else {}
    requests = suite.get("requests") if isinstance(suite.get("requests"), dict) else {}
    if requests:
        length = result.get("requests.length_stops")
        prefill = result.get("requests.prefill_tps")
        decode = result.get("requests.decode_tps")
        row["requests"] = {
            "max_prompt_tokens": requests.get("max_prompt_tokens") if isinstance(requests.get("max_prompt_tokens"), int) else None,
            "max_completion_tokens": requests.get("max_completion_tokens") if isinstance(requests.get("max_completion_tokens"), int) else None,
            "length_stops": length if isinstance(length, int) and not isinstance(length, bool) else None,
            "prefill_tps": prefill if _number(prefill) is not None else None,
            "decode_tps": decode if _number(decode) is not None else None,
            "source": requests.get("source") if isinstance(requests.get("source"), str) and "/" not in requests.get("source", "") else "suite",
        }
    delivered = result.get("speed.delivered")
    if isinstance(delivered, dict):
        row["speed"]["delivered"] = delivered
    elif delivered is None and requests:
        row["speed"]["delivered"] = None
    if isinstance(result.get("profiling"), dict):
        row["profiling"] = result["profiling"]
    far = plan.get("far_end")
    score = result.get("depth_score")
    if isinstance(far, int) and far >= 90000 and isinstance(score, int) and not isinstance(score, bool):
        word = "pass" if score >= 2 else "fail"
        row["depth_probe_100k"] = f"{word} ({score}/3)"
    else:
        row["depth_probe_100k"] = "not measured"
    bench = result.get("bench")
    if isinstance(bench, dict) and bench.get("tool") and isinstance(bench.get("at_depth"), dict) and bench.get("at_depth"):
        row["speed"]["bench"] = {
            "tool": bench.get("tool"),
            "prompt": bench.get("prompt"),
            "gen": bench.get("gen"),
            "flags": _public_bench_flags(bench.get("flags")),
            "at_depth": bench.get("at_depth"),
            "source": bench.get("source") if isinstance(bench.get("source"), str) else "bench",
        }
    far_speed = result.get("far_speed")
    if isinstance(far_speed, dict):
        tokens = far_speed.get("tokens")
        prefill = _number(far_speed.get("prefill_tps"))
        decode = _number(far_speed.get("decode_tps"))
        ttft = _number(far_speed.get("ttft_s"))
        if isinstance(tokens, int) and tokens > 0 and prefill and prefill > 0 and decode and decode > 0 and ttft and ttft > 0:
            row["speed"]["far_end"] = {
                "tokens": tokens,
                "prefill_tps": prefill,
                "decode_tps": decode,
                "ttft_s": ttft,
            }
    exported_suite = _export_suite(result)
    if isinstance(suite.get("unmerged"), str) and suite["unmerged"].strip():
        exported_suite = None
    if exported_suite:
        row["suite"] = exported_suite
        mean = exported_suite.get("mean_wall_s")
        code = f"SUITE-1: {exported_suite['passed']}/{exported_suite['runs']} stages passed"
        if mean is not None:
            code += f", mean wall {mean}s"
        code += " (this qualification)"
        row["fit"] = {"code": code}
    row_fit = fields.get("fit")
    if isinstance(row_fit, dict):
        for fit_key in ("think", "write"):
            if _is_filled_meta(row_fit.get(fit_key)):
                row.setdefault("fit", {})[fit_key] = row_fit[fit_key]
    tasks = _export_tasks(result, plan)
    if tasks:
        row["measured_tasks"] = tasks
    if plan.get("absorb_max_s") is not None:
        row["absorb_max_s"] = plan["absorb_max_s"]
    absorb = result.get("absorb")
    if isinstance(absorb, dict) and (absorb.get("8k") is not None or absorb.get("far_end") is not None):
        row["speed"]["absorb_s"] = {"8k": absorb.get("8k"), "far_end": absorb.get("far_end")}
    profiling_contract.null_unconfirmed_verbosity(row)
    return row


def _collision(errors: list[str]) -> bool:
    if not errors:
        return False
    for line in errors:
        if "duplicates" in line or "not a kit version of the same suite" in line:
            continue
        return False
    return True


def _install_scratch_cards(dest_dir: str) -> None:
    """Copy the shipped cards file, or the merged document when a local overlay is present.

    No overlay keeps the shipped bytes, so a host without one still checks today's file.
    A present overlay is validated by the card loader. A bad one stops the export.
    """
    dest = os.path.join(dest_dir, "cards.json")
    local = cards.local_cards_path()
    if not local.is_symlink() and not local.exists():
        shutil.copy(os.path.join(PROJECT, "config", "cards.json"), dest)
        return
    try:
        document = cards.merged_document(PROJECT)
    except cards.CardsError as exc:
        raise QualifyError(str(exc), 4) from exc
    _write_private(dest, json.dumps(document, indent=2) + "\n")


def _q4s_page_cache_gib(engine_evidence: dict | None) -> float | None:
    """Extract Q4S OS page-cache GiB from Strata engine evidence when recorded."""
    if not isinstance(engine_evidence, dict):
        return None
    observed = engine_evidence.get("observed_pinned_host_memory")
    if not isinstance(observed, dict):
        return None
    direct = observed.get("q4s_page_cache")
    if isinstance(direct, dict):
        value = _number(direct.get("value_bytes"))
        if value is not None and value >= 0:
            return value / float(1024 ** 3)
    elif _number(direct) is not None and float(direct) >= 0:
        return float(direct) / float(1024 ** 3)
    others = observed.get("other_pinned_lines")
    if not isinstance(others, list):
        return None
    total = 0.0
    found = False
    for entry in others:
        if not isinstance(entry, dict) or entry.get("kind") != "q4s_page_cache":
            continue
        value = _number(entry.get("value_bytes"))
        if value is not None and value >= 0:
            total += value
            found = True
    return total / float(1024 ** 3) if found else None


def _render_todo_md(
    plan: dict,
    result: dict,
    row: dict,
    todo: dict,
    engine_evidence: dict | None,
) -> str:
    """Render the concise post-qualification operator checklist markdown."""
    model = row.get("model") or plan.get("artifact") or plan.get("model") or "model"
    verdict = result.get("verdict") or "unknown"
    suite = row.get("suite") if isinstance(row.get("suite"), dict) else None
    if suite and suite.get("passed") is not None and suite.get("runs") is not None:
        suite_text = f"{suite['passed']}/{suite['runs']} passed"
    else:
        suite_text = "not recorded"
    vram_after = row.get("vram_gib_after_load")
    vram_cap_raw = result.get("vram_cap")
    vram_cap = _number(vram_cap_raw.get("value")) if isinstance(vram_cap_raw, dict) else _number(vram_cap_raw)
    if vram_after is not None and vram_cap is not None:
        vram_text = f"{float(vram_after):.2f} / {float(vram_cap):.2f} GiB"
    elif vram_after is not None:
        vram_text = f"{float(vram_after):.2f} GiB"
    else:
        vram_text = "unknown"

    ram_extra = row.get("ram_gb_extra")
    if ram_extra is None:
        ram_extra = _number(result.get("ram_gb_extra"))
    ram_text = f"{float(ram_extra):.2f} GiB pinned host buffers" if ram_extra is not None else "unknown"
    page_cache_gib = _q4s_page_cache_gib(engine_evidence)
    if page_cache_gib is not None:
        ram_text += (
            f"; Q4S OS page cache: {page_cache_gib:.2f} GiB "
            "(note: 0.0 GiB pinned does NOT mean 0 GiB host RAM on Q4S packs)"
        )

    lines = [
        f"# Post-qualification checklist — {model}",
        "",
        f"- **Verdict:** {verdict}",
        f"- **Suite:** {suite_text}",
        f"- **VRAM after load:** {vram_text}",
        f"- **Host memory:** {ram_text}",
        "",
        "## Remaining `__TODO__` fields",
        "",
    ]
    fields = todo.get("fields") or []
    if fields:
        for field in fields:
            lines.append(f"- `{field}`")
    else:
        lines.append("- None")

    warnings = todo.get("warnings") or []
    lines += ["", "## Warnings", ""]
    if warnings:
        for warning in warnings:
            lines.append(f"- {warning}")
    else:
        lines.append("- None")

    weight_name = os.path.basename(str(plan.get("artifact") or plan.get("model") or "<name>"))
    is_strata = plan.get("engine") == "strata" or weight_name.lower().endswith(".strata.json")
    profile_hint = "<profile>"
    if is_strata:
        stem = re.sub(r"\.strata\.json$", "", weight_name, flags=re.IGNORECASE)
        if stem.endswith("-prepared"):
            raw_dir_name = stem[:-len("-prepared")]
            prepared_dir_name = stem
        else:
            raw_dir_name = stem
            prepared_dir_name = f"{stem}-prepared"
        shelve_step = (
            f"After the cold store copy matches, run `local-build.sh swap out {raw_dir_name} --yes` and "
            f"`local-build.sh swap out {prepared_dir_name} --yes`. These are the default directory names for `{stem}`; "
            "check actual paths if a custom `--out-dir` or `--config-out` was used. "
            f"Regenerate `{weight_name}` with `local-build.sh strata-prep` rather than swapping it."
        )
        shelve_only_step = (
            f"After verifying the cold store copy matches, remove the local weight directories with "
            f"`local-build.sh swap out {raw_dir_name} --yes` and "
            f"`local-build.sh swap out {prepared_dir_name} --yes`. These are the default directory names for `{stem}`; "
            "check actual paths if a custom `--out-dir` or `--config-out` was used. "
            f"Regenerate `{weight_name}` with `local-build.sh strata-prep` rather than swapping it."
        )
    else:
        shelve_step = f"After the cold store copy matches, run `local-build.sh swap out {weight_name} --yes`."
        shelve_only_step = (
            "After verifying the cold store copy matches, remove the local candidate copy with "
            f"`local-build.sh swap out {weight_name} --yes`."
        )
    lines += [
        "",
        "## Disposition options",
        "",
        "### Option 1: Promote and serve",
        "",
        "1. Fill every `__TODO__` field above in the exported profile row.",
        "2. Add the row to `config/registry/<card>.<mode>.json` and run `python3 harness/profiles.py check`.",
        "3. Run your skill-sync script if using installed skill copies.",
        f"4. Serve with `local-build.sh serve {profile_hint}`.",
        "",
        "### Option 2: Promote and shelve weights",
        "",
        "1. Fill every `__TODO__` field above and add the row to `config/registry/<card>.<mode>.json`.",
        "2. Run `python3 harness/profiles.py check`, and run your skill-sync script if using installed skill copies.",
        f"3. {shelve_step}",
        "",
        "### Option 3: Shelve without promoting",
        "",
        "1. Keep this qualification report and exported row for future reference.",
        f"2. {shelve_only_step}",
        "",
    ]
    return "\n".join(lines)


def export_job(job: str, out: str | None, allow_incomplete: bool) -> tuple[str, str]:
    """Write the row and the todo file. The project registry is not touched."""
    plan = _load_json(os.path.join(job, "plan.json"))
    result_path = os.path.join(job, "result.json")
    if not os.path.isfile(result_path):
        raise QualifyError("no result.json", 4)
    result = _load_json(result_path)
    stats = result.get("statistics") if isinstance(result.get("statistics"), dict) else {}
    missing = [
        field
        for field in required_statistic_fields(plan.get("engine"), _plan_backend(plan))
        if field not in stats or stats.get(field) in (None, "unknown")
    ]
    if missing and not allow_incomplete:
        raise QualifyError("missing required statistic: " + ", ".join(missing), 4)
    if out is None:
        out = os.path.join(job, "profile-row.json")
    _refuse_out(out)
    engine_evidence = _load_engine_evidence(job)
    identity_warnings: list[str] = []
    identity_todo_fields: list[str] = []
    row = _base_row(
        plan,
        result,
        engine_evidence=engine_evidence,
        warnings=identity_warnings,
        todo_fields=identity_todo_fields,
    )
    if allow_incomplete:
        top_level = {
            "vram_gib_after_load": "vram_gib_after_load",
            "ram_gb_extra": "ram_gb_extra",
            "useful_ctx": "useful_ctx",
            "flash_attention": "flash_attention",
            "useful_ctx_rule": "useful_ctx_rule",
            "instrument": "instrument",
            "evidence": "evidence",
        }
        claim = _row_instrument(result)
        for field in missing:
            if field in ("instrument", "evidence") and not claim:
                continue
            if field in top_level:
                key = top_level[field]
                if key not in row:
                    row[key] = None
            elif field == "speed.decode_tps / speed.prefill_tps":
                speed = row.setdefault("speed", {})
                speed.setdefault("decode_tps", {"8k": None, "32k": None, "64k": None, "100k": None})
                speed.setdefault("prefill_tps", {"8k": None, "32k": None, "64k": None, "100k": None})
            elif field in row and not isinstance(row.get(field), dict):
                row[field] = None
    if plan.get("engine") == "strata":
        row.pop("flash_attention", None)
    names = []
    for key in LADDER_HUMAN_NAMES:
        if key == "fit.think":
            fit_obj = row.get("fit")
            if not isinstance(fit_obj, dict) or _needs_fill(fit_obj.get("think")):
                names.append(key)
        elif key not in row or _needs_fill(row.get(key)):
            names.append(key)
    if isinstance(row.get("timeout_s"), str):
        names.append("timeout_s")
    if not (plan.get("far_end", 0) >= 90000 and result.get("depth_score") not in (None, "unknown")):
        if "depth_probe_100k" not in names:
            names.append("depth_probe_100k")
    for field_name in identity_todo_fields:
        if field_name not in names:
            names.append(field_name)
    todo = {"fields": names}
    if allow_incomplete:
        if "kv" not in row or _needs_fill(row.get("kv")):
            if "kv" not in names:
                names.append("kv")
        if row.get("backend") == "sglang":
            for p_key in ("tool_parser", "reasoning_parser"):
                if p_key not in row or _needs_fill(row.get(p_key)):
                    if p_key not in names:
                        names.append(p_key)
        todo["allow_incomplete"] = True
        todo["missing_statistics"] = missing
    scratch = os.path.join(job, "scratch", "registry-root")
    if os.path.isdir(scratch):
        shutil.rmtree(scratch)
    os.makedirs(os.path.join(scratch, "config", "registry"), mode=0o700, exist_ok=True)
    _install_scratch_cards(os.path.join(scratch, "config"))
    card = row.get("card")
    mode = row.get("mode")
    if not card or not mode:
        raise QualifyError("export needs a card and a mode from the plan or the environment", 4)
    reg_name = f"{card}.{mode}.json"
    reg_path = os.path.join(scratch, "config", "registry", reg_name)
    existing = {"schema": 1, "card": card, "mode": mode, "profiles": {}}
    source = plan.get("profiles_file")
    if not source:
        source = os.path.join(PROJECT, "config", "registry", reg_name)
    if source and os.path.isfile(source) and not os.path.islink(source):
        try:
            loaded = _load_json(source)
            if loaded.get("card") == card and loaded.get("mode") == mode:
                existing = loaded
        except QualifyError:
            pass
    name_src = plan.get("artifact") or plan["model"]
    name = re.sub(r"[^a-z0-9]+", "-", os.path.basename(str(name_src)).lower()).strip("-")
    if not name or not name[0].isalpha():
        name = "qualify-row"
    name = name[:48]
    check_row = _sentinel_row(row, allow_incomplete, fill_parsers=allow_incomplete)
    if not _recorded_instrument(check_row.get("instrument")):
        # The written row has no measured instrument. The scratch check still
        # judges the other fields, so the copy carries a non-kit label that is
        # not written out and is not a qualification claim.
        check_row["instrument"] = "seat: not-recorded"
        check_row.pop("evidence", None)
    profiles = dict(existing.get("profiles") or {})
    profiles[name] = check_row
    document = {
        "schema": 1,
        "card": card,
        "mode": mode,
        "profiles": profiles,
    }
    _write_private(reg_path, json.dumps(document, indent=2) + "\n")
    warnings = list(identity_warnings)
    code, errors = _run_check(scratch)
    if code != 0 and _collision(errors):
        warnings.append("scratch copy collided with another instrument or identity; the new row was checked alone")
        document["profiles"] = {name: check_row}
        _write_private(reg_path, json.dumps(document, indent=2) + "\n")
        code, errors = _run_check(scratch)
    shutil.rmtree(scratch, ignore_errors=True)
    if code != 0:
        raise QualifyError("profiles check failed: " + " | ".join(errors), 4)
    if warnings:
        todo["warnings"] = warnings
    todo_path = out + ".todo.json"
    todo_md_path = out + ".todo.md"
    if os.path.islink(todo_path):
        raise QualifyError(f"refusing to write a symlink: {todo_path}")
    if os.path.islink(todo_md_path):
        raise QualifyError(f"refusing to write a symlink: {todo_md_path}")
    _write_private(out, json.dumps(row, indent=2) + "\n")
    _write_private(todo_path, json.dumps(todo, indent=2) + "\n")
    _write_private(todo_md_path, _render_todo_md(plan, result, row, todo, engine_evidence))
    return out, todo_path


def _refuse_out(out: str) -> None:
    if os.path.islink(out):
        raise QualifyError("--out is a symlink")
    parent = os.path.dirname(os.path.abspath(out)) or "."
    if os.path.islink(parent):
        raise QualifyError("--out parent is a symlink")
    real_parent = os.path.realpath(parent)
    project = os.path.realpath(PROJECT)
    registry = os.path.realpath(os.path.join(PROJECT, "config", "registry"))
    candidate = os.path.join(real_parent, os.path.basename(out))
    if candidate == project or candidate.startswith(project + os.sep):
        raise QualifyError("--out must be outside the project")
    if candidate == registry or candidate.startswith(registry + os.sep):
        raise QualifyError("--out must be outside the registry directory")


def _run_check(root: str) -> tuple[int, list[str]]:
    run = subprocess.run(
        [sys.executable, PROFILES_PY, "check", "--root", root],
        capture_output=True,
        text=True,
    )
    text = (run.stderr or "") + (run.stdout or "")
    errors = [line.strip() for line in text.splitlines() if line.strip()]
    return run.returncode, errors


def _load_patch(argv: list[str]) -> tuple[str, dict]:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--job", required=True)
    parser.add_argument("--trip-rule")
    args, rest = parser.parse_known_args(argv)
    raw = sys.stdin.read()
    if args.trip_rule:
        line = raw.strip()
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and "line" in parsed:
                line = str(parsed["line"])
        return args.job, {
            "trip": {"time": _now(), "rule": args.trip_rule, "line": line},
        }
    patch = json.loads(raw) if raw.strip() else {}
    if not isinstance(patch, dict):
        raise QualifyError("status patch must be a JSON object")
    return args.job, patch


_SECRET_NAME = re.compile(
    r"(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD|PASS|AUTH)(?:_|$)",
    re.IGNORECASE,
)


def iter_forward_env():
    """PATH, HOME, XDG_CONFIG_HOME, A770B_*, and allow-listed image-option env vars except non-file secrets."""
    chosen = []
    for name in os.environ:
        if (
            name not in ("PATH", "HOME", "XDG_CONFIG_HOME")
            and name not in IMAGE_OPTION_ENV_ALLOWLIST
            and not name.startswith("A770B_")
        ):
            continue
        if name.endswith("_FILE"):
            chosen.append(name)
            continue
        if _SECRET_NAME.search(name):
            continue
        chosen.append(name)
    for name in sorted(chosen):
        value = os.environ.get(name, "")
        if "\n" in value or "\0" in value:
            continue
        yield name, value


def pick_job(data_root: str) -> str:
    """The active job, or the latest one when none is running."""
    root = os.path.join(data_root, "qualify")
    if not os.path.isdir(root) or os.path.islink(root):
        raise QualifyError("no qualification job")
    names = []
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if JOB_ID_RE.match(name) and os.path.isdir(path) and not os.path.islink(path):
            names.append(name)
    if not names:
        raise QualifyError("no qualification job")
    names.sort()
    active = []
    for name in names:
        path = os.path.join(root, name)
        if _terminal(path):
            continue
        state = _read_status(os.path.join(path, "status.json")).get("state")
        if state in ("queued", "running"):
            active.append(name)
    return active[-1] if active else names[-1]


def _evidence(job: str, name: str) -> dict:
    if "/" in name or name.startswith("."):
        raise QualifyError("bad evidence name")
    path = os.path.join(job, "evidence", name)
    if not os.path.isfile(path) or os.path.islink(path):
        return {}
    try:
        data = _load_json(path)
    except QualifyError:
        return {}
    return data if isinstance(data, dict) else {}


def write_note(job: str, name: str, body: dict) -> None:
    """Write one evidence JSON file. A symlink is refused."""
    if not name.endswith(".json") or "/" in name or name.startswith("."):
        raise QualifyError("bad evidence name")
    path = os.path.join(job, "evidence", name)
    _write_private(path, json.dumps(body, indent=2) + "\n")


def set_image(job: str, text: str) -> None:
    """Record a digest when the gate printed one, otherwise the gate's own word."""
    found = re.search(r"sha256:[0-9a-fA-F]+", text or "")
    value = found.group(0) if found else (text or "").strip().splitlines()[-1:] or ["unknown"]
    image = value if isinstance(value, str) else value[0]
    if not image:
        image = "unknown"
    path = os.path.join(job, "job.json")
    if os.path.islink(path):
        raise QualifyError("refusing a symlink job file")
    document = _load_json(path)
    document["image"] = image[:200]
    _write_private(path, json.dumps(document, indent=2) + "\n")


def _json_line(text: str) -> dict:
    for line in reversed((text or "").splitlines()):
        stripped = line.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return {}


_PHASE_KEYS = {
    "gate": ("digest", "image", "admitted"),
    "serve": ("load_ok", "cid", "vram_after_load", "vram_cap"),
    "speed": ("rows", "at_depth"),
    "window": ("resets", "ttft_8k"),
    "depth": ("passed", "score"),
    "suite": ("stages", "completed", "references"),
    "smoke": ("models", "tool", "completion"),
    "memory": ("peak", "samples"),
}


def _stub_body(phase: str, text: str) -> dict | None:
    body = _json_line(text)
    if not body:
        return None
    if body.get("why") or body.get("skipped"):
        return body
    keys = _PHASE_KEYS.get(phase)
    if keys is None:
        return body
    if any(key in body for key in keys):
        return body
    return None


def _allowed_evidence_file(job: str, raw: str | None) -> str | None:
    """A path from a log is readable only inside the job or the data directory."""
    if not raw or raw.startswith("-"):
        return None
    if os.path.islink(raw):
        return None
    if not os.path.isfile(raw):
        return None
    real = os.path.realpath(raw)
    roots = [os.path.realpath(job), os.path.realpath(os.path.join(job, "evidence"))]
    data = os.environ.get("A770B_DATA")
    if data:
        roots.append(os.path.realpath(data))
    for root in roots:
        if real == root or real.startswith(root + os.sep):
            return real
    return None


def _parse_window(job: str, text: str) -> dict:
    points = {}
    for match in re.finditer(
        r"^[ \t]*(\d+)\s+(\d+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+(?:([\d.]+)GiB|unavailable)\s+(-?\d+)\s*$",
        text or "",
        re.MULTILINE,
    ):
        target, toks, ttft, pp, tg, vmax, resets = match.groups()
        points[int(target)] = {
            "tokens": int(toks),
            "ttft_s": float(ttft),
            "prefill_tps": float(pp),
            "decode_tps": float(tg),
            "vram_max_gib": float(vmax) if vmax is not None else None,
            "resets": int(resets),
        }
    far = None
    plan_path = os.path.join(job, "plan.json")
    if os.path.isfile(plan_path) and not os.path.islink(plan_path):
        try:
            far = _load_json(plan_path).get("far_end")
        except QualifyError:
            far = None
    shallow = points.get(8000)
    far_point = points.get(far) if isinstance(far, int) else None
    resets = None
    if points:
        resets = max(point["resets"] for point in points.values())
    return {
        "resets": resets,
        "ttft_8k": shallow["ttft_s"] if shallow else None,
        "ttft_far": far_point["ttft_s"] if far_point else None,
        "points": {str(key): value for key, value in points.items()},
    }


def _parse_depth(text: str) -> dict:
    """The grading footer is the last line. Model text can quote an earlier one."""
    body: dict = {}
    found = re.findall(r"^depth probe at (\d+): ([0-3])/3$", text or "", re.MULTILINE)
    if found:
        tokens, score = found[-1]
        body["depth_tokens"] = int(tokens)
        body["score"] = int(score)
        body["passed"] = int(score) >= 2
        return body
    missing = re.findall(r"^depth probe at (\d+): not measured — (.+)$", text or "", re.MULTILINE)
    if missing:
        tokens, reason = missing[-1]
        body["depth_tokens"] = int(tokens)
        body["passed"] = None
        body["score"] = None
        body["unanswered"] = True
        body["not_measured"] = reason.strip()
    return body


def _mapped_speed_path(job: str, text: str) -> str | None:
    match = re.search(r"mapped →\s*(\S+)", text or "")
    if match:
        allowed = _allowed_evidence_file(job, match.group(1))
        if allowed:
            return allowed
    # bench_http.sh writes the mapped file, then exits 1 on a missing depth
    # before it echoes the path. The file is still the measurement.
    fallback = os.path.join(job, "evidence", "speed-bench.mapped.json")
    if os.path.isfile(fallback) and not os.path.islink(fallback):
        return os.path.realpath(fallback)
    return None


def _log_rates(text: str) -> tuple[dict[int, float], dict[int, float]]:
    """llama.cpp timing lines. Decode is keyed by the preceding prompt depth.

    The eval-time token count is n_gen, not the prompt. A prompt-eval count
    one off the requested depth (a BOS token) still names that depth.
    """
    import engine_record

    prefill: dict[int, float] = {}
    decode: dict[int, float] = {}
    pending = None
    for line in (text or "").splitlines():
        if line.startswith(("+", "-")):
            continue
        parsed = engine_record.parse_timing(line)
        if not parsed:
            continue
        tokens = int(parsed[1])
        rate = parsed[3]
        if "prompt eval time" in line:
            prefill[tokens] = rate
            pending = tokens
        elif "eval time" in line:
            decode[pending if pending is not None else tokens] = rate
            pending = None
    return prefill, decode


def _rate_at(table: dict, depth: int):
    for key in (depth, depth - 1, depth + 1):
        if key in table:
            return table[key]
    return None


def _metrics_rates(job: str, phase: str, engine: str) -> dict | None:
    before = os.path.join(job, "evidence", f"metrics-before-{phase}.prom")
    after = os.path.join(job, "evidence", f"metrics-after-{phase}.prom")
    if engine not in ("vllm", "llama.cpp"):
        return None
    if not os.path.isfile(before) or not os.path.isfile(after):
        return None
    if os.path.islink(before) or os.path.islink(after):
        return None
    import engine_evidence

    try:
        left = engine_evidence.parse_prometheus(open(before, encoding="utf-8", errors="replace").read())
        right = engine_evidence.parse_prometheus(open(after, encoding="utf-8", errors="replace").read())
        return engine_evidence.stage_counters(left, right, engine)
    except (OSError, ValueError):
        return None


def _parse_speed(job: str, text: str) -> dict:
    path = _mapped_speed_path(job, text)
    if path is None:
        return {}
    try:
        doc = _load_json(path)
    except QualifyError:
        return {}
    at_depth = doc.get("at_depth") if isinstance(doc.get("at_depth"), dict) else {}
    labels = {8192: "8k", 32768: "32k", 65536: "64k", 100000: "100k"}
    profile = {
        "decode_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
        "prefill_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
    }
    rows = []
    for key, cell in at_depth.items():
        if not isinstance(cell, dict):
            continue
        try:
            depth = int(key)
        except (TypeError, ValueError):
            continue
        prefill = _number(cell.get("pp"))
        decode = _number(cell.get("tg"))
        rows.append(
            {
                "depth_tokens": depth,
                "client_prefill": prefill,
                "client_decode": decode,
                "engine_prefill": None,
                "engine_decode": None,
                "engine_source": "unknown",
            }
        )
        label = labels.get(depth)
        if label:
            profile["prefill_tps"][label] = prefill
            profile["decode_tps"][label] = decode
    slice_path = os.path.join(job, "evidence", "engine-speed.log")
    if os.path.isfile(slice_path) and not os.path.islink(slice_path):
        try:
            prefill_by, decode_by = _log_rates(open(slice_path, encoding="utf-8", errors="replace").read())
        except OSError:
            prefill_by, decode_by = {}, {}
        for row in rows:
            depth = row["depth_tokens"]
            prefill = _rate_at(prefill_by, depth)
            decode = _rate_at(decode_by, depth)
            if prefill is not None or decode is not None:
                row["engine_prefill"] = prefill
                row["engine_decode"] = decode
                row["engine_source"] = "server log"
    plan_engine = ""
    plan_path = os.path.join(job, "plan.json")
    if os.path.isfile(plan_path) and not os.path.islink(plan_path):
        try:
            plan_engine = _load_json(plan_path).get("engine") or ""
        except QualifyError:
            plan_engine = ""
    metrics = _metrics_rates(job, "speed", plan_engine)
    if isinstance(metrics, dict) and len(rows) == 1 and rows[0]["engine_source"] == "unknown":
        prefill = _number(metrics.get("prefill_tps"))
        decode = _number(metrics.get("decode_tps"))
        if prefill is not None or decode is not None:
            rows[0]["engine_prefill"] = prefill
            rows[0]["engine_decode"] = decode
            rows[0]["engine_source"] = "/metrics"
    elif len(rows) != 1 and plan_engine in ("vllm", "llama.cpp"):
        for row in rows:
            if row["engine_source"] == "unknown":
                row["engine_reason"] = "one /metrics bracket covers more than one depth"
    for row in rows:
        if row["engine_source"] == "unknown" and not row.get("engine_reason"):
            row["engine_reason"] = "no per-depth rate source"
    body = {"rows": rows, "profile_speed": profile, "at_depth": at_depth}
    prompt = doc.get("prompt")
    gen = doc.get("gen")
    if (
        isinstance(doc.get("tool"), str)
        and doc.get("tool")
        and isinstance(prompt, int)
        and not isinstance(prompt, bool)
        and prompt > 0
        and isinstance(gen, int)
        and not isinstance(gen, bool)
        and gen > 0
        and at_depth
    ):
        body["bench"] = {
            "tool": doc.get("tool"),
            "prompt": prompt,
            "gen": gen,
            "flags": doc.get("flags") if isinstance(doc.get("flags"), str) and doc.get("flags") else "default",
            "at_depth": at_depth,
            "source": os.path.basename(path),
        }
    return body


_COMPACT_RE = re.compile(r"(?i)\bcompact(?:ing|ed|ion)\b")
_KEEP_STAGE = (
    "id",
    "working",
    "counts_toward_pass",
    "requests",
    "prompt_tokens",
    "gen_tokens",
    "wall_s",
    "max_prompt_tokens",
    "max_completion_tokens",
    "length_stops",
    "outcome",
    "verify",
    "conformance",
    "conformance_exit",
    "lines",
    "label",
    "serve_evidence",
    "language",
    "budget_lines",
    "axes",
)


def _compaction_count(stage: dict) -> int | None:
    """A present capture with no compaction line is zero. A missing capture is unknown."""
    data = os.environ.get("A770B_DATA") or ""
    if not data:
        return None
    import suite_report

    path = suite_report.capture_path_for_stage(stage, data)
    if not path or os.path.islink(path) or not os.path.isfile(path):
        return None
    count = 0
    in_transcript = False
    try:
        for line in open(path, encoding="utf-8", errors="replace"):
            heading = line.rstrip("\r\n")
            if heading.startswith("## "):
                if in_transcript:
                    break
                in_transcript = heading == "## opencode transcript tail"
                continue
            if not in_transcript:
                continue
            if line.startswith(("+", "-")):
                continue
            if _COMPACT_RE.search(line):
                count += 1
    except OSError:
        return None
    return count


def _empty_patch_text(stage: dict) -> str | None:
    label = stage.get("label")
    data = os.environ.get("A770B_DATA") or ""
    if not data or not isinstance(label, str) or not label or "/" in label or label.startswith("."):
        return None
    path = os.path.join(data, "results", f"{label}.verify.json")
    if not os.path.isfile(path) or os.path.islink(path):
        return None
    try:
        doc = _load_json(path)
    except QualifyError:
        return None
    error = doc.get("error")
    if not isinstance(error, str):
        return None
    if "patch is empty" in error or "changed nothing" in error:
        return error
    return None


def _stage_copy(stage: dict) -> dict:
    item = {}
    for key in _KEEP_STAGE:
        if key in stage:
            item[key] = stage.get(key)
    item.setdefault("counts_toward_pass", stage.get("counts_toward_pass", True))
    counted = _compaction_count(stage)
    if counted is not None:
        item["compaction_lines"] = counted
    elif "compaction_lines" in stage:
        item["compaction_lines"] = stage.get("compaction_lines")
    evidence = _empty_patch_text(stage)
    if evidence:
        item["outcome"] = "empty_patch"
        item["empty_patch"] = evidence
    return item


def _suite_result_path(job: str, text: str) -> tuple[str | None, str]:
    matches = list(
        re.finditer(
            r"(suite complete:|suite incomplete — results:|partial results:)\s*(\S+)",
            text or "",
        )
    )
    if not matches:
        return None, ""
    last = matches[-1]
    kind = "complete" if last.group(1) == "suite complete:" else "incomplete"
    return _allowed_evidence_file(job, last.group(2)), kind


def _parse_suite(job: str, text: str) -> dict:
    path, kind = _suite_result_path(job, text)
    body: dict = {"completed": False, "stages": []}
    if path is None:
        return body
    try:
        doc = _load_json(path)
    except QualifyError:
        return body
    raw_stages = [stage for stage in doc.get("stages") or [] if isinstance(stage, dict)]
    stages = [_stage_copy(stage) for stage in raw_stages]
    body["completed"] = kind == "complete"
    body["stages"] = stages
    body["source"] = os.path.basename(path)
    if isinstance(doc.get("instrument"), str):
        body["instrument"] = doc["instrument"]
    refs = [stage for stage in stages if str(stage.get("id") or "").startswith("ref-")]
    if refs:
        body["references"] = {
            "passed": sum(1 for stage in refs if stage.get("working") is True),
            "attempts": len(refs),
        }
    import suite_report

    def _whole(items: list[dict], key: str) -> list[int]:
        return [
            stage[key]
            for stage in items
            if isinstance(stage.get(key), int) and not isinstance(stage.get(key), bool)
        ]

    # requests is what a row publishes and the window check reads back: counted stages only.
    counted = [stage for stage in stages if stage.get("counts_toward_pass", True) is not False]
    prompts = _whole(counted, "max_prompt_tokens")
    gens = _whole(counted, "max_completion_tokens")
    stops = _whole(counted, "length_stops")
    data = os.environ.get("A770B_DATA") or ""
    readings = [
        suite_report.delivered_for_stage(stage, data)
        for stage in raw_stages
        if stage.get("counts_toward_pass", True) is not False
    ]
    rates = {}
    for index, key in enumerate(("prefill_tps", "decode_tps")):
        values = [pair[index] for pair in readings if pair[index] is not None and pair[index] > 0]
        rates[key] = round(statistics.median(values), 1) if values else None
    if prompts or gens or stops or any(rates.values()):
        body["requests"] = {
            "max_prompt_tokens": max(prompts) if prompts else None,
            "max_completion_tokens": max(gens) if gens else None,
            "length_stops": sum(stops) if stops else None,
            **rates,
            "source": os.path.basename(path),
        }
    # The run's observed peak and its as-delivered speed cover every stage that ran.
    peaks = _whole(stages, "max_prompt_tokens")
    if peaks:
        body["peak_prompt_tokens"] = max(peaks)
    _pairs, medians = suite_report.delivered({"stages": raw_stages}, data)
    prefill = medians.get("prefill_tps") if isinstance(medians, dict) else None
    decode = medians.get("decode_tps") if isinstance(medians, dict) else None
    if isinstance(medians, dict) and prefill and decode:
        body["delivered"] = {
            "prefill_tps": prefill,
            "decode_tps": decode,
            "source": os.path.basename(path),
        }
    return body


def _suite_stages(item: dict) -> list:
    stages = item.get("stages")
    return list(stages) if isinstance(stages, list) else []


def _merge_blocked(previous: dict, body: dict) -> str | None:
    """Why these attempts must not become one stage list. None when they may join."""
    if isinstance(previous.get("kept_attempts"), list):
        reason = previous.get("unmerged")
        return reason if isinstance(reason, str) and reason else "recorded instruments differ"
    prev = _recorded_instrument(previous.get("instrument"))
    new = _recorded_instrument(body.get("instrument"))
    if prev and new and prev != new:
        return "recorded instruments differ"
    # Stages with no recorded instrument are not counted under the attempt that has one.
    if (prev and not new and _suite_stages(body)) or (new and not prev and _suite_stages(previous)):
        return "an attempt recorded no instrument"
    return None


def _keep_attempts_apart(previous: dict, body: dict, reason: str) -> dict:
    """Both payloads stay. Neither stage list is counted under the other's instrument."""
    if isinstance(previous.get("kept_attempts"), list):
        kept = list(previous["kept_attempts"])
    else:
        kept = [previous]
    kept.append(body)
    return {
        "completed": False,
        "attempts": int(previous.get("attempts") or 0) + 1,
        "stages": [],
        "kept_attempts": kept,
        "unmerged": reason,
    }


def _merge_suite(previous: dict, body: dict) -> dict:
    """Keep every pass of one recorded instrument.

    Attempts whose recorded instruments differ stay apart: each attempt's stages
    remain on that attempt, so one version is not counted under the other's label.
    An attempt that recorded no instrument and has stages of its own is kept the
    same way. Two attempts that recorded the same instrument, or that both
    recorded none, still join. A later failure does not erase an earlier success,
    and does not invent one.
    """
    reason = _merge_blocked(previous, body)
    if reason:
        return _keep_attempts_apart(previous, body, reason)
    merged = dict(body)
    prev_stages = previous.get("stages") if isinstance(previous.get("stages"), list) else []
    new_stages = body.get("stages") if isinstance(body.get("stages"), list) else []
    merged["stages"] = list(prev_stages) + list(new_stages)
    merged["attempts"] = int(previous.get("attempts") or 0) + 1
    merged["completed"] = bool(previous.get("completed") and body.get("completed"))
    prev_refs = previous.get("references") if isinstance(previous.get("references"), dict) else {}
    new_refs = body.get("references") if isinstance(body.get("references"), dict) else {}
    if prev_refs or new_refs:
        def _count(item, key):
            value = item.get(key)
            return value if isinstance(value, int) and not isinstance(value, bool) else 0

        merged["references"] = {
            "passed": _count(prev_refs, "passed") + _count(new_refs, "passed"),
            "attempts": _count(prev_refs, "attempts") + _count(new_refs, "attempts"),
        }
    if previous.get("requests") and not body.get("requests"):
        merged["requests"] = previous["requests"]
    elif isinstance(previous.get("requests"), dict) and isinstance(body.get("requests"), dict):
        left = previous["requests"]
        right = body["requests"]
        merged["requests"] = dict(right)
        for key in ("max_prompt_tokens", "max_completion_tokens"):
            values = [item.get(key) for item in (left, right) if isinstance(item.get(key), int) and not isinstance(item.get(key), bool)]
            merged["requests"][key] = max(values) if values else None
        stops = [
            item.get("length_stops")
            for item in (left, right)
            if isinstance(item.get("length_stops"), int) and not isinstance(item.get("length_stops"), bool)
        ]
        merged["requests"]["length_stops"] = sum(stops) if stops else None
        for key in ("prefill_tps", "decode_tps"):
            if right.get(key) is None and left.get(key) is not None:
                merged["requests"][key] = left.get(key)
    if body.get("delivered") is None and isinstance(previous.get("delivered"), dict):
        merged["delivered"] = previous["delivered"]
    peaks = [
        value
        for value in (previous.get("peak_prompt_tokens"), body.get("peak_prompt_tokens"))
        if isinstance(value, int) and not isinstance(value, bool)
    ]
    if peaks:
        merged["peak_prompt_tokens"] = max(peaks)
    if _recorded_instrument(merged.get("instrument")) is None:
        previous_instrument = _recorded_instrument(previous.get("instrument"))
        if previous_instrument:
            merged["instrument"] = previous_instrument
    return merged


_VRAM_SOURCES = {"fdinfo": "fdinfo drm-resident-vram0", "mem_util": "nvtop mem_util x card total"}


def _vram_origin(default: str, tag) -> str:
    """The source of a VRAM figure: default for nvtop byte figures, else the fallback that gave it."""
    if tag not in _VRAM_SOURCES:
        return default
    return f"{default}: {_VRAM_SOURCES[tag]}" if default != "nvtop" else _VRAM_SOURCES[tag]


def _parse_serve(text: str, rc: int) -> dict:
    """serve_compose.sh prints prose. A healthy start names the container and the VRAM line."""
    body: dict = {}
    blob = text or ""
    started = (
        "started server container" in blob
        or "· Strata" in blob
        or "already up (" in blob
    )
    body["load_ok"] = bool(rc == 0 and started)
    found = re.search(
        r"VRAM after load:\s*([0-9]+(?:\.[0-9]+)?)\s*GiB\s*≤\s*.*?\s+([0-9]+(?:\.[0-9]+)?)\s*GiB",
        text or "",
    )
    if found:
        body["vram_after_load"] = float(found.group(1))
        body["vram_cap"] = float(found.group(2))
        source = re.search(r"VRAM after load:[^\n]*\(VRAM source: (fdinfo|mem_util)\)", text or "")
        if source:
            body["vram_source"] = source.group(1)
    times = re.findall(r"^phase_s\s+(\d+)\s*$", text or "", re.MULTILINE)
    if times:
        body["load_s"] = int(times[-1])
    return body


def _command_line(job: str, phase: str) -> str:
    path = os.path.join(job, "evidence", "argv.log")
    if not os.path.isfile(path) or os.path.islink(path):
        return ""
    last = ""
    prefix = phase + ":"
    try:
        for line in open(path, encoding="utf-8", errors="replace"):
            if line.startswith(prefix):
                last = line.strip()
    except OSError:
        return ""
    return last


def _phase_measured(phase: str, body: dict) -> bool:
    if phase == "serve":
        return body.get("load_ok") is True or isinstance(body.get("vram_after_load"), (int, float))
    if phase == "speed":
        return isinstance(body.get("rows"), list) and bool(body.get("rows"))
    if phase == "window":
        return isinstance(body.get("resets"), int) or body.get("ttft_8k") is not None
    if phase == "depth":
        # unanswered is a measured failure to measure. It still needs a why.
        return isinstance(body.get("score"), int) or body.get("passed") is True
    if phase == "suite":
        return bool(body.get("stages")) or body.get("completed") is True
    if phase == "smoke":
        return any(isinstance(body.get(key), bool) for key in ("models", "tool", "completion"))
    return True


def _attach_why(job: str, phase: str, body: dict, rc: int, log: str | None = None) -> dict:
    if _phase_measured(phase, body):
        return body
    rel = log or f"phases/{phase}.log"
    why = body.get("why")
    if isinstance(why, dict) and why.get("reason"):
        why.setdefault("command", _command_line(job, phase) or phase)
        why.setdefault("rc", rc)
        why.setdefault("log", rel)
        body["why"] = why
        return body
    reason = body.get("not_measured") or f"{phase} produced no measurement"
    body["why"] = {
        "command": _command_line(job, phase) or phase,
        "rc": rc,
        "log": rel,
        "reason": reason,
    }
    return body


def apply_phase(job: str, phase: str, text: str, rc: int, log: str | None = None) -> None:
    """Store a phase. A stub JSON line wins; otherwise the real harness text is parsed."""
    body = _stub_body(phase, text)
    if body is None:
        if phase == "window":
            body = _parse_window(job, text)
        elif phase == "depth":
            body = _parse_depth(text)
        elif phase == "speed":
            body = _parse_speed(job, text)
        elif phase == "suite":
            body = _parse_suite(job, text)
        elif phase == "serve":
            body = _parse_serve(text, rc)
        else:
            body = {}
    body = _attach_why(job, phase, body, rc, log)
    body["rc"] = rc
    if phase == "gate":
        set_image(job, text)
        write_note(job, "gate.json", body)
        return
    if phase == "serve":
        cid = str(body.get("cid") or "")
        if cid and re.fullmatch(r"[A-Za-z0-9._:-]{1,80}", cid):
            cid_path = os.path.join(job, "cid")
            if not os.path.islink(cid_path):
                _write_private(cid_path, cid + "\n")
        previous = _evidence(job, "serve.json")
        merged = dict(previous)
        for key, value in body.items():
            if key == "rc" or value is not None:
                merged[key] = value
        write_note(job, "serve.json", merged)
        return
    if phase == "suite":
        previous = _evidence(job, "suite.json")
        if previous:
            body = _merge_suite(previous, body)
        else:
            body["attempts"] = 1
        write_note(job, "suite.json", body)
        return
    write_note(job, f"{phase}.json", body)


def _vram_peak(job: str):
    path = os.path.join(job, "evidence", "vram-samples.txt")
    if not os.path.isfile(path) or os.path.islink(path):
        return None
    peak = None
    try:
        for line in open(path, encoding="utf-8", errors="replace"):
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                value = float(parts[-1])
            except ValueError:
                continue
            peak = value if peak is None else max(peak, value)
    except OSError:
        return None
    return peak


def _vram_peak_source(job: str):
    """The source tag of the highest sample; None when nvtop's byte figures gave it."""
    path = os.path.join(job, "evidence", "vram-samples.txt")
    if not os.path.isfile(path) or os.path.islink(path):
        return None
    peak = source = None
    try:
        for line in open(path, encoding="utf-8", errors="replace"):
            parts = line.split()
            try:
                value = float(parts[-1])
            except (ValueError, IndexError):
                continue
            if len(parts) >= 2 and (peak is None or value > peak):
                peak, source = value, parts[1] if len(parts) == 3 else None
    except OSError:
        return None
    return source


def _plan_engine(job: str) -> str:
    path = os.path.join(job, "plan.json")
    if not os.path.isfile(path) or os.path.islink(path):
        return ""
    try:
        engine = _load_json(path).get("engine")
    except (QualifyError, OSError, ValueError):
        return ""
    return engine if isinstance(engine, str) else ""


def _strata_pinned_gib(path: str):
    """GiB from Strata's own pinned-RAM observation. host_buffers_mib is ignored."""
    if not path or os.path.islink(path) or not os.path.isfile(path):
        return None
    try:
        doc = _load_json(path)
    except (QualifyError, OSError, ValueError):
        return None
    observed = doc.get("observed_pinned_host_memory")
    if not isinstance(observed, dict):
        return None
    value = observed.get("value_bytes")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return value / float(1024 ** 3)


def _ram_from_evidence(job: str, load_ok: bool = False):
    job_copy = os.path.join(job, "evidence", "engine-evidence.json")
    # Phase 5 can rewrite the global pointer before assemble. Strata's row
    # uses only this job's copy of the pinned-RAM observation.
    if _plan_engine(job) == "strata":
        return _strata_pinned_gib(job_copy)
    candidates = [job_copy]
    if load_ok is True:
        data = os.environ.get("A770B_DATA") or ""
        pointer = os.path.join(data, "logs", "serve-evidence.path") if data else ""
        if pointer and os.path.isfile(pointer) and not os.path.islink(pointer):
            try:
                target = open(pointer, encoding="utf-8").read().strip()
            except OSError:
                target = ""
            if target:
                candidates.insert(0, target)
    for path in candidates:
        if not path or os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            doc = _load_json(path)
        except QualifyError:
            continue
        mib = doc.get("host_buffers_mib")
        if isinstance(mib, (int, float)) and not isinstance(mib, bool) and mib >= 0:
            return mib / 1024.0
    return None


def _far_speed(job: str, window: dict) -> dict | None:
    points = window.get("points") if isinstance(window, dict) else None
    if not isinstance(points, dict):
        return None
    plan_path = os.path.join(job, "plan.json")
    if not os.path.isfile(plan_path) or os.path.islink(plan_path):
        return None
    try:
        far = _load_json(plan_path).get("far_end")
    except QualifyError:
        return None
    point = points.get(str(far))
    if not isinstance(point, dict):
        return None
    return {
        "tokens": point.get("tokens"),
        "prefill_tps": point.get("prefill_tps"),
        "decode_tps": point.get("decode_tps"),
        "ttft_s": point.get("ttft_s"),
    }


def _unmeasured(serve, smoke, speed, window, depth, suite) -> list:
    notes = {
        "serve": serve,
        "smoke": smoke,
        "speed": speed,
        "window": window,
        "depth": depth,
        "suite": suite,
    }
    found = []
    for phase, note in notes.items():
        why = note.get("why") if isinstance(note, dict) else None
        if isinstance(why, dict) and why.get("reason"):
            item = dict(why)
            item["phase"] = phase
            found.append(item)
    return found


def _tasks_from_stages(stages: list, plan: dict) -> dict | None:
    return _export_tasks({"suite": {"stages": stages}}, plan)


def _profiling_recorded(job: str) -> bool:
    path = os.path.join(job, "evidence", "profiling-start.json")
    if not os.path.isfile(path) or os.path.islink(path):
        return False
    try:
        confirmed = _load_json(path).get("confirmed")
    except QualifyError:
        return False
    if not isinstance(confirmed, dict):
        return False
    return all(value is True for value in confirmed.values())


def _collected_suite(suite: dict) -> dict:
    """What assemble keeps of a suite note.

    instrument, unmerged and kept_attempts are the labelling. source is the
    results filename and stays on the phase note; requests.source already
    carries it when requests were recorded. attempts is the merge counter.
    rc and why are phase status, and why is already listed under unmeasured.
    peak_prompt_tokens and delivered are lifted to the top of the collected note.
    """
    body = {
        "completed": suite.get("completed"),
        "stages": suite.get("stages") if isinstance(suite.get("stages"), list) else [],
        "references": suite.get("references") if isinstance(suite.get("references"), dict) else {},
        "requests": suite.get("requests") if isinstance(suite.get("requests"), dict) else {},
    }
    reason = suite.get("unmerged")
    if isinstance(reason, str) and reason.strip():
        body["unmerged"] = reason
        kept = suite.get("kept_attempts")
        if isinstance(kept, list):
            body["kept_attempts"] = kept
        return body
    recorded = _recorded_instrument(suite.get("instrument"))
    if recorded:
        body["instrument"] = recorded
    return body


def assemble(job: str) -> None:
    """Build evidence/collected.json from the phase notes. Missing stays absent."""
    serve = _evidence(job, "serve.json")
    smoke = _evidence(job, "smoke.json")
    speed = _evidence(job, "speed.json")
    window = _evidence(job, "window.json")
    depth = _evidence(job, "depth.json")
    suite = _evidence(job, "suite.json")
    hooks = _evidence(job, "hooks.json")
    card = _evidence(job, "card.json")
    collected = {
        "load_ok": serve.get("load_ok"),
        "vram_after_load": serve.get("vram_after_load"),
        "vram_cap": serve.get("vram_cap"),
        "vram_peak": serve.get("vram_peak"),
        "load_s": serve.get("load_s"),
        "ram_gb_extra": serve.get("ram_gb_extra"),
        "smoke": {
            "models": smoke.get("models"),
            "completion": smoke.get("completion"),
            "tool": smoke.get("tool"),
        },
        "speed": speed.get("rows") if isinstance(speed.get("rows"), list) else [],
        "profile_speed": speed.get("profile_speed") if isinstance(speed.get("profile_speed"), dict) else {},
        "window_resets": window.get("resets"),
        "ttft_8k": window.get("ttft_8k"),
        "ttft_far": window.get("ttft_far"),
        "depth_pass": depth.get("passed"),
        "depth_score": depth.get("score"),
        "depth_tokens": depth.get("depth_tokens"),
        "unanswered": bool(depth.get("unanswered")),
        "depth_not_measured": depth.get("not_measured"),
        "suite": _collected_suite(suite),
        "requests": suite.get("requests") if isinstance(suite.get("requests"), dict) else {},
        "peak_prompt_tokens": suite.get("peak_prompt_tokens", "unknown"),
        "delivered": suite.get("delivered") if isinstance(suite.get("delivered"), dict) else serve.get("delivered"),
        "hooks": hooks,
        "statistics": suite.get("statistics") if isinstance(suite.get("statistics"), dict) else {},
        "bench": speed.get("bench") if isinstance(speed.get("bench"), dict) else None,
        "card_free": {
            "containers": card.get("containers"),
            "vram_gib": card.get("vram_gib"),
            "idle_gib": card.get("idle_gib"),
        },
    }
    peak = _vram_peak(job)
    if peak is not None:
        collected["vram_peak"] = peak
    for key, tag in (("vram_source", serve.get("vram_source")), ("vram_peak_source", _vram_peak_source(job))):
        if tag:
            collected[key] = tag
    if collected.get("ram_gb_extra") is None:
        ram = _ram_from_evidence(job, collected.get("load_ok") is True)
        if ram is not None:
            collected["ram_gb_extra"] = ram
    far_point = _far_speed(job, window)
    if far_point:
        collected["far_end"] = far_point
    collected["unmeasured"] = _unmeasured(serve, smoke, speed, window, depth, suite)
    if _profiling_recorded(job):
        collected["profiling_ok"] = True
    plan_path = os.path.join(job, "plan.json")
    plan = _load_json(plan_path) if os.path.isfile(plan_path) else {}
    tasks = _tasks_from_stages(suite.get("stages") if isinstance(suite.get("stages"), list) else [], plan)
    if tasks:
        collected["measured_tasks"] = tasks
    write_note(job, "collected.json", collected)


def _flag(argv: list[str], name: str) -> str | None:
    if name not in argv:
        return None
    index = argv.index(name)
    if index + 1 >= len(argv):
        raise QualifyError(f"{name} needs a value")
    return argv[index + 1]


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(
            "usage: qualify_lib.py plan|flags|status-merge|status-show|status-human|init-job|"
            "summarise|export|preflight|confirm|identity|forward-env|job-dir|pick|"
            "apply-phase|assemble|set-image",
            file=sys.stderr,
        )
        return 2
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "plan":
            return cmd_plan(rest)
        if cmd == "flags":
            if not rest:
                raise QualifyError("flags needs an engine")
            engine = canonical_engine(rest[0])
            for token in profiling_contract.flags(engine):
                print(token)
            return 0
        if cmd == "status-merge":
            job, patch = _load_patch(rest)
            status_merge(job, patch)
            return 0
        if cmd == "status-show":
            job = rest[rest.index("--job") + 1]
            json.dump(status_show(job), sys.stdout, indent=2)
            sys.stdout.write("\n")
            return 0
        if cmd == "status-human":
            job = rest[rest.index("--job") + 1]
            sys.stdout.write(status_human(job))
            return 0
        if cmd == "init-job":
            job = rest[rest.index("--job") + 1]
            plan_path = rest[rest.index("--plan") + 1]
            launch = "setsid"
            if "--launch" in rest:
                launch = rest[rest.index("--launch") + 1]
            init_job(job, _load_json(plan_path), launch)
            return 0
        if cmd == "preflight":
            job = rest[rest.index("--job") + 1]
            preflight(job)
            return 0
        if cmd == "summarise":
            job = rest[rest.index("--job") + 1]
            abort_reason = _flag(rest, "--abort-reason")
            summarise(job, abort_reason)
            return 0
        if cmd == "export":
            parser = _PlanParser(add_help=False)
            parser.add_argument("--job", required=True)
            parser.add_argument("--out")
            parser.add_argument("--allow-incomplete", action="store_true")
            args = parser.parse_args(rest)
            export_job(args.job, args.out, args.allow_incomplete)
            return 0
        if cmd == "confirm":
            job = rest[rest.index("--job") + 1]
            host = rest[rest.index("--host") + 1] if "--host" in rest else "127.0.0.1"
            port = rest[rest.index("--port") + 1] if "--port" in rest else "9"
            log_path = rest[rest.index("--log") + 1] if "--log" in rest else ""
            log_text = ""
            if log_path and os.path.isfile(log_path):
                with open(log_path, encoding="utf-8", errors="replace") as handle:
                    log_text = handle.read()
            confirm_server(job, log_text, host, int(port))
            return 0
        if cmd == "identity":
            parser = _PlanParser(add_help=False)
            parser.add_argument("--pid", required=True)
            parser.add_argument("--starttime", required=True)
            parser.add_argument("--job")
            args = parser.parse_args(rest)
            if runner_identity(args.pid, args.starttime, PROJECT, args.job):
                return 0
            return 2
        if cmd == "starttime":
            print(proc_starttime(rest[0]) or "")
            return 0
        if cmd == "forward-env":
            for name, value in iter_forward_env():
                sys.stdout.buffer.write(f"{name}={value}\0".encode())
            return 0
        if cmd == "job-dir":
            print(job_dir(os.environ["A770B_DATA"], rest[0]))
            return 0
        if cmd == "pick":
            print(pick_job(os.environ["A770B_DATA"]))
            return 0
        if cmd == "apply-phase":
            job = _flag(rest, "--job")
            phase = _flag(rest, "--phase")
            rc_text = _flag(rest, "--rc") or "0"
            log_rel = _flag(rest, "--log")
            if not job or not phase:
                raise QualifyError("apply-phase needs --job and --phase")
            apply_phase(job, phase, sys.stdin.read(), int(rc_text), log_rel)
            return 0
        if cmd == "assemble":
            assemble(_flag(rest, "--job") or "")
            return 0
        if cmd == "set-image":
            set_image(_flag(rest, "--job") or "", sys.stdin.read())
            return 0
        if cmd == "note":
            job = _flag(rest, "--job")
            name = _flag(rest, "--name")
            if not job or not name:
                raise QualifyError("note needs --job and --name")
            body = json.loads(sys.stdin.read() or "{}")
            if not isinstance(body, dict):
                raise QualifyError("note body must be a JSON object")
            write_note(job, name, body)
            return 0
        raise QualifyError(f"unknown qualify_lib command {cmd}")
    except QualifyError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return exc.code
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
