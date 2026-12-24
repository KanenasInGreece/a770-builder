#!/usr/bin/env python3
"""The profiles registry: validate, export, inspect and render `config/registry/<card>.<mode>.json`.

A registry is one file per card and mode, under `config/registry/` (e.g. `config/registry/a770.display.json`), the
single source of truth for that card's rows (one row per card identity). This tool: validates the file
(`check`, or every file under `config/registry/` when no `--file` is given); prints the shell defaults the
harness `eval`s (`env`); prints the file as JSON, optionally with what is actually served
(`card`); prints ready / also / the cold full slice a caller can pick a row from (`menu`);
prints the one line a card with no measured rows shows (`empty-line`); and prints the installed card's
block (`render --installed`). The documentation pages, the catalogue among them, are built by `docs_pages.py`.

A row's `speed` object may carry two more, both optional and neither computed by this
tool. `speed.bench` is copied from a measurement by hand; `speed.delivered` is written
into the row `harness/ladder.sh` prints, and is the only place a registry row holds the
suite's as-delivered medians:

- `speed.bench`: the standard llama-bench instrument run at the row's own served flags
  (`harness/bench_speed.sh <profile>`) — `tool` (the build id llama-bench itself reports),
  `prompt`/`gen` (its `-p`/`-n`), `flags` (the full command line), `at_depth` (one entry per
  `-d` depth measured, keyed by the depth as a digit string, each `{"pp": ..., "tg": ...}`
  in tokens/second), and `source` (the results file under `A770B_DATA/results/` it came
  from).
- `speed.delivered`: the standard suite's own as-delivered medians (`harness/suite_report.py`
  on a `run_suite.sh` results file) — `prefill_tps`, `decode_tps`, and `source` (the suite
  results file).

`speed.decode_tps` and `speed.prefill_tps` keep their four keys (`8k`, `32k`, `64k`,
`100k`) exactly as before this pair was added; when a row also carries `speed.bench`, those
four keys MAY be filled from `bench.at_depth` by depth: `8k` from `at_depth["8192"]`, `32k`
from `at_depth["32768"]`, `64k` from `at_depth["65536"]`, `100k` from `at_depth["100000"]`
(or, on a window that ends before 110k, from whichever depth the row's own far end used) —
`decode_tps.<k>` from that depth's `tg`, `prefill_tps.<k>` from its `pp`. This tool never
performs that fill itself: a row's author reads `bench.at_depth` and writes the four keys by
hand, the same way every other number in the registry is a human transcription of a
measurement, not a derived value.

A row's `thinking` object is optional and carries what the server's five thinking controls
were measured at: `mode` ("on"|"off"|"auto", `--reasoning`), `effort`
("low"|"medium"|"high"|"xhigh"|"default", `--reasoning-effort`), `budget` (int, -1
unrestricted, 0 or a positive token count, `--reasoning-budget`), `budget_message` (string,
`--reasoning-budget-message`), `preserve` (bool, `--reasoning-preserve` /
`--no-reasoning-preserve`) and `source` (where the setting came from). Every key is optional;
an unknown key or a wrong type is refused. The older top-level `reasoning` field ("on"/"off")
stays for now and must not contradict `thinking.mode` when both are set (an "auto" mode never
contradicts either value of `reasoning`).

A row's `requests` object is optional. It records the suite's peak request, not a speed:
`max_prompt_tokens` and `max_completion_tokens` (a positive int or null), `length_stops`
(an int of at least 0, or null), `prefill_tps` and `decode_tps` (a positive number or null),
and `source` (a non-empty string with no slash, the results file's base name). The keys are
exact. An unknown key is refused. It is not `speed`, `speed.delivered`, or `measured_tasks`.

A row may also name the serving triple that a GGUF nickname hides: `engine` (`llama.cpp`,
`vllm`, `sglang`, or `strata`), `checkpoint` (`format`, `weight_quant`, `activation_quant`), and `kernel` (`path`,
`xmx`, `evidence`). All three are optional. Omitted means untested, not "the same as the
quant label". A GGUF K-quant or I-quant is weights-only: `activation_quant` is `none` (activations
stay in the engine's working precision). `none` is not 4-bit local math. `kernel` is filled only
when the GPU vs CPU-like path (and whether XMX ran) was actually observed; do not invent it from
the filename.
"""

import argparse
import json
import os
import re
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Optional

_HARNESS_DIR = str(Path(__file__).resolve().parent)
if _HARNESS_DIR not in sys.path:
    sys.path.insert(0, _HARNESS_DIR)

import cards
import compose_override
from live_backend import peek

try:
    import engine_state
except ImportError:
    engine_state = None  # type: ignore[assignment]
import profiling_contract


def profile_env_name(name: str, field: str = "MODEL") -> str:
    """A770B_<PROFILE>_<FIELD> in the form the shell can export.

    Hyphens become underscores and letters are upper-cased, the same spelling
    a770b_profile_var reads. A hyphen in the name is not a valid export.
    """
    chars = []
    for ch in name:
        if "a" <= ch <= "z":
            chars.append(ch.upper())
        elif ch == "-":
            chars.append("_")
        else:
            chars.append(ch)
    return "A770B_" + "".join(chars) + "_" + field


REPO_ROOT = Path(__file__).resolve().parents[1]
# The project these commands read and render. --root points them at another tree (tests use a temp copy, so they
# never write the tracked registry or documents).
PROJECT_ROOT = REPO_ROOT
REGISTRY_DIR = PROJECT_ROOT / "config" / "registry"
CARDS_FILE = PROJECT_ROOT / "config" / "cards.json"
# Published pages set this false so a local card never enters the catalogue.
READ_LOCAL_CARDS = True
ENGINES_FILE = PROJECT_ROOT / "config" / "engines.json"
_ROOT_OVERRIDDEN = False
# The shape of a card id: what env.sh accepts before it builds a registry path from one.
CARD_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
DEFAULT_SUITE = REPO_ROOT / "kit" / "suite.json"


class _DuplicateKeyError(Exception):
    def __init__(self, key):
        self.key = key
        super().__init__(key)


def kit_instrument(suite_path: Optional[Path] = None) -> str:
    path = Path(suite_path) if suite_path is not None else DEFAULT_SUITE
    data = json.loads(path.read_text(encoding="utf-8"))
    suite_id = data.get("suite")
    version = data.get("kit_version")
    if not isinstance(suite_id, str) or not suite_id:
        raise ValueError("suite.json: suite must be a non-empty string")
    if not isinstance(version, str) or not version:
        raise ValueError("suite.json: kit_version must be a non-empty string")
    return f"{suite_id}@{version}"


def _kit_suite_id(instrument: str) -> Optional[str]:
    """The suite id of a kit instrument (`SUITE-1` from `SUITE-1@2`). A `seat:` value is not one."""
    if not isinstance(instrument, str) or instrument.startswith("seat:"):
        return None
    suite_id, sep, version = instrument.partition("@")
    if not sep or not suite_id or not version or any(ch in suite_id for ch in ": \t"):
        return None
    return suite_id


def _registry_instruments_compatible(left: str, right: str) -> bool:
    """Kit versions of one suite may share a registry. Any other pair must match exactly."""
    if left == right:
        return True
    left_suite = _kit_suite_id(left)
    right_suite = _kit_suite_id(right)
    return left_suite is not None and left_suite == right_suite

NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
SPEED_KEYS = {"8k", "32k", "64k", "100k"}
# bf16 records a vLLM log that says kv_cache_dtype=auto on dtype bfloat16.
# fp8_e4m3 records an SGLang argv that sets --kv-cache-dtype fp8_e4m3.
# llama.cpp rows stay on f16, q8_0, q4_0: that serve sends kv through as -ctk/-ctv.
# int8 records the native Strata KV mode.
KV_ORDER = ("f16", "bf16", "fp8_e4m3", "q8_0", "q4_0", "int8")
KV_VALUES = set(KV_ORDER)
KV_LIST = ", ".join(KV_ORDER)
VLLM_IMAGE_RE = re.compile(r"^[A-Za-z0-9_.:/-]+$")
ON_OFF_VALUES = {"on", "off"}
MODE_VALUES = {"display", "inference"}
PLACEMENT_VALUES = {"host", "container", "remote"}
SAMPLING_NUMBER_KEYS = {"temperature", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty"}
SAMPLING_MODE_VALUES = {"thinking", "instruct"}
SAMPLING_KEYS = SAMPLING_NUMBER_KEYS | {"mode", "source"}
THINKING_KEYS = {"mode", "effort", "budget", "budget_message", "preserve", "source"}
THINKING_MODE_VALUES = {"on", "off", "auto"}
THINKING_EFFORT_VALUES = {"low", "medium", "high", "xhigh", "default"}
CATEGORY_VALUES = {"dense", "moe"}
WEIGHT_CLASS_RE = re.compile(r"^[0-9]+b(-[ae][0-9]+b)?$")
TOOL_PARSER_RE = re.compile(r"^[a-z0-9_]+$")
FAR_END_KEYS = {"tokens", "decode_tps", "prefill_tps", "ttft_s"}
BENCH_KEYS = {"tool", "prompt", "gen", "flags", "at_depth", "source"}
BENCH_AT_DEPTH_VALUE_KEYS = {"pp", "tg"}
DELIVERED_KEYS = {"prefill_tps", "decode_tps", "source"}
REQUEST_KEYS = {
    "max_prompt_tokens", "max_completion_tokens", "length_stops",
    "prefill_tps", "decode_tps", "source",
}
FIT_KEYS = {"code", "think", "write"}
SUITE_KEYS = {"briefs", "runs", "passed", "timeouts", "mean_wall_s", "source", "instrument", "stages", "reviewer"}
SUITE_REQUIRED_KEYS = {"briefs", "runs", "passed", "source"}
STAGE_KEYS = {
    "id", "working", "conformance", "lines", "budget_lines", "maintainable", "usable", "wall_s", "axes",
    "counts_toward_pass",
}
MAINTAINABLE_USABLE_VALUES = (0, 3, 5)
REVIEWER_KEYS = {"profile", "model", "ctx", "sampling", "rubric_sha256"}
TEMP_FLAG_RE = re.compile(r"(?:^|\s)--temp(?:\s|=)")
TOP_P_FLAG_RE = re.compile(r"(?:^|\s)--top-p(?:\s|=)")
TASK_T1_PASS_RE = re.compile(r"^pass(?:\s*\(.*\))?$", re.IGNORECASE)

STRING_KEYS = (
    "model", "source", "family", "architecture", "quant", "kv", "kv_v", "flash_attention",
    "reasoning", "extra", "capability_source", "use_for", "depth_probe_100k", "task_t1",
    "category", "weight_class", "measured_on", "card", "backend", "mode", "placement",
    "task", "evidence", "engine", "tool_parser", "reasoning_parser", "vllm_image",
    "useful_ctx_rule",
)
# The task classes a row competes in. The organizing axis of a registry is now the task,
# not the window: a row is a (model, quant, KV, context, sampling) cell that wins one of these.
TASK_VALUES = {
    "code-edit", "code-read", "debug-test", "prose-docs", "os-ops", "data-structured",
    "instruction-agentic",
}
INT_KEYS = ("ctx", "useful_ctx", "timeout_s", "output_tokens", "absorb_max_s")
OTHER_KEYS = (
    "vram_gib_after_load", "ram_gb_extra", "params_b", "speed", "capability", "sampling", "fit", "suite",
    "instrument", "thinking", "operator_override", "checkpoint", "kernel", "measured_tasks",
    "requests", "profiling", "artifact", "engine_tested", "image_options",
)
PROFILE_KEYS = set(STRING_KEYS) | set(INT_KEYS) | set(OTHER_KEYS)
OPTIONAL_KEYS = {
    "kv_v", "sampling", "output_tokens", "fit", "suite", "thinking", "placement", "task_t1", "task",
    "evidence", "operator_override", "engine", "checkpoint", "kernel", "tool_parser",
    "reasoning_parser", "vllm_image", "measured_tasks", "requests", "profiling",
    "useful_ctx_rule", "absorb_max_s", "artifact", "engine_tested", "image_options",
}
MEASURED_TASK_KEYS = {"quality", "wall_s", "context_tokens", "thinking"}
ENGINE_VALUES = {"llama.cpp", "vllm", "sglang", "strata"}
# These print no host-buffer figure. See may_omit_ram_gb_extra.
NO_HOST_BUFFER_ENGINES = {"vllm", "sglang"}
CHECKPOINT_FORMATS = {"gguf", "gptq", "awq", "safetensors", "strata"}
CHECKPOINT_REQUIRED_KEYS = {"format", "weight_quant", "activation_quant"}
CHECKPOINT_KEYS = CHECKPOINT_REQUIRED_KEYS | {"evidence"}
ACTIVATION_QUANT_VALUES = {"none", "fp16", "bf16", "int8", "int4"}
KERNEL_PATH_VALUES = {"gpu", "cpu-like", "untested"}
KERNEL_XMX_VALUES = {"used", "unavailable", "untested"}
KERNEL_KEYS = {"path", "xmx", "evidence"}
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_HEX_RE = re.compile(r"^[0-9a-f]{7,40}$")
SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
RECIPE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ARTIFACT_REQUIRED_KEYS = {"repo", "revision", "licence", "files"}
ARTIFACT_KEYS = ARTIFACT_REQUIRED_KEYS | {"tokenizer", "prepare"}
ARTIFACT_FILE_REQUIRED_KEYS = {"path", "bytes", "sha256"}
ARTIFACT_FILE_KEYS = ARTIFACT_FILE_REQUIRED_KEYS | {"local_path"}
ARTIFACT_TOKENIZER_KEYS = {"repo", "revision", "files"}
ARTIFACT_PREPARE_KEYS = {"recipe", "inputs", "outputs"}
ENGINE_TESTED_REQUIRED_KEYS = {"recipe", "build"}
ENGINE_TESTED_KEYS = ENGINE_TESTED_REQUIRED_KEYS | {"commit", "base_digest"}

MODE_LABEL = {
    "display": "Display-safe (`A770B_CARD_MODE=display`, the default)",
    "inference": "Pure-inference (`A770B_CARD_MODE=inference`, a card that draws no desktop)",
}


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_pos_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _fmt_sampling_num(v) -> str:
    """Minimal float text for a sampling number: 0.6, not 0.6000000000000001; 1.0, not 1."""
    return repr(float(v))


def sh_single_quote(s: str) -> str:
    """Quote `s` for a POSIX shell using single quotes, escaping any single quote it holds."""
    return "'" + s.replace("'", "'\\''") + "'"


def _env_default(name: str, value) -> None:
    """Print one default: it applies when `name` is unset or empty, and the value reaches the shell literally."""
    print('[ -n "${%s:-}" ] || %s=%s' % (name, name, sh_single_quote(str(value))))


def _shell_unsafe_text(value) -> bool:
    """True when any string inside `value` holds a NUL or an unpaired surrogate. No shell variable can hold either."""
    if isinstance(value, str):
        return any(c == "\0" or "\ud800" <= c <= "\udfff" for c in value)
    if isinstance(value, dict):
        return any(_shell_unsafe_text(v) for pair in value.items() for v in pair)
    if isinstance(value, list):
        return any(_shell_unsafe_text(v) for v in value)
    return False


def _check_parser_field(errors, name, prof, key, allowed, wrong_backend):
    """Refuse a parser that is empty, malformed, or the word auto.

    auto matches ^[a-z0-9_]+$, so the pattern alone would accept it. The launch
    log that names a parser does not turn that parser on.
    """
    if key in prof:
        val = prof[key]
        if not isinstance(val, str) or not TOOL_PARSER_RE.match(val):
            errors.append(f"{name}: {key} must match ^[a-z0-9_]+$")
            return
        if val == "auto":
            errors.append(f"{name}: {key} must not be auto")
        if prof.get("backend") not in allowed:
            errors.append(f"{name}: {wrong_backend}")
    elif prof.get("backend") == "sglang":
        errors.append(f"{name}: {key} is required when backend is sglang")


def _reasoning_switch(prof) -> str:
    """thinking.mode when it is a string, else reasoning, else off."""
    thinking = prof.get("thinking")
    if isinstance(thinking, dict) and isinstance(thinking.get("mode"), str):
        return thinking["mode"]
    reasoning = prof.get("reasoning")
    if isinstance(reasoning, str):
        return reasoning
    return "off"


def _measurement_engine(prof: dict) -> str:
    """Which contract row a profile's extra is checked against.

    An engine already in the table wins. vulkan and sycl are llama.cpp.
    A backend that names an engine (vllm, sglang, strata) is that engine.
    Anything else is llama.cpp, which is what an omitted engine has always been.
    """
    engine = prof.get("engine")
    backend = prof.get("backend")
    if engine in profiling_contract.TABLE:
        return engine
    if backend in ("vulkan", "sycl"):
        return "llama.cpp"
    if backend in profiling_contract.TABLE:
        return backend
    return "llama.cpp"


def may_omit_ram_gb_extra(engine, backend) -> bool:
    """Only when the engine is also the backend. A vulkan or sycl backend is llama.cpp, whatever engine says."""
    return isinstance(engine, str) and engine in NO_HOST_BUFFER_ENGINES and backend == engine


def _is_safe_relpath(val: object) -> bool:
    """Return True when val is a non-empty relative POSIX path without traversal.

    Rejects control characters (including NUL), backslashes, leading slashes, and
    empty, whitespace-only, '.', or '..' segments so declared paths cannot escape
    the model or staging root.
    """
    if not isinstance(val, str) or not val or not val.strip():
        return False
    if any(ord(ch) < 32 for ch in val) or "\\" in val or val.startswith("/"):
        return False
    parts = val.split("/")
    return not any(not part.strip() or part in (".", "..") for part in parts)


def _is_valid_repo(val: object) -> bool:
    """Return True when val is a two-segment org/repo id with no whitespace or control chars."""
    if not isinstance(val, str) or not _is_safe_relpath(val):
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in val):
        return False
    parts = val.split("/")
    return len(parts) == 2 and all(bool(part) for part in parts)


def _validate_artifact_files(
    errors: list[str], where: str, files: object, allow_local_path: bool
) -> None:
    """Validate an artifact or tokenizer file manifest list."""
    if not isinstance(files, list) or not files:
        errors.append(f"{where} must be a non-empty list")
        return
    allowed = ARTIFACT_FILE_KEYS if allow_local_path else ARTIFACT_FILE_REQUIRED_KEYS
    seen_paths: set[str] = set()
    for idx, item in enumerate(files):
        entry = f"{where}[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{entry} must be an object")
            continue
        for kk in item.keys():
            if kk not in allowed:
                errors.append(f"{entry}: unknown key {kk}")
        for kk in ARTIFACT_FILE_REQUIRED_KEYS:
            if kk not in item:
                errors.append(f"{entry}: missing key {kk}")
        if "path" in item:
            path_val = item["path"]
            if not _is_safe_relpath(path_val):
                errors.append(f"{entry}.path must be a safe relative path")
            elif path_val in seen_paths:
                errors.append(f"{entry}.path duplicates an earlier entry")
            else:
                seen_paths.add(path_val)
        if (
            allow_local_path
            and "local_path" in item
            and not _is_safe_relpath(item["local_path"])
        ):
            errors.append(f"{entry}.local_path must be a safe relative path")
        if "bytes" in item and not _is_pos_int(item["bytes"]):
            errors.append(f"{entry}.bytes must be a positive int")
        if "sha256" in item:
            digest = item["sha256"]
            if not isinstance(digest, str) or not HEX64_RE.fullmatch(digest):
                errors.append(f"{entry}.sha256 must be 64 lowercase hex chars")


def _validate_artifact(errors: list[str], name: str, prof: dict) -> None:
    """Validate optional row.artifact shape without hitting disk or network."""
    if "artifact" not in prof:
        return
    artifact = prof["artifact"]
    where = f"{name}: artifact"
    if not isinstance(artifact, dict):
        errors.append(f"{where} must be an object")
        return
    for kk in artifact.keys():
        if kk not in ARTIFACT_KEYS:
            errors.append(f"{where}: unknown key {kk}")
    for kk in ARTIFACT_REQUIRED_KEYS:
        if kk not in artifact:
            errors.append(f"{where}: missing key {kk}")
    if "repo" in artifact and not _is_valid_repo(artifact["repo"]):
        errors.append(f"{where}.repo must be a non-empty org/repo without leading / or ..")
    if "revision" in artifact:
        rev = artifact["revision"]
        if not isinstance(rev, str) or not HEX40_RE.fullmatch(rev):
            errors.append(f"{where}.revision must be 40 lowercase hex chars")
    if "licence" in artifact:
        lic = artifact["licence"]
        if not isinstance(lic, str) or not lic.strip():
            errors.append(f"{where}.licence must be a non-empty string")
    if "files" in artifact:
        _validate_artifact_files(
            errors, f"{where}.files", artifact["files"], allow_local_path=True
        )
    if "tokenizer" in artifact:
        tok = artifact["tokenizer"]
        t_where = f"{where}.tokenizer"
        if not isinstance(tok, dict):
            errors.append(f"{t_where} must be an object")
        else:
            for kk in tok.keys():
                if kk not in ARTIFACT_TOKENIZER_KEYS:
                    errors.append(f"{t_where}: unknown key {kk}")
            for kk in ARTIFACT_TOKENIZER_KEYS:
                if kk not in tok:
                    errors.append(f"{t_where}: missing key {kk}")
            if "repo" in tok and not _is_valid_repo(tok["repo"]):
                errors.append(
                    f"{t_where}.repo must be a non-empty org/repo without leading / or .."
                )
            if "revision" in tok:
                t_rev = tok["revision"]
                if not isinstance(t_rev, str) or not HEX40_RE.fullmatch(t_rev):
                    errors.append(
                        f"{t_where}.revision must be 40 lowercase hex chars"
                    )
            if "files" in tok:
                _validate_artifact_files(
                    errors, f"{t_where}.files", tok["files"], allow_local_path=False
                )
    if "prepare" in artifact:
        prep = artifact["prepare"]
        p_where = f"{where}.prepare"
        if not isinstance(prep, dict):
            errors.append(f"{p_where} must be an object")
        else:
            for kk in prep.keys():
                if kk not in ARTIFACT_PREPARE_KEYS:
                    errors.append(f"{p_where}: unknown key {kk}")
            for kk in ARTIFACT_PREPARE_KEYS:
                if kk not in prep:
                    errors.append(f"{p_where}: missing key {kk}")
            if "recipe" in prep:
                rec = prep["recipe"]
                if not isinstance(rec, str) or not rec.strip():
                    errors.append(f"{p_where}.recipe must be a non-empty string")
            if "inputs" in prep:
                # Inputs may be upstream repository names as well as file paths, so check only non-empty strings.
                ins = prep["inputs"]
                if (
                    not isinstance(ins, list)
                    or not ins
                    or any(not isinstance(item, str) or not item.strip() for item in ins)
                ):
                    errors.append(
                        f"{p_where}.inputs must be a non-empty list of non-empty strings"
                    )
            if "outputs" in prep:
                outs = prep["outputs"]
                if (
                    not isinstance(outs, list)
                    or not outs
                    or any(not _is_safe_relpath(item) for item in outs)
                ):
                    errors.append(
                        f"{p_where}.outputs must be a non-empty list of safe relative paths"
                    )


def _known_engine_recipes() -> tuple[dict[str, dict] | None, str | None]:
    """Load `config/engines.json` recipes from `A770B_ENGINES_FILE` or `PROJECT_ROOT`."""
    env_catalog = "" if _ROOT_OVERRIDDEN else os.environ.get("A770B_ENGINES_FILE", "")
    if env_catalog and ENGINES_FILE == PROJECT_ROOT / "config" / "engines.json":
        catalog_path = (
            engine_state.engines_file_path(project_root=PROJECT_ROOT)
            if engine_state is not None
            else Path(env_catalog)
        )
    else:
        catalog_path = ENGINES_FILE
        if not catalog_path.exists():
            return None, None
    if engine_state is None:
        return None, f"cannot validate against {catalog_path}: harness/engine_state.py is missing"
    try:
        doc = engine_state.load_engines(catalog_path)
    except engine_state.EngineCatalogError as exc:
        return None, str(exc)
    return doc["recipes"], None


def _validate_engine_tested(
    errors: list[str],
    name: str,
    prof: dict,
    *,
    recipes: dict[str, dict] | None = None,
) -> None:
    """Validate optional row.engine_tested shape and cross-check catalog recipe."""
    if "engine_tested" not in prof:
        return
    tested = prof["engine_tested"]
    where = f"{name}: engine_tested"
    if not isinstance(tested, dict):
        errors.append(f"{where} must be an object")
        return
    for kk in tested.keys():
        if kk not in ENGINE_TESTED_KEYS:
            errors.append(f"{where}: unknown key {kk}")
    for kk in ENGINE_TESTED_REQUIRED_KEYS:
        if kk not in tested:
            errors.append(f"{where}: missing key {kk}")
    if "recipe" in tested:
        rec = tested["recipe"]
        if not isinstance(rec, str) or not RECIPE_NAME_RE.fullmatch(rec):
            errors.append(f"{where}.recipe must match ^[a-z0-9][a-z0-9-]*$")
        elif recipes is not None:
            if rec not in recipes:
                errors.append(f"{where}.recipe {rec!r} is not in config/engines.json")
            else:
                row_engine = prof.get("engine")
                if isinstance(row_engine, str) and row_engine and row_engine != recipes[rec]["engine"]:
                    errors.append(
                        f"{where}.recipe {rec!r} uses engine {recipes[rec]['engine']!r}, "
                        f"not row engine {row_engine!r}"
                    )
                row_backend = prof.get("backend")
                if isinstance(row_backend, str) and row_backend and row_backend != recipes[rec]["backend"]:
                    errors.append(
                        f"{where}.recipe {rec!r} uses backend {recipes[rec]['backend']!r}, "
                        f"not row backend {row_backend!r}"
                    )
    if "build" in tested:
        bld = tested["build"]
        if not isinstance(bld, str) or not bld.strip():
            errors.append(f"{where}.build must be a non-empty string")
    if "commit" in tested:
        cmt = tested["commit"]
        if not isinstance(cmt, str) or not COMMIT_HEX_RE.fullmatch(cmt):
            errors.append(f"{where}.commit must be 7-40 lowercase hex chars")
    if "base_digest" in tested:
        dig = tested["base_digest"]
        if not isinstance(dig, str) or not SHA256_DIGEST_RE.fullmatch(dig):
            errors.append(f"{where}.base_digest must match ^sha256:[0-9a-f]{{64}}$")


def _validate_image_options(errors: list[str], name: str, prof: dict) -> None:
    """Validate optional row.image_options allowlisted env overrides and unsets."""
    if "image_options" not in prof:
        return
    for err in compose_override.image_options_errors(prof["image_options"]):
        errors.append(f"{name}: {err}")


def validate(data, *, engines_recipes: dict[str, dict] | None = None) -> list[str]:
    """Return a list of problem strings (without the `profiles: ` prefix), empty if valid."""
    errors: list[str] = []
    if engines_recipes is not None:
        recipes = engines_recipes
    else:
        recipes, cat_err = _known_engine_recipes()
        if cat_err:
            errors.append(cat_err)

    if not isinstance(data, dict):
        return errors + ["not a JSON object"]

    for k in data.keys():
        if k not in {"schema", "default", "notes", "profiles", "mode", "card"}:
            errors.append(f"unknown key {k}")

    if data.get("schema") != 1:
        errors.append("schema: must be 1")

    if "mode" in data and data["mode"] not in MODE_VALUES:
        errors.append("mode: must be display or inference")

    if "card" in data and (not isinstance(data["card"], str) or not NAME_RE.match(data["card"])):
        errors.append("card: must match ^[a-z][a-z0-9-]*$")

    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        errors.append("profiles: must be a non-empty object")
        profiles = {}

    default = data.get("default")
    if default is not None and (not isinstance(default, str) or default not in profiles):
        errors.append(f"default: no such profile {default!r}")

    for name, prof in profiles.items():
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            errors.append(f"{name}: invalid name")
        if not isinstance(prof, dict):
            errors.append(f"{name}: must be an object")
            continue

        for k in prof.keys():
            if k not in PROFILE_KEYS:
                errors.append(f"{name}: unknown key {k}")
        optional = OPTIONAL_KEYS | {"flash_attention"} if prof.get("engine") == "strata" else OPTIONAL_KEYS
        if may_omit_ram_gb_extra(prof.get("engine"), prof.get("backend")):
            optional = optional | {"ram_gb_extra"}
        for k in PROFILE_KEYS:
            if k not in optional and k not in prof:
                errors.append(f"{name}: missing key {k}")

        # The task and its evidence are required for a row measured on the KIT instrument, and optional for a
        # legacy `seat:` row: the display registry predates the task axis and stays on the sibling instrument, so
        # it is not forced to invent a task it never measured. (Task-fit profiles are kit-instrument rows.)
        _inst = prof.get("instrument")
        if isinstance(_inst, str) and _inst and not _inst.startswith("seat:"):
            for _k in ("task", "evidence"):
                if _k not in prof:
                    errors.append(f"{name}: missing key {_k} (required on a kit instrument)")

        for k, v in prof.items():
            if _shell_unsafe_text(v):
                errors.append(f"{name}: {k} holds a NUL character or an unpaired surrogate")

        for k in STRING_KEYS:
            if k in prof and not isinstance(prof[k], str):
                errors.append(f"{name}: {k} must be a string")

        task = prof.get("task")
        if isinstance(task, str) and task not in TASK_VALUES:
            errors.append(
                f"{name}: task {task!r} is not one of: {', '.join(sorted(TASK_VALUES))}"
            )
        if isinstance(prof.get("evidence"), str) and not prof["evidence"].strip():
            errors.append(f"{name}: evidence must be a non-empty string")

        if isinstance(prof.get("model"), str) and "/" in prof["model"]:
            errors.append(f"{name}: model must be a bare file name")

        for k in INT_KEYS:
            if k in prof and not _is_pos_int(prof[k]):
                errors.append(f"{name}: {k} must be a positive int")

        if _is_pos_int(prof.get("ctx")) and _is_pos_int(prof.get("useful_ctx")):
            if prof["useful_ctx"] > prof["ctx"]:
                errors.append(f"{name}: useful_ctx must be <= ctx")

        rule = prof.get("useful_ctx_rule")
        if "useful_ctx_rule" in prof and rule != profiling_contract.RULE_NAME:
            errors.append(
                f"{name}: useful_ctx_rule must be {profiling_contract.RULE_NAME}"
            )

        if "vram_gib_after_load" in prof:
            v = prof["vram_gib_after_load"]
            if not _is_number(v) or v <= 0:
                errors.append(f"{name}: vram_gib_after_load must be a positive number")

        if "ram_gb_extra" in prof:
            v = prof["ram_gb_extra"]
            if not _is_number(v) or v < 0:
                errors.append(f"{name}: ram_gb_extra must be a non-negative number")

        if "params_b" in prof:
            pb = prof["params_b"]
            if not isinstance(pb, dict) or set(pb.keys()) != {"total", "active"}:
                errors.append(f"{name}: params_b must be an object with total and active")
            else:
                total, active = pb.get("total"), pb.get("active")
                if not _is_number(total) or total <= 0:
                    errors.append(f"{name}: params_b.total must be a positive number")
                if not _is_number(active) or active <= 0:
                    errors.append(f"{name}: params_b.active must be a positive number")
                if _is_number(total) and _is_number(active) and active > total:
                    errors.append(f"{name}: params_b.active must be <= total")

        if "category" in prof and isinstance(prof["category"], str) and prof["category"] not in CATEGORY_VALUES:
            errors.append(f"{name}: category must be dense or moe")

        if "weight_class" in prof and isinstance(prof["weight_class"], str) and not WEIGHT_CLASS_RE.match(prof["weight_class"]):
            errors.append(f"{name}: weight_class must look like 9b, 35b-a3b or 8b-e4b")

        if "card" in prof and isinstance(prof["card"], str) and not NAME_RE.match(prof["card"]):
            errors.append(f"{name}: card must match ^[a-z][a-z0-9-]*$")

        if "backend" in prof and isinstance(prof["backend"], str) and not NAME_RE.match(prof["backend"]):
            errors.append(f"{name}: backend must match ^[a-z][a-z0-9-]*$")

        if "mode" in prof and isinstance(prof["mode"], str):
            if prof["mode"] not in MODE_VALUES:
                errors.append(f"{name}: mode must be display or inference")
            elif "mode" in data and data["mode"] in MODE_VALUES and prof["mode"] != data["mode"]:
                errors.append(
                    f"{name}: mode {prof['mode']!r} disagrees with file mode {data['mode']!r}"
                )

        if "placement" in prof:
            v = prof["placement"]
            if not isinstance(v, str) or v not in PLACEMENT_VALUES:
                errors.append(f"{name}: placement must be host, container or remote")

        if "operator_override" in prof and not isinstance(prof["operator_override"], bool):
            errors.append(f"{name}: operator_override must be true or false")

        for field in ("kv", "kv_v"):
            if field not in prof or not isinstance(prof[field], str):
                continue
            if prof[field] not in KV_VALUES:
                errors.append(f"{name}: {field} must be one of {KV_LIST}")
            elif prof[field] == "bf16" and prof.get("backend") != "vllm":
                errors.append(f"{name}: {field} bf16 is only recorded when backend is vllm")
            elif prof[field] == "fp8_e4m3" and prof.get("backend") != "sglang":
                errors.append(f"{name}: {field} fp8_e4m3 is only recorded when backend is sglang")
            elif prof[field] == "int8" and prof.get("engine") != "strata":
                errors.append(f"{name}: {field} int8 is only recorded for the Strata engine")

        extra = prof.get("extra")
        if isinstance(extra, str) and extra.strip():
            refused = profiling_contract.refusal(_measurement_engine(prof), extra.split())
            if refused:
                errors.append(f"{name}: {refused}")
            if _measurement_engine(prof) == "strata":
                errors.append(f"{name}: Strata engine flags belong in the prepared config")
        if prof.get("backend") == "sglang" and isinstance(extra, str):
            served_kv = re.search(r"(?:^|\s)--kv-cache-dtype(?:=|\s+)(\S+)", extra)
            if served_kv and prof.get("kv") != served_kv.group(1):
                errors.append(
                    f"{name}: kv {prof.get('kv')!r} disagrees with --kv-cache-dtype {served_kv.group(1)}"
                )

        for k in ("flash_attention", "reasoning"):
            if k in prof and isinstance(prof[k], str) and prof[k] not in ON_OFF_VALUES:
                errors.append(f"{name}: {k} must be on or off")

        if "speed" in prof:
            speed = prof["speed"]
            speed_allowed = {"decode_tps", "prefill_tps", "far_end", "bench", "delivered", "absorb_s"}
            if not isinstance(speed, dict) or not {"decode_tps", "prefill_tps"} <= set(speed.keys()) or set(speed.keys()) - speed_allowed:
                errors.append(f"{name}: speed must be an object with decode_tps and prefill_tps")
            else:
                for sk in ("decode_tps", "prefill_tps"):
                    sv = speed.get(sk)
                    if not isinstance(sv, dict) or set(sv.keys()) != SPEED_KEYS:
                        errors.append(f"{name}: speed.{sk} must have keys 8k, 32k, 64k, 100k")
                    else:
                        for kk, vv in sv.items():
                            if vv is not None and not _is_number(vv):
                                errors.append(f"{name}: speed.{sk}.{kk} must be a number or null")

                if "far_end" in speed:
                    far_end = speed["far_end"]
                    if not isinstance(far_end, dict) or set(far_end.keys()) != FAR_END_KEYS:
                        errors.append(f"{name}: speed.far_end must be an object with tokens, decode_tps, prefill_tps, ttft_s")
                    else:
                        if not _is_pos_int(far_end["tokens"]):
                            errors.append(f"{name}: speed.far_end.tokens must be a positive int")
                        for kk in ("decode_tps", "prefill_tps", "ttft_s"):
                            vv = far_end[kk]
                            if not _is_number(vv) or vv <= 0:
                                errors.append(f"{name}: speed.far_end.{kk} must be a positive number")

                if "bench" in speed:
                    bench = speed["bench"]
                    if not isinstance(bench, dict) or set(bench.keys()) != BENCH_KEYS:
                        errors.append(f"{name}: speed.bench must be an object with tool, prompt, gen, flags, at_depth, source")
                    else:
                        for kk in ("tool", "flags", "source"):
                            vv = bench.get(kk)
                            if not isinstance(vv, str) or not vv:
                                errors.append(f"{name}: speed.bench.{kk} must be a non-empty string")
                        for kk in ("prompt", "gen"):
                            if not _is_pos_int(bench.get(kk)):
                                errors.append(f"{name}: speed.bench.{kk} must be a positive int")
                        at_depth = bench.get("at_depth")
                        if not isinstance(at_depth, dict) or not at_depth:
                            errors.append(f"{name}: speed.bench.at_depth must be a non-empty object")
                        else:
                            for dk, dv in at_depth.items():
                                if not isinstance(dk, str) or not dk.isdigit():
                                    errors.append(f"{name}: speed.bench.at_depth: key {dk!r} must be a digit string")
                                if not isinstance(dv, dict) or set(dv.keys()) != BENCH_AT_DEPTH_VALUE_KEYS:
                                    errors.append(f"{name}: speed.bench.at_depth.{dk} must be an object with pp, tg")
                                else:
                                    for vk in BENCH_AT_DEPTH_VALUE_KEYS:
                                        vv = dv[vk]
                                        if vv is not None and not _is_number(vv):
                                            errors.append(f"{name}: speed.bench.at_depth.{dk}.{vk} must be a number or null")

                if "absorb_s" in speed:
                    absorb = speed["absorb_s"]
                    if not isinstance(absorb, dict) or set(absorb.keys()) != {"8k", "far_end"}:
                        errors.append(f"{name}: speed.absorb_s must be an object with 8k and far_end")
                    else:
                        for kk in ("8k", "far_end"):
                            vv = absorb[kk]
                            if vv is not None and (not _is_number(vv) or vv < 0):
                                errors.append(
                                    f"{name}: speed.absorb_s.{kk} must be a number of at least 0, or null"
                                )

                if "delivered" in speed:
                    delivered = speed["delivered"]
                    if delivered is None:
                        pass
                    elif not isinstance(delivered, dict) or set(delivered.keys()) != DELIVERED_KEYS:
                        errors.append(f"{name}: speed.delivered must be an object with prefill_tps, decode_tps, source")
                    else:
                        for kk in ("prefill_tps", "decode_tps"):
                            vv = delivered.get(kk)
                            if not _is_number(vv) or vv <= 0:
                                errors.append(f"{name}: speed.delivered.{kk} must be a positive number")
                        src = delivered.get("source")
                        if not isinstance(src, str) or not src:
                            errors.append(f"{name}: speed.delivered.source must be a non-empty string")

        if "capability" in prof:
            cap = prof["capability"]
            if not isinstance(cap, dict):
                errors.append(f"{name}: capability must be an object")
            else:
                for kk, vv in cap.items():
                    if not _is_number(vv):
                        errors.append(f"{name}: capability.{kk} must be a number")

        if "instrument" in prof:
            v = prof["instrument"]
            if not isinstance(v, str) or not v:
                errors.append(f"{name}: instrument must be a non-empty string")

        if "fit" in prof:
            fit = prof["fit"]
            if not isinstance(fit, dict):
                errors.append(f"{name}: fit must be an object")
            else:
                for kk in fit.keys():
                    if kk not in FIT_KEYS:
                        errors.append(f"{name}: fit: unknown key {kk}")
                for kk in FIT_KEYS:
                    if kk in fit:
                        vv = fit[kk]
                        if not isinstance(vv, str) or not vv:
                            errors.append(f"{name}: fit.{kk} must be a non-empty string")

        if "measured_tasks" in prof:
            measured = prof["measured_tasks"]
            if not isinstance(measured, dict):
                errors.append(f"{name}: measured_tasks must be an object")
            else:
                for tid, entry in measured.items():
                    where = f"{name}: measured_tasks.{tid}"
                    if not isinstance(tid, str) or not tid:
                        errors.append(f"{name}: measured_tasks: task id must be a non-empty string")
                        continue
                    if not isinstance(entry, dict):
                        errors.append(f"{where} must be an object")
                        continue
                    for kk in entry.keys():
                        if kk not in MEASURED_TASK_KEYS:
                            errors.append(f"{where}: unknown key {kk}")
                    for kk in MEASURED_TASK_KEYS:
                        if kk not in entry:
                            errors.append(f"{where}: missing key {kk}")
                    if "quality" in entry and entry["quality"] not in ("pass", "fail"):
                        errors.append(f"{where}: quality must be pass or fail")
                    if "wall_s" in entry and not _is_pos_int(entry["wall_s"]):
                        errors.append(f"{where}: wall_s must be a positive int")
                    if "context_tokens" in entry:
                        ct = entry["context_tokens"]
                        if ct is not None and not _is_pos_int(ct):
                            errors.append(f"{where}: context_tokens must be a positive int or null")
                    if "thinking" in entry and entry["thinking"] not in ("on", "off"):
                        errors.append(f"{where}: thinking must be on or off")

        if "requests" in prof:
            req = prof["requests"]
            if not isinstance(req, dict):
                errors.append(f"{name}: requests must be an object")
            else:
                for kk in req.keys():
                    if kk not in REQUEST_KEYS:
                        errors.append(f"{name}: requests: unknown key {kk}")
                for kk in REQUEST_KEYS:
                    if kk not in req:
                        errors.append(f"{name}: requests: missing key {kk}")
                if set(req.keys()) == REQUEST_KEYS:
                    for kk in ("max_prompt_tokens", "max_completion_tokens"):
                        vv = req[kk]
                        if vv is not None and not _is_pos_int(vv):
                            errors.append(f"{name}: requests.{kk} must be a positive int or null")
                    stops = req["length_stops"]
                    if stops is not None and not (_is_int(stops) and stops >= 0):
                        errors.append(f"{name}: requests.length_stops must be an int of at least 0, or null")
                    for kk in ("prefill_tps", "decode_tps"):
                        vv = req[kk]
                        if vv is not None and (not _is_number(vv) or vv <= 0):
                            errors.append(f"{name}: requests.{kk} must be a positive number or null")
                    src = req["source"]
                    if not isinstance(src, str) or not src or "/" in src:
                        errors.append(f"{name}: requests.source must be a non-empty string with no slash")

        if "profiling" in prof:
            profiling = prof["profiling"]
            where = f"{name}: profiling"
            allowed = {"contract", "engine", "flags", "confirmed"}
            if not isinstance(profiling, dict):
                errors.append(f"{where} must be an object")
            else:
                for kk in profiling.keys():
                    if kk not in allowed:
                        errors.append(f"{where}: unknown key {kk}")
                for kk in allowed:
                    if kk not in profiling:
                        errors.append(f"{where}: missing key {kk}")
                # A missing key is already one error. The type check is the second
                # report only when the key is present and wrong.
                if "contract" in profiling and not _is_pos_int(profiling["contract"]):
                    errors.append(f"{where}.contract must be a positive int")
                if "engine" in profiling:
                    if profiling["engine"] not in ENGINE_VALUES:
                        errors.append(f"{where}.engine must be one of {sorted(ENGINE_VALUES)}")
                    elif profiling["engine"] != _measurement_engine(prof):
                        errors.append(
                            f"{where}.engine {profiling['engine']!r} is not this row's "
                            f"measurement engine {_measurement_engine(prof)!r}"
                        )
                if "flags" in profiling:
                    flags = profiling["flags"]
                    if not isinstance(flags, list) or any(not isinstance(item, str) for item in flags):
                        errors.append(f"{where}.flags must be a list of strings")
                if "confirmed" in profiling:
                    confirmed = profiling["confirmed"]
                    if not isinstance(confirmed, dict):
                        errors.append(f"{where}.confirmed must be an object")
                    else:
                        for ck, cv in confirmed.items():
                            # 1 == True, so membership would accept a number. Only a real bool counts.
                            if not isinstance(ck, str) or not (isinstance(cv, bool) or cv == "pending"):
                                errors.append(
                                    f"{where}.confirmed.{ck} must be true, false, or pending"
                                )

        if "suite" in prof:
            suite = prof["suite"]
            if not isinstance(suite, dict):
                errors.append(f"{name}: suite must be an object")
            else:
                for kk in suite.keys():
                    if kk not in SUITE_KEYS:
                        errors.append(f"{name}: suite: unknown key {kk}")
                for kk in SUITE_REQUIRED_KEYS:
                    if kk not in suite:
                        errors.append(f"{name}: suite: missing key {kk}")
                for kk in ("briefs", "runs"):
                    if kk in suite and not _is_pos_int(suite[kk]):
                        errors.append(f"{name}: suite.{kk} must be a positive int")
                if "passed" in suite:
                    passed = suite["passed"]
                    if not isinstance(passed, int) or isinstance(passed, bool):
                        errors.append(f"{name}: suite.passed must be between 0 and runs")
                    else:
                        runs = suite.get("runs")
                        if _is_pos_int(runs):
                            if not (0 <= passed <= runs):
                                errors.append(f"{name}: suite.passed must be between 0 and runs")
                        elif passed < 0:
                            errors.append(f"{name}: suite.passed must be between 0 and runs")
                if "timeouts" in suite:
                    # a stage whose outcome is "timeout" (harness/suite_report.py's totals) — a slow model, not a
                    # wrong one; never more than the runs it came from.
                    timeouts = suite["timeouts"]
                    if not isinstance(timeouts, int) or isinstance(timeouts, bool):
                        errors.append(f"{name}: suite.timeouts must be between 0 and runs")
                    else:
                        runs = suite.get("runs")
                        if _is_pos_int(runs):
                            if not (0 <= timeouts <= runs):
                                errors.append(f"{name}: suite.timeouts must be between 0 and runs")
                        elif timeouts < 0:
                            errors.append(f"{name}: suite.timeouts must be between 0 and runs")
                if "mean_wall_s" in suite:
                    v = suite["mean_wall_s"]
                    if not _is_number(v) or v <= 0:
                        errors.append(f"{name}: suite.mean_wall_s must be a positive number")
                if "source" in suite:
                    v = suite["source"]
                    if not isinstance(v, str) or not v:
                        errors.append(f"{name}: suite.source must be a non-empty string")

                if "instrument" in suite:
                    v = suite["instrument"]
                    if not isinstance(v, str) or not v:
                        errors.append(f"{name}: suite.instrument must be a non-empty string")
                    elif isinstance(prof.get("instrument"), str) and prof["instrument"] and v != prof["instrument"]:
                        errors.append(
                            f"{name}: suite.instrument {v!r} differs from the row's instrument "
                            f"{prof['instrument']!r} -- a suite and its row are one instrument"
                        )

                if "stages" in suite:
                    stages = suite["stages"]
                    if not isinstance(stages, list):
                        errors.append(f"{name}: suite.stages must be a list")
                    else:
                        for i, stage in enumerate(stages):
                            if not isinstance(stage, dict):
                                errors.append(f"{name}: suite.stages[{i}] must be an object")
                                continue
                            for kk in stage.keys():
                                if kk not in STAGE_KEYS:
                                    errors.append(f"{name}: suite.stages[{i}]: unknown key {kk}")
                            for kk in STAGE_KEYS:
                                if kk not in stage:
                                    errors.append(f"{name}: suite.stages[{i}]: missing key {kk}")

                            if "id" in stage and (not isinstance(stage["id"], str) or not stage["id"]):
                                errors.append(f"{name}: suite.stages[{i}].id must be a non-empty string")

                            if "working" in stage and not isinstance(stage["working"], bool):
                                errors.append(f"{name}: suite.stages[{i}].working must be a bool")

                            if "counts_toward_pass" in stage and not isinstance(stage["counts_toward_pass"], bool):
                                errors.append(f"{name}: suite.stages[{i}].counts_toward_pass must be a bool")

                            if "conformance" in stage:
                                v = stage["conformance"]
                                if v is not None and not isinstance(v, bool):
                                    errors.append(f"{name}: suite.stages[{i}].conformance must be a bool or null")

                            for lk in ("lines", "budget_lines"):
                                if lk in stage:
                                    v = stage[lk]
                                    if v is not None and not _is_int(v):
                                        errors.append(f"{name}: suite.stages[{i}].{lk} must be an int or null")

                            for sk in ("maintainable", "usable"):
                                if sk in stage:
                                    v = stage[sk]
                                    if v is not None and (isinstance(v, bool) or v not in MAINTAINABLE_USABLE_VALUES):
                                        errors.append(f"{name}: suite.stages[{i}].{sk} must be 0, 3, 5 or null")

                            if "wall_s" in stage and not _is_number(stage["wall_s"]):
                                errors.append(f"{name}: suite.stages[{i}].wall_s must be a number")

                            if "axes" in stage:
                                axes = stage["axes"]
                                if not isinstance(axes, list) or not all(isinstance(a, str) for a in axes):
                                    errors.append(f"{name}: suite.stages[{i}].axes must be a list of strings")

                if "reviewer" in suite:
                    reviewer = suite["reviewer"]
                    if not isinstance(reviewer, dict):
                        errors.append(f"{name}: suite.reviewer must be an object")
                    else:
                        for kk in reviewer.keys():
                            if kk not in REVIEWER_KEYS:
                                errors.append(f"{name}: suite.reviewer: unknown key {kk}")
                        for kk in REVIEWER_KEYS:
                            if kk in reviewer:
                                vv = reviewer[kk]
                                if isinstance(vv, bool) or not isinstance(vv, (str, int)):
                                    errors.append(f"{name}: suite.reviewer.{kk} must be a string or int")

        if "sampling" in prof:
            sampling = prof["sampling"]
            if not isinstance(sampling, dict):
                errors.append(f"{name}: sampling must be an object")
            else:
                for kk in sampling.keys():
                    if kk not in SAMPLING_KEYS:
                        errors.append(f"{name}: sampling: unknown key {kk}")
                for kk in SAMPLING_NUMBER_KEYS:
                    if kk in sampling and not _is_number(sampling[kk]):
                        errors.append(f"{name}: sampling.{kk} must be a number")
                if "mode" in sampling and sampling["mode"] not in SAMPLING_MODE_VALUES:
                    errors.append(f"{name}: sampling.mode must be thinking or instruct")
                source = sampling.get("source")
                if not isinstance(source, str) or not source:
                    errors.append(f"{name}: sampling.source must be a non-empty string")

                if _is_number(sampling.get("temperature")):
                    extra = prof.get("extra")
                    if not isinstance(extra, str) or not TEMP_FLAG_RE.search(extra):
                        errors.append(f"{name}: sampling.temperature is set but extra carries no --temp")

                if _is_number(sampling.get("top_p")):
                    extra = prof.get("extra")
                    if not isinstance(extra, str) or not TOP_P_FLAG_RE.search(extra):
                        errors.append(f"{name}: sampling.top_p is set but extra carries no --top-p")

        if "thinking" in prof:
            thinking = prof["thinking"]
            if not isinstance(thinking, dict):
                errors.append(f"{name}: thinking must be an object")
            else:
                for kk in thinking.keys():
                    if kk not in THINKING_KEYS:
                        errors.append(f"{name}: thinking: unknown key {kk}")

                if "mode" in thinking and thinking["mode"] not in THINKING_MODE_VALUES:
                    errors.append(f"{name}: thinking.mode must be on, off or auto")

                if "effort" in thinking:
                    effort = thinking["effort"]
                    if not isinstance(effort, str) or effort not in THINKING_EFFORT_VALUES:
                        errors.append(f"{name}: thinking.effort must be one of low, medium, high, xhigh, default")

                if "budget" in thinking:
                    budget = thinking["budget"]
                    if not _is_int(budget) or budget < -1:
                        errors.append(f"{name}: thinking.budget must be -1, 0 or a positive int")

                if "budget_message" in thinking:
                    budget_message = thinking["budget_message"]
                    if not isinstance(budget_message, str) or not budget_message:
                        errors.append(f"{name}: thinking.budget_message must be a non-empty string")

                if "preserve" in thinking and not isinstance(thinking["preserve"], bool):
                    errors.append(f"{name}: thinking.preserve must be a bool")

                if "source" in thinking:
                    source = thinking["source"]
                    if not isinstance(source, str) or not source:
                        errors.append(f"{name}: thinking.source must be a non-empty string")

                mode = thinking.get("mode")
                reasoning = prof.get("reasoning")
                if (
                    isinstance(mode, str) and mode in ON_OFF_VALUES
                    and isinstance(reasoning, str) and reasoning in ON_OFF_VALUES
                    and mode != reasoning
                ):
                    errors.append(f"{name}: thinking.mode {mode!r} contradicts reasoning {reasoning!r}")

        if "engine" in prof and isinstance(prof["engine"], str) and prof["engine"] not in ENGINE_VALUES:
            errors.append(f"{name}: engine must be llama.cpp, vllm, sglang, or strata")
        if (prof.get("engine") == "strata") != (prof.get("backend") == "strata"):
            errors.append(f"{name}: managed Strata requires engine and backend both strata")

        # auto matches ^[a-z0-9_]+$, so it is refused by name. The launch log that
        # names a parser does not turn that parser on.
        _check_parser_field(
            errors, name, prof, "tool_parser", {"vllm", "sglang"},
            "tool_parser is only meaningful when backend is vllm or sglang "
            f"(this row's backend is {prof.get('backend')!r}) -- llama.cpp parses "
            "tools from its own chat template",
        )
        _check_parser_field(
            errors, name, prof, "reasoning_parser", {"sglang", "vllm"},
            "reasoning_parser is only meaningful when backend is vllm or sglang "
            f"(this row's backend is {prof.get('backend')!r})",
        )
        # vLLM has on and off only. auto is a llama.cpp and SGLang mode.
        if prof.get("backend") == "vllm":
            switch = _reasoning_switch(prof)
            if switch == "auto":
                errors.append(f"{name}: thinking.mode auto is refused when backend is vllm")
            elif switch == "off" and "reasoning_parser" in prof:
                errors.append(
                    f"{name}: reasoning_parser is refused when the vLLM reasoning switch is off"
                )
            elif switch == "on" and "reasoning_parser" not in prof:
                errors.append(
                    f"{name}: reasoning_parser is required when the vLLM reasoning switch is on"
                )

        if "vllm_image" in prof:
            image = prof["vllm_image"]
            if not isinstance(image, str) or not VLLM_IMAGE_RE.fullmatch(image):
                errors.append(
                    f"{name}: vllm_image must be a docker tag of letters, digits, and . _ : / -"
                )
            elif prof.get("backend") != "vllm":
                errors.append(
                    f"{name}: vllm_image is only meaningful when backend is vllm "
                    f"(this row's backend is {prof.get('backend')!r})"
                )

        if "checkpoint" in prof:
            checkpoint = prof["checkpoint"]
            if not isinstance(checkpoint, dict):
                errors.append(f"{name}: checkpoint must be an object")
            else:
                for kk in checkpoint.keys():
                    if kk not in CHECKPOINT_KEYS:
                        errors.append(f"{name}: checkpoint: unknown key {kk}")
                for kk in CHECKPOINT_REQUIRED_KEYS:
                    if kk not in checkpoint:
                        errors.append(f"{name}: checkpoint: missing key {kk}")

                fmt = checkpoint.get("format")
                if "format" in checkpoint and (not isinstance(fmt, str) or fmt not in CHECKPOINT_FORMATS):
                    errors.append(f"{name}: checkpoint.format must be one of gguf, gptq, awq, safetensors, strata")

                wq = checkpoint.get("weight_quant")
                if "weight_quant" in checkpoint and (not isinstance(wq, str) or not wq):
                    errors.append(f"{name}: checkpoint.weight_quant must be a non-empty string")

                aq = checkpoint.get("activation_quant")
                if "activation_quant" in checkpoint and (
                    not isinstance(aq, str) or aq not in ACTIVATION_QUANT_VALUES
                ):
                    errors.append(
                        f"{name}: checkpoint.activation_quant must be one of none, fp16, bf16, int8, int4"
                    )

                if (
                    fmt == "gguf"
                    and isinstance(wq, str)
                    and isinstance(prof.get("quant"), str)
                    and wq != prof["quant"]
                ):
                    errors.append(
                        f"{name}: checkpoint.weight_quant {wq!r} differs from quant {prof['quant']!r}"
                    )

                if "evidence" in checkpoint:
                    ev = checkpoint["evidence"]
                    if not isinstance(ev, str) or not ev.strip():
                        errors.append(f"{name}: checkpoint.evidence must be a non-empty string")

        if "kernel" in prof:
            kernel = prof["kernel"]
            if not isinstance(kernel, dict):
                errors.append(f"{name}: kernel must be an object")
            else:
                for kk in kernel.keys():
                    if kk not in KERNEL_KEYS:
                        errors.append(f"{name}: kernel: unknown key {kk}")
                for kk in KERNEL_KEYS:
                    if kk not in kernel:
                        errors.append(f"{name}: kernel: missing key {kk}")

                path = kernel.get("path")
                if "path" in kernel and (not isinstance(path, str) or path not in KERNEL_PATH_VALUES):
                    errors.append(f"{name}: kernel.path must be gpu, cpu-like or untested")

                xmx = kernel.get("xmx")
                if "xmx" in kernel and (not isinstance(xmx, str) or xmx not in KERNEL_XMX_VALUES):
                    errors.append(f"{name}: kernel.xmx must be used, unavailable or untested")

                evidence = kernel.get("evidence")
                if "evidence" in kernel and (not isinstance(evidence, str) or not evidence.strip()):
                    errors.append(f"{name}: kernel.evidence must be a non-empty string")
                # A speed number is not a kernel. path/xmx leave "untested" only with a log
                # line from this card. vLLM names kernels in its log; llama.cpp often does not.
                claimed = []
                if isinstance(kernel.get("path"), str) and kernel.get("path") != "untested":
                    claimed.append("path")
                if isinstance(kernel.get("xmx"), str) and kernel.get("xmx") != "untested":
                    claimed.append("xmx")
                if claimed and not (isinstance(evidence, str) and evidence.strip()):
                    errors.append(
                        f"{name}: kernel.{' and '.join(claimed)} other than untested needs kernel.evidence, "
                        "a log line from this card, not a speed number"
                    )

        _validate_artifact(errors, name, prof)
        _validate_engine_tested(errors, name, prof, recipes=recipes)
        _validate_image_options(errors, name, prof)

    # Registry-wide rules, over the whole `profiles` dict rather than one profile at a time.
    # One best row per task, card, class, backend, engine, weight quant, activation quant,
    # and ram_gb_extra. A missing or non-numeric ram_gb_extra is "" (same as a missing
    # engine), so two rows that both omit it still collide. Two Q6_K files of one 27B
    # are not the same row when the weight encoding differs. Kit versions of one suite
    # share a registry. Two suite ids do not, and a seat instrument does not sit with a kit instrument.
    category_class_seen: dict[tuple, str] = {}
    first_instrument = None
    first_instrument_owner = None
    for name, prof in profiles.items():
        if not isinstance(prof, dict):
            continue

        task = prof.get("task")
        card = prof.get("card")
        category = prof.get("category")
        weight_class = prof.get("weight_class")
        backend = prof.get("backend")
        if (isinstance(category, str) and isinstance(weight_class, str) and isinstance(backend, str)):
            engine = prof.get("engine") if isinstance(prof.get("engine"), str) else ""
            checkpoint = prof.get("checkpoint") if isinstance(prof.get("checkpoint"), dict) else {}
            weight_quant = checkpoint.get("weight_quant") if isinstance(checkpoint.get("weight_quant"), str) else ""
            activation_quant = checkpoint.get("activation_quant") if isinstance(checkpoint.get("activation_quant"), str) else ""
            ram = prof.get("ram_gb_extra")
            ram_key = ram if _is_number(ram) else ""
            key = (
                task if isinstance(task, str) else None, card, category, weight_class, backend,
                engine, weight_quant, activation_quant, ram_key,
            )
            if key in category_class_seen:
                errors.append(
                    f"{name}: task {task!r} + category {category!r} + weight_class {weight_class!r} + "
                    f"backend {backend!r} on card {card!r} + engine {engine!r} + "
                    f"weight_quant {weight_quant!r} + activation_quant {activation_quant!r} + "
                    f"ram_gb_extra {ram_key!r} "
                    f"duplicates {category_class_seen[key]}'s -- a registry keeps one best row per task "
                    f"per class per backend per card, and per engine, weight quant, activation quant and ram_gb_extra"
                )
            else:
                category_class_seen[key] = name

        instrument = prof.get("instrument")
        if isinstance(instrument, str) and instrument:
            if first_instrument is None:
                first_instrument = instrument
                first_instrument_owner = name
            elif not _registry_instruments_compatible(first_instrument, instrument):
                errors.append(
                    f"{name}: instrument {instrument!r} is not a kit version of the same suite as "
                    f"{first_instrument_owner}'s {first_instrument!r}"
                )

    return errors


def _load(path: Path):
    """Return (data, error). error is None on success, else a problem string."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        return None, f"cannot read {path}: {e}"

    def _pairs_hook(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise _DuplicateKeyError(k)
            out[k] = v
        return out

    try:
        return json.loads(text, object_pairs_hook=_pairs_hook), None
    except _DuplicateKeyError as e:
        return None, f"{path}: duplicate key {e.key!r}"
    except json.JSONDecodeError as e:
        return None, f"{path}: not valid JSON: {e}"


def _known_cards() -> set[str]:
    """Card ids from config/cards.json, plus the local overlay when that read is on.

    An unreadable shipped file still yields no ids. A malformed overlay raises
    CardsError so a check names that file instead of calling the card unknown.
    """
    return cards.known_ids(CARDS_FILE, include_local=READ_LOCAL_CARDS)


def _local_cards_error(paths: list[Path]) -> str | None:
    """The overlay message, once, when a path is a registry file under this root.

    A --file outside the registry skips identity and must not require the overlay.
    """
    root = REGISTRY_DIR.resolve()
    needs = False
    for path in paths:
        try:
            Path(path).resolve().relative_to(root)
        except ValueError:
            continue
        needs = True
        break
    if not needs:
        return None
    try:
        cards.known_ids(CARDS_FILE, include_local=READ_LOCAL_CARDS)
    except cards.CardsError as exc:
        return str(exc)
    return None


def _registry_files() -> list[Path]:
    """Every registry file under config/registry/, sorted by name."""
    return sorted(REGISTRY_DIR.glob("*.json"))


def _registry_identity_errors(data: dict, path: Path) -> list[str]:
    """The per-file identity rules that apply only to a registry file under config/registry/.
    A file passed by --file from anywhere else (tests use temp files) is checked on its keys
    alone, never on its name: its name names a <card>.<mode>.json, its top-level `card` and
    `mode` equal that name, the card exists in config/cards.json, and every row's `card` and
    `mode` equal the file's."""
    try:
        path.resolve().relative_to(REGISTRY_DIR.resolve())
    except ValueError:
        return []

    m = re.fullmatch(r"([a-z][a-z0-9-]*)\.(display|inference)\.json", path.name)
    if not m:
        return [f"file name {path.name!r} must be <card>.<mode>.json"]
    name_card, name_mode = m.group(1), m.group(2)

    errors: list[str] = []
    file_card = data.get("card")
    file_mode = data.get("mode")
    if file_card != name_card:
        errors.append(f"card {file_card!r} disagrees with the file name {name_card!r}")
    if file_mode != name_mode:
        errors.append(f"mode {file_mode!r} disagrees with the file name {name_mode!r}")
    if isinstance(file_card, str) and NAME_RE.match(file_card) and file_card not in _known_cards():
        errors.append(f"card {file_card!r} is not in config/cards.json")

    profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
    for name, prof in profiles.items():
        if not isinstance(prof, dict):
            continue
        if prof.get("card") != file_card:
            errors.append(f"{name}: card {prof.get('card')!r} differs from the file's {file_card!r}")
        if prof.get("mode") != file_mode:
            errors.append(f"{name}: mode {prof.get('mode')!r} differs from the file's {file_mode!r}")
    return errors


def empty_line(card: str, mode: str) -> str:
    """The one line every consumer quotes when the installed card has no registry (or no card is
    set): produced in one place so status, menu, doctor, run --profile and serve all refuse with
    the same words."""
    if card:
        return f"no measured models for card {card} in {mode} mode — climb one with ladder.sh <gguf> --ctx N"
    return "no builder card set (A770B_CARD) — run local-build.sh setup or set A770B_CARD"


def cmd_empty_line(args) -> int:
    print(empty_line(args.card, args.mode))
    return 0


def _file_errors(path: Path) -> tuple[dict | None, list[str]]:
    """Load one registry file and return it with every error `check` would report for it."""
    data, err = _load(path)
    if err is not None:
        return None, [err]
    try:
        identity = _registry_identity_errors(data, path)
    except cards.CardsError as exc:
        # render and any other caller must name the overlay, not traceback.
        return data, [str(exc)]
    return data, validate(data) + identity


def cmd_check(args) -> int:
    files = [Path(args.file)] if args.file else _registry_files()
    if not files:
        print(f"profiles: no registry files under {REGISTRY_DIR}", file=sys.stderr)
        return 2
    overlay = _local_cards_error(files)
    if overlay:
        print(f"profiles: {overlay}", file=sys.stderr)
        return 2
    ok = True
    for path in files:
        data, errors = _file_errors(path)
        if errors:
            for e in errors:
                print(f"profiles: {e}", file=sys.stderr)
            ok = False
    return 0 if ok else 2


def cmd_env(args) -> int:
    if args.file is None:
        print("profiles: env needs --file", file=sys.stderr)
        return 2
    # One read: what is validated here is what is written below.
    path = Path(args.file)
    overlay = _local_cards_error([path])
    if overlay:
        print(f"profiles: {overlay}", file=sys.stderr)
        return 2
    data, errors = _file_errors(path)
    if errors:
        for e in errors:
            print(f"profiles: {e}", file=sys.stderr)
        return 2

    profiles = data["profiles"]
    names = list(profiles.keys())

    _env_default("A770B_PROFILES", " ".join(names))

    for name, prof in profiles.items():
        _env_default(profile_env_name(name, "MODEL"), prof["model"])
        _env_default(profile_env_name(name, "CTX"), prof["ctx"])
        _env_default(profile_env_name(name, "KV"), prof["kv"])
        _env_default(profile_env_name(name, "KV_V"), prof.get("kv_v", prof["kv"]))
        sampling = prof.get("sampling") or {}
        temp = sampling.get("temperature")
        top_p = sampling.get("top_p")
        temp_str = _fmt_sampling_num(temp) if _is_number(temp) else ""
        top_p_str = _fmt_sampling_num(top_p) if _is_number(top_p) else ""
        _env_default(profile_env_name(name, "TEMPERATURE"), temp_str)
        _env_default(profile_env_name(name, "TOP_P"), top_p_str)
        output_tokens = prof.get("output_tokens")
        output_tokens_str = str(output_tokens) if _is_pos_int(output_tokens) else ""
        _env_default(profile_env_name(name, "OUTPUT_TOKENS"), output_tokens_str)
        _env_default(profile_env_name(name, "REASONING"), prof["reasoning"])
        thinking = prof.get("thinking") or {}
        thinking_mode = thinking.get("mode")
        thinking_effort = thinking.get("effort")
        thinking_budget = thinking.get("budget")
        thinking_budget_message = thinking.get("budget_message")
        thinking_preserve = thinking.get("preserve")
        thinking_mode_str = thinking_mode if isinstance(thinking_mode, str) else ""
        thinking_effort_str = thinking_effort if isinstance(thinking_effort, str) else ""
        thinking_budget_str = str(thinking_budget) if _is_int(thinking_budget) else ""
        thinking_preserve_str = "" if not isinstance(thinking_preserve, bool) else ("true" if thinking_preserve else "false")
        _env_default(profile_env_name(name, "THINKING_MODE"), thinking_mode_str)
        _env_default(profile_env_name(name, "THINKING_EFFORT"), thinking_effort_str)
        _env_default(profile_env_name(name, "THINKING_BUDGET"), thinking_budget_str)
        _env_default(profile_env_name(name, "THINKING_BUDGET_MESSAGE"), thinking_budget_message if isinstance(thinking_budget_message, str) else "")
        _env_default(profile_env_name(name, "THINKING_PRESERVE"), thinking_preserve_str)
        _env_default(profile_env_name(name, "TIMEOUT"), prof["timeout_s"])
        _env_default(profile_env_name(name, "EXTRA"), prof["extra"])
        _env_default(profile_env_name(name, "CARD"), prof["card"])
        _env_default(profile_env_name(name, "BACKEND"), prof["backend"])
        engine = prof.get("engine")
        engine_str = engine if isinstance(engine, str) else ""
        _env_default(profile_env_name(name, "ENGINE"), engine_str)
        tool_parser = prof.get("tool_parser")
        tool_parser_str = tool_parser if isinstance(tool_parser, str) else ""
        _env_default(profile_env_name(name, "TOOL_PARSER"), tool_parser_str)
        reasoning_parser = prof.get("reasoning_parser")
        reasoning_parser_str = reasoning_parser if isinstance(reasoning_parser, str) else ""
        _env_default(profile_env_name(name, "REASONING_PARSER"), reasoning_parser_str)
        vllm_image = prof.get("vllm_image")
        vllm_image_str = vllm_image if isinstance(vllm_image, str) else ""
        _env_default(profile_env_name(name, "VLLM_IMAGE"), vllm_image_str)
        tested = prof.get("engine_tested")
        recipe_str = (
            tested.get("recipe")
            if isinstance(tested, dict) and isinstance(tested.get("recipe"), str)
            else ""
        )
        _env_default(profile_env_name(name, "RECIPE"), recipe_str)
        io_obj = prof.get("image_options")
        image_options_str = (
            json.dumps(io_obj, sort_keys=True, separators=(",", ":"))
            if isinstance(io_obj, dict)
            else ""
        )
        _env_default(profile_env_name(name, "IMAGE_OPTIONS"), image_options_str)
        if prof.get("backend") in ("vllm", "sglang"):
            _env_default(profile_env_name(name, "QUANT"), prof["quant"])
        _env_default(profile_env_name(name, "MODE"), prof["mode"])
        if prof.get("operator_override") is True:
            _env_default(profile_env_name(name, "OPERATOR_OVERRIDE"), "true")

    return 0


def _card_warnings(profiles: dict) -> dict:
    """Per-profile warning strings: a served file that inverts two profiles, or a served ctx above the file's."""
    file_model_owner = {p.get("model"): n for n, p in profiles.items()}
    warnings = {}
    for name in profiles:
        prof = profiles[name]
        w = []
        served_model = prof.get("served_model")
        file_model = prof.get("model")
        if served_model != file_model:
            other = file_model_owner.get(served_model)
            if other is not None and other != name:
                variable = profile_env_name(name, "MODEL")
                w.append(f"profile {name} serves {other}'s file ({served_model}): {variable} comes from the environment or builder.env and inverts the profiles; an earlier release named them the other way round")
        served_ctx = prof.get("served_ctx")
        file_ctx = prof.get("ctx")
        if isinstance(served_ctx, int) and isinstance(file_ctx, int) and served_ctx > file_ctx:
            w.append(f"profile {name} serves {served_ctx} tokens, more than the registry's {file_ctx}: the card's numbers were measured at the smaller window")
        warnings[name] = w
    return warnings


def _builder_class(prof: dict) -> bool:
    """Whether a profile clears its task's bar: a green task test.

    Computed by `card`; never stored in the registry file itself. The organizing axis is the
    task, so builder_class is exactly whether the row's task test passed -- a `suite` object
    at a counted pass ratio of at least 0.8 (from `suite.stages` when present, else
    `suite.passed` / `suite.runs`), else an old `task_t1: "pass"`. The suite is the authority
    whenever it is present: an old `task_t1: "pass"` never overrides a suite that recorded
    failures, and `task_t1` is consulted only when there is no `suite` object at all.

    SPEED AND WINDOW DO NOT GATE. There is deliberately no `useful_ctx`/decode floor here:
    speed is a recorded profile field, and the relative comparison of equal-quality rows is a
    later concern. `useful_ctx` is still measured and recorded, never a bar.
    """
    suite = prof.get("suite")
    if isinstance(suite, dict):
        passed, runs = _suite_pass_counts(suite)
        return bool(runs) and (passed / runs) >= 0.8

    task_t1 = prof.get("task_t1")
    return isinstance(task_t1, str) and bool(TASK_T1_PASS_RE.match(task_t1.strip()))


def _suite_pass_counts(suite: dict) -> tuple:
    """Counted passes and runs. ``stages`` wins when it is a list.

    Otherwise ``passed`` and ``runs`` count only when ``passed`` is an int and
    ``runs`` is a positive int. A bool is not a count. Missing counts are ``None``.
    """
    stages = suite.get("stages")
    if isinstance(stages, list):
        counted_stages = [
            s for s in stages
            if isinstance(s, dict) and s.get("counts_toward_pass", True) is not False
        ]
        passed = sum(1 for s in counted_stages if s.get("working") is True)
        return passed, len(counted_stages)
    passed, runs = suite.get("passed"), suite.get("runs")
    if not (isinstance(passed, int) and not isinstance(passed, bool) and _is_pos_int(runs)):
        return None, None
    return passed, runs


def private_registry_name(path: str, card: str, mode: str, project: str) -> str:
    """The file's base name when it is not the shipped registry for that card and mode.

    A copied harness can announce a private file without the listing module.
    """
    if not path:
        return ""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return Path(path).name
    if project and card and mode:
        shipped = Path(project) / "config" / "registry" / f"{card}.{mode}.json"
        try:
            if resolved == shipped.resolve():
                return ""
        except OSError:
            pass
    return resolved.name


def cmd_card(args) -> int:
    if args.file is None:
        print("profiles: card needs --file", file=sys.stderr)
        return 2
    path = Path(args.file)
    data, err = _load(path)
    if err is not None:
        print(f"profiles: {err}", file=sys.stderr)
        return 2

    data["mode"] = data.get("mode")
    data["registry"] = str(path.resolve())
    private = private_registry_name(
        str(path),
        str(data.get("card") or ""),
        str(data.get("mode") or ""),
        os.environ.get("A770B_PROJECT") or str(PROJECT_ROOT),
    )
    if private:
        data["private_registry"] = private

    profiles = data.get("profiles", {})
    for name, prof in profiles.items():
        served = {
            "served_model": prof.get("model"),
            "served_ctx": prof.get("ctx"),
            "served_kv": prof.get("kv"),
            "served_kv_v": prof.get("kv_v", prof.get("kv")),
            "served_reasoning": prof.get("reasoning"),
        }
        if args.served:
            ctx_name = profile_env_name(name, "CTX")
            overrides = {
                "served_model": os.environ.get(profile_env_name(name, "MODEL")),
                "served_ctx": (int(os.environ[ctx_name]) if os.environ.get(ctx_name, "").isdigit() else None),
                "served_kv": os.environ.get(profile_env_name(name, "KV")),
                "served_kv_v": os.environ.get(profile_env_name(name, "KV_V")),
                "served_reasoning": os.environ.get(profile_env_name(name, "REASONING")),
            }
            for k, v in overrides.items():
                if v is not None:
                    served[k] = v
        prof.update(served)
        prof["builder_class"] = _builder_class(prof)

    comparability_key_by_name = {
        n: (p.get("instrument"), p.get("measured_on")) for n, p in profiles.items()
    }
    for name, prof in profiles.items():
        key = comparability_key_by_name[name]
        prof["comparable_with"] = {
            "instrument": key[0],
            "measured_on": key[1],
            "profiles": [n for n in profiles if n != name and comparability_key_by_name[n] == key],
        }

    warnings_by_profile = _card_warnings(profiles)
    data["warnings"] = [w for name in profiles for w in warnings_by_profile[name]]

    if args.name is not None:
        if args.name not in profiles:
            print(f"profiles: no profile {args.name}", file=sys.stderr)
            return 2
        out = dict(profiles[args.name])
        out["name"] = args.name
        out["mode"] = data["mode"]
        out["registry"] = data["registry"]
        out["warnings"] = warnings_by_profile.get(args.name, [])
        if data.get("private_registry"):
            out["private_registry"] = data["private_registry"]
        print(json.dumps(out, indent=2))
        return 0

    print(json.dumps(data, indent=2))
    return 0


def _menu_row(name: str, prof: dict) -> dict:
    """One slice/ready/also element: identity plus the numbers a caller compares."""
    speed = prof.get("speed") or {}
    decode = speed.get("decode_tps") or {}
    return {
        "name": name,
        "card": prof["card"],
        "backend": prof["backend"],
        "mode": prof["mode"],
        "model": prof["model"],
        "ctx": prof["ctx"],
        "useful_ctx": prof["useful_ctx"],
        "decode_tps_8k": decode.get("8k"),
        "use_for": prof["use_for"],
        "operator_override": bool(prof.get("operator_override", False)),
    }


def _menu_listing(args, out: dict, profiles_doc: dict, card: str, mode: str) -> None:
    """Add needs, state and fitness. Only the passed rows are eligible."""
    import model_list
    import report
    env = model_list.env_for_menu(getattr(args, "file", "") or "", getattr(args, "data_dir", "") or "")
    judge = report.ServeJudge.from_env(env)
    rows = out["slice"] if out.get("state") == "cold" else (out.get("ready") or []) + (out.get("also") or [])
    for row in rows:
        prof = profiles_doc.get(row["name"])
        if not isinstance(prof, dict):
            continue
        fields = model_list.menu_fields(row["name"], prof, env, judge)
        row["needs"] = fields["needs"]
        row["state"] = fields["state"]
        row["fitness"] = fields["fitness"]
    private = private_registry_name(
        getattr(args, "file", "") or "",
        card,
        mode,
        os.environ.get("A770B_PROJECT") or str(PROJECT_ROOT),
    )
    if private:
        out["private_registry"] = private


def _menu_loaded(args, data: dict, live) -> dict:
    """Cold eligible slice, or ready/also for the live server.

    A profile that is loaded but does not clear the task bar stays in the list
    and is labelled. The cold slice stays eligible only: nothing is loaded then.
    """
    profiles = data["profiles"]
    eligible = {
        name: prof for name, prof in profiles.items() if _builder_class(prof)
    }
    shown = dict(eligible)
    if live is not None:
        loaded_name = live.get("profile")
        loaded = profiles.get(loaded_name)
        if isinstance(loaded, dict) and loaded_name not in shown:
            shown[loaded_name] = loaded

    if live is None:
        out = {
            "state": "cold",
            "ready": [],
            "also": [],
            "slice": [_menu_row(name, prof) for name, prof in eligible.items()],
        }
    else:
        ready = []
        also = []
        for name, prof in shown.items():
            if prof.get("card") != live["card"] or prof.get("mode") != live["mode"]:
                continue
            row = _menu_row(name, prof)
            if not _builder_class(prof):
                row["label"] = "loaded, not eligible"
            if prof.get("backend") == live["backend"]:
                ready.append(row)
            else:
                also.append(row)
        for row in also:
            row["reload"] = (
                f"reload: stop the live backend, start {row['backend']}, load {row['model']}"
            )
            match = next((r for r in ready if r["model"] == row["model"]), None)
            if match is not None:
                row["deltas"] = {
                    "ctx": {"ready": match["ctx"], "also": row["ctx"]},
                    "useful_ctx": {"ready": match["useful_ctx"], "also": row["useful_ctx"]},
                    "decode_tps_8k": {"ready": match["decode_tps_8k"], "also": row["decode_tps_8k"]},
                    "use_for": {"ready": match["use_for"], "also": row["use_for"]},
                }
        out = {
            "state": "ready",
            "live": live,
            "ready": ready,
            "also": also,
        }
    rows = out["slice"] if out.get("state") == "cold" else (out["ready"] + out["also"])
    over = [r["name"] for r in rows if r["operator_override"]]
    if over:
        out["presented_due_to"] = "operator_override"
        out["override"] = over
    _menu_listing(args, out, shown, str(data.get("card") or ""), str(data.get("mode") or ""))
    _annotate_menu(args, out, shown)
    return out


def cmd_menu(args) -> int:
    """Print ready/also JSON when a sidecar is live, or the cold slice of eligible rows.

    With no --file the same shape comes back empty, with the one line under "note".
    Eligible means the task bar. needs and state are added. ready, also and slice stay.
    A loaded row that misses the task bar is kept and labelled. The sidecar is peeked,
    not unlinked: menu does not change the server's identity file.
    """
    if args.file is None:
        if getattr(args, "card", None) is None:
            print("profiles: menu needs --file, or --card/--mode for a card with no registry", file=sys.stderr)
            return 2
        out = {"state": "cold", "ready": [], "also": [], "slice": [], "note": empty_line(args.card, args.mode or "")}
        print(json.dumps(out, indent=2))
        return 0
    rc = cmd_check(args)
    if rc != 0:
        return rc

    data, err = _load(Path(args.file))
    if err is not None:
        print(f"profiles: {err}", file=sys.stderr)
        return 2

    live = None
    if args.sidecar:
        live = peek(args.sidecar, args.pidfile)

    import model_resolve
    token = model_resolve.push_listing_index(
        os.environ.get("A770B_MODELS"), os.environ.get("A770B_MODEL_STORE"),
    )
    try:
        out = _menu_loaded(args, data, live)
    finally:
        model_resolve.pop_listing_index(token)
    print(json.dumps(out, indent=2))
    return 0


def _annotate_menu(args, out: dict, profiles: dict) -> None:
    """Add a build label when --data-dir is set. An empty label adds no key."""
    data_dir = getattr(args, "data_dir", "") or ""
    if not data_dir:
        return
    import engine_check
    engine_check.annotate_menu(
        out,
        profiles,
        data_dir=data_dir,
        running_image=getattr(args, "running_image", "") or "",
        strata_commit=getattr(args, "strata_commit", "") or "",
    )


def _short_model_name(model: str) -> str:
    if model.endswith(".gguf"):
        model = model[: -len(".gguf")]
    return model.replace("-it", "")


def _catalogue_rows() -> tuple[list[dict], list[str]]:
    """Every row under config/registry/, with its card and mode, sorted card -> mode -> name, and the
    errors of any file that does not check: the catalogue is never rendered from a file `check` refuses."""
    rows = []
    errors: list[str] = []
    files = _registry_files()
    overlay = _local_cards_error(files)
    if overlay:
        return [], [overlay]
    for path in files:
        data, file_errors = _file_errors(path)
        if file_errors:
            errors.extend(f"{path.name}: {e}" for e in file_errors)
            continue
        card = data.get("card", "")
        mode = data.get("mode", "")
        profiles = data.get("profiles")
        if not isinstance(profiles, dict):
            continue
        for name, prof in profiles.items():
            if isinstance(prof, dict):
                rows.append({"card": card, "mode": mode, "name": name, "prof": prof})
    rows.sort(key=lambda r: (r["card"], r["mode"], r["name"]))
    return rows, errors


def _speed_cell(value) -> str:
    """A catalogue speed cell, shown to at most one decimal place; the registry keeps the raw measurement.

    A missing 8k sample stays blank rather than becoming another depth's number. An integer stays an integer
    (a measured 0 is "0", never blank). A float is rounded half away from zero on its decimal text, so 19.45
    reads 19.5 rather than the binary float's 19.4, and always shows its one decimal (29.0, 106.0)."""
    if value is None:
        return "—"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return str(Decimal(repr(float(value))).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _speed_pair(decode, prefill) -> str:
    """Format catalogue speeds independently so one missing measurement does not hide the other."""
    return f"{_speed_cell(decode)} / {_speed_cell(prefill)}"


def _depth_k(tokens: int) -> str:
    """A token depth in thousands, to one decimal, so 99,887 tokens reads 99.9k."""
    shown = (Decimal(tokens) / Decimal(1000)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{shown}k"


def _8k_cell(speed: dict) -> str:
    """Decode and prefill at an 8k prompt.

    Both missing is one em dash, not a pair of dashes with a unit."""
    if not isinstance(speed, dict):
        return "—"
    decode = speed.get("decode_tps")
    prefill = speed.get("prefill_tps")
    if not isinstance(decode, dict):
        decode = {}
    if not isinstance(prefill, dict):
        prefill = {}
    pair = _speed_pair(decode.get("8k"), prefill.get("8k"))
    if pair == "— / —":
        return "—"
    return f"{pair} tok/s at 8k"


def _served_vram_cell(vram, ctx) -> str:
    """VRAM after load at the context the server was started with.

    No served context is labelled as not recorded, never a bare GiB figure."""
    if vram is None:
        return "—"
    if isinstance(vram, (int, float)) and not isinstance(vram, bool):
        vram = round(float(vram), 2)
    if ctx:
        return f"{vram} GiB at {ctx:,} served"
    return f"{vram} GiB (served context not recorded)"


def _vram_cell(prof: dict) -> str:
    """VRAM after load, named at the context the server was started with."""
    return _served_vram_cell(prof["vram_gib_after_load"], prof["ctx"])


def _far_end_cell(speed: dict) -> str:
    """Decode and prefill at this row's measured far end. No measurement is an em dash, never another depth."""
    far = speed.get("far_end")
    if not isinstance(far, dict):
        return "—"
    tokens = far.get("tokens")
    if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
        return "—"
    pair = _speed_pair(far.get("decode_tps"), far.get("prefill_tps"))
    if pair == "— / —":
        return "—"
    return f"{pair} tok/s at {_depth_k(tokens)}"


def _snippet_sentence(data: dict) -> str:
    """The one-line snippet sentence for a registry."""
    profiles = data["profiles"]
    default = data.get("default")

    segments = []
    for name, prof in profiles.items():
        ctx_fmt = f"{prof['ctx']:,}"
        useful_k = prof["useful_ctx"] // 1000
        decode8k = prof["speed"]["decode_tps"]["8k"]

        label = f"**--profile {name}**"
        rate = "8k decode not measured" if decode8k is None else f"~{round(decode8k)} tok/s at 8k"
        segments.append(
            f"{label} = {_short_model_name(prof['model'])}, {ctx_fmt}-token window "
            f"(useful to ~{useful_k}k), {rate}"
        )

    return "; ".join(segments) + "."


def cmd_render(args) -> int:
    if args.installed:
        return _render_installed(args.card, args.mode, getattr(args, "file", None))
    print("profiles: render needs --installed", file=sys.stderr)
    return 2


def _render_registry_path(card: str, mode: str, file_arg: str | None) -> Path | None:
    """The file render should read. --file wins, then A770B_PROFILES_FILE, then the shipped path.

    --root points at another tree. An exported A770B_PROFILES_FILE belongs to the
    calling checkout, so it must not replace that tree's shipped registry.
    """
    if file_arg:
        return Path(file_arg)
    if not _ROOT_OVERRIDDEN:
        env_file = os.environ.get("A770B_PROFILES_FILE") or ""
        if env_file:
            return Path(env_file)
    return None


def _render_installed(card: str, mode: str, file_arg: str | None = None) -> int:
    """Print the installed card's block to stdout: the one line when the card has no registry or
    no rows, else the labelled sentence naming only that card's rows.

    An explicit file that is not the shipped registry is named by its base name. A file whose
    card or mode is not the one asked for is refused.
    """
    if not CARD_ID_RE.fullmatch(card or "") or mode not in ("display", "inference"):
        print(f"profiles: render --installed needs a card id and a mode of display or inference "
              f"(got card {card!r}, mode {mode!r})", file=sys.stderr)
        return 2
    shipped = REGISTRY_DIR / f"{card}.{mode}.json"
    chosen = _render_registry_path(card, mode, file_arg)
    path = chosen if chosen is not None else shipped
    if chosen is not None and not path.is_file():
        print(
            f"profiles: {path} does not exist. Fix: pass a registry file that exists.",
            file=sys.stderr,
        )
        return 2
    if not path.is_file():
        print(empty_line(card, mode))
        return 0
    data, errors = _file_errors(path)
    if errors:
        for e in errors:
            print(f"profiles: {e}", file=sys.stderr)
        return 2
    file_card = data.get("card")
    file_mode = data.get("mode")
    if file_card != card or file_mode != mode:
        print(
            f"profiles: registry {path.name} is card {file_card!r} mode {file_mode!r}, "
            f"not {card!r} {mode!r}. Fix: pass the card and mode of that file.",
            file=sys.stderr,
        )
        return 2
    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        print(empty_line(card, mode))
        return 0
    try:
        private = path.resolve() != shipped.resolve()
    except OSError:
        private = True
    if private:
        print(f"private registry: {path.name}")
    label = MODE_LABEL.get(mode, f"`A770B_CARD_MODE={mode}`")
    print(
        f"Profiled for {label} (run `local-build.sh models` for what is ready or in storage here): "
        f"{_snippet_sentence(data)}"
    )
    return 0


def main() -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--file", default=None, help="Path to a config/registry/<card>.<mode>.json file")
    common.add_argument("--root", default=None, help="Project root to read and render instead of this checkout")

    parser = argparse.ArgumentParser(description="Read and render the A770 builder profiles registry")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("check", parents=[common], help="Validate the profiles file (every file under config/registry/ when --file is omitted)")

    subparsers.add_parser("env", parents=[common], help="Print the shell defaults the harness evals")

    card_parser = subparsers.add_parser("card", parents=[common], help="Print the profiles file as JSON")
    card_parser.add_argument("--name", help="Print only this profile's object")
    card_parser.add_argument("--served", action="store_true", help="Show what the environment actually serves")

    menu_parser = subparsers.add_parser(
        "menu", parents=[common],
        help="Print ready, also, or the cold full slice as JSON",
    )
    menu_parser.add_argument("--sidecar", help="Path to the live-backend sidecar JSON")
    menu_parser.add_argument("--pidfile", help="Path to the server pidfile")
    menu_parser.add_argument("--card", help="The installed card, for the empty menu when it has no registry")
    menu_parser.add_argument("--mode", help="The card mode, for the empty menu when the card has no registry")
    menu_parser.add_argument("--data-dir", default="", help="Data directory whose engines.lock.json supplies build labels")
    menu_parser.add_argument("--running-image", default="", help="Image id of the server that is up, for the label")
    menu_parser.add_argument("--strata-commit", default="", help="Commit of a running Strata checkout, for the label")

    empty_parser = subparsers.add_parser(
        "empty-line",
        help="Print the one line a consumer shows when a card has no measured models",
    )
    empty_parser.add_argument("--card", default="", help="The card id (A770B_CARD)")
    empty_parser.add_argument("--mode", default="", help="The card mode (A770B_CARD_MODE)")

    render_parser = subparsers.add_parser(
        "render",
        help="Print the installed card's block (stdout)",
    )
    render_parser.add_argument("--installed", action="store_true", help="Print the installed card's block to stdout")
    render_parser.add_argument("--card", default="", help="The card id (with --installed)")
    render_parser.add_argument("--mode", default="", help="The card mode (with --installed)")
    render_parser.add_argument("--file", default=None, help="Registry file to render instead of the shipped one")
    render_parser.add_argument("--root", default=None, help="Project root to read and render instead of this checkout")

    args = parser.parse_args()
    if getattr(args, "root", None):
        global PROJECT_ROOT, REGISTRY_DIR, CARDS_FILE, ENGINES_FILE, _ROOT_OVERRIDDEN
        _ROOT_OVERRIDDEN = True
        PROJECT_ROOT = Path(args.root).resolve()
        REGISTRY_DIR = PROJECT_ROOT / "config" / "registry"
        CARDS_FILE = PROJECT_ROOT / "config" / "cards.json"
        ENGINES_FILE = PROJECT_ROOT / "config" / "engines.json"

    if args.command == "check":
        return cmd_check(args)
    elif args.command == "env":
        return cmd_env(args)
    elif args.command == "card":
        return cmd_card(args)
    elif args.command == "menu":
        return cmd_menu(args)
    elif args.command == "empty-line":
        return cmd_empty_line(args)
    elif args.command == "render":
        return cmd_render(args)

    return 2


if __name__ == "__main__":
    sys.exit(main())
