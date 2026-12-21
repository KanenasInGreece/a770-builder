#!/usr/bin/env bash
# bench_speed.sh — the standard speed instrument: llama-bench built from the profile's own registry values, the
# same flags serve_compose.sh would serve the row at. Touches no server: refuses outright while the harness's
# own server is up (one GPU process on the card at a time; MESA_VK_DEVICE_SELECT pins the same builder card).
#   bench_speed.sh <profile> [--depths 0,8192,32768] [--prompt 8192] [--gen 128] [--reps 3] [--dry-run]
# Writes $A770B_DATA/results/<profile>-bench-<date>.json: the raw llama-bench JSON plus a header (profile, model,
# the flags, the build id). Prints one line per depth: "depth <d>: pp<prompt> <x> tok/s · tg<gen> <y> tok/s".
# --dry-run prints the llama-bench command only — it is computed before the server-pidfile check, so a dry run never
# refuses and never touches the GPU. Path of the binary: ${A770B_LLAMA_BENCH:-$(dirname "$A770B_LLAMA_BIN")/llama-bench}.
# With A770B_SERVE=compose the same argv runs as a one-shot `docker compose run` of /app/llama-bench in the
# full-vulkan image: the server must be down first, and the model is read at /models/<basename>.
set -euo pipefail
. "$(dirname "$0")/env.sh"; . "$(dirname "$0")/guard.sh"

usage(){ echo "usage: bench_speed.sh <profile> [--depths d0,d1,...] [--prompt N] [--gen N] [--reps N] [--dry-run]" >&2; exit 2; }

PROFILE="${1:-}"; [ -n "$PROFILE" ] || usage; shift
a770b_is_profile "$PROFILE" || { echo "⛔ $(profile_refusal "$PROFILE")" >&2; exit 2; }

DEPTHS="0,8192,32768"; PROMPT=8192; GEN=128; REPS=3; DRY_RUN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --depths)  DEPTHS="${2:?--depths needs a value}"; shift 2;;
    --prompt)  PROMPT="${2:?--prompt needs a value}"; shift 2;;
    --gen)     GEN="${2:?--gen needs a value}"; shift 2;;
    --reps)    REPS="${2:?--reps needs a value}"; shift 2;;
    --dry-run) DRY_RUN=1; shift;;
    *) echo "⛔ unknown argument: $1" >&2; usage;;
  esac
done

# the row's own registry values, exactly as serve_compose.sh would serve them: KV/KV_V/MODEL come from
# a770b_profile_var, which reads the environment (builder.env or the caller) over the registry default — the same
# precedence env.sh gives every A770B_<PROFILE>_* variable.
CARD=$(python3 "$A770B_PROJECT/harness/profiles.py" card --file "$A770B_PROFILES_FILE" --name "$PROFILE") \
  || { echo "⛔ profiles.py card failed for $PROFILE (registry: $A770B_PROFILES_FILE)" >&2; exit 2; }
CARD_FLASH_ATTENTION=$(printf '%s' "$CARD" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("flash_attention",""))')
CARD_EXTRA=$(printf '%s' "$CARD" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("extra",""))')

MODEL_NAME=$(a770b_profile_var "$PROFILE" MODEL)
KV=$(a770b_profile_var "$PROFILE" KV)
KV_V=$(a770b_profile_var "$PROFILE" KV_V); KV_V="${KV_V:-$KV}"
# -fa: A770B_<P>_FA if env.sh (or builder.env, or the caller) prints one, else the registry's own flash_attention
FA=$(a770b_profile_var "$PROFILE" FA); FA="${FA:-$CARD_FLASH_ATTENTION}"
IMAGE_OPTIONS=$(a770b_profile_var "$PROFILE" IMAGE_OPTIONS)
BACKEND=$(a770b_profile_var "$PROFILE" BACKEND)
if [ "$DRY_RUN" = 1 ]; then
  prepare_model_mount "$MODEL_NAME" "${BACKEND:-vulkan}" dry || exit $?
else
  prepare_model_mount "$MODEL_NAME" "${BACKEND:-vulkan}" || exit $?
fi
MODEL=$A770B_RESOLVED_MODEL

# llama-bench accepts a few of the row's extra flags. The server still receives the whole extra string.
# Both `--flag value` and `--flag=value` are forwarded. --load-mode none is added only when extra has none.
_forward_bench_extra() {
  python3 -c '
import shlex, sys
flags = {
    "-ncmoe", "--n-cpu-moe",
    "-lm", "--load-mode",
    "-lzm", "--lazy-mode",
}
ot_flags = {"-ot", "--override-tensor"}
try:
    parts = shlex.split(sys.argv[1])
except ValueError:
    parts = sys.argv[1].split()

def ot_pieces(raw):
    found = []
    current = []
    escaped = False
    in_class = False
    brace_depth = 0
    for ch in raw:
        if escaped:
            current.append(ch)
            escaped = False
            continue
        if ch == "\\":
            current.append(ch)
            escaped = True
            continue
        if not in_class:
            if ch == "[":
                in_class = True
            elif ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
            elif brace_depth == 0 and ch in (",", ";"):
                item = "".join(current).strip()
                if item:
                    found.append(item)
                current = []
                continue
        elif ch == "]":
            in_class = False
        current.append(ch)
    item = "".join(current).strip()
    if item:
        found.append(item)
    return found

out = []
ot_at = None
ot_items = []
i = 0
n = len(parts)
while i < n:
    token = parts[i]
    name, sep, value = token.partition("=")
    if name in ot_flags:
        if sep:
            raw = value
        elif i + 1 < n and not parts[i + 1].startswith("-"):
            raw = parts[i + 1]
            i += 1
        else:
            raw = ""
        got = ot_pieces(raw)
        if got:
            if ot_at is None:
                ot_at = len(out)
                out.append("-ot")
                out.append("")
            ot_items.extend(got)
    elif name in flags:
        if sep:
            out.append(name)
            out.append(value)
        elif i + 1 < n and not parts[i + 1].startswith("-"):
            out.append(name)
            out.append(parts[i + 1])
            i += 1
        else:
            out.append(name)
    i += 1
if ot_at is not None:
    out[ot_at + 1] = ";".join(ot_items)
if out:
    sys.stdout.buffer.write(b"\0".join(item.encode() for item in out) + b"\0")
' "$1"
}
FORWARDED=()
while IFS= read -r -d '' _fwd; do
  FORWARDED+=("$_fwd")
done < <(_forward_bench_extra "$CARD_EXTRA")
_bench_has_load=0
for _fwd in "${FORWARDED[@]}"; do
  case "$_fwd" in
    -lm|--load-mode) _bench_has_load=1 ;;
  esac
done

# the flags shared by both placements; only the model path and the runner differ
COMMON=(-ngl 99 -fa "$FA" -ctk "$KV" -ctv "$KV_V" -b "$A770B_BATCH" -ub "$A770B_UBATCH")
if [ "$_bench_has_load" -eq 0 ]; then
  COMMON+=(--load-mode none)
fi
COMMON+=(-p "$PROMPT" -n "$GEN" -d "$DEPTHS" -r "$REPS" -o json)
if [ "${#FORWARDED[@]}" -gt 0 ]; then
  COMMON+=("${FORWARDED[@]}")
fi

# Paths are single-quoted. A plain number or word stays bare, so a comma in -d 0,8192,32768 is not escaped.
sq(){ printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
_shell_word() {
  case "$1" in
    ""|*[!A-Za-z0-9_.,:=/+@%-]*) sq "$1" ;;
    *) printf '%s' "$1" ;;
  esac
}
_shell_join() {
  local _acc="" _one
  for _one in "$@"; do
    [ -n "$_acc" ] && _acc="$_acc "
    _acc="$_acc$(_shell_word "$_one")"
  done
  printf '%s' "$_acc"
}

if [ "$A770B_SERVE" = compose ]; then
  # the same argv, run as a one-shot in the full-vulkan image; the model is the prepared in-container path
  ARGS=(-m "$A770B_MODEL_IN_CONTAINER" "${COMMON[@]}")
  CMD_DISPLAY="bash $(sq "$A770B_SERVE_SCRIPT") bench -- -m $(sq "$A770B_MODEL_IN_CONTAINER") $(_shell_join "${COMMON[@]}")   (llama-bench one-shot in the $A770B_COMPOSE_PROJECT container; the server must be down)"
  if [ "$DRY_RUN" = 1 ]; then
    A770B_IMAGE_OPTIONS="$IMAGE_OPTIONS" A770B_SERVED_BACKEND="${BACKEND:-vulkan}" \
      bash "$A770B_SERVE_SCRIPT" bench --host-model "$MODEL" --dry-run -- "${ARGS[@]}"
    exit 0
  fi
  compose_project_running && { echo "⛔ the compose server is up — one GPU process on the card; stop it first: bash $A770B_SERVE_SCRIPT stop" >&2; exit 2; }
  [ -r "$MODEL" ] || { echo "⛔ model not readable: $MODEL (A770B_MODELS=$A770B_MODELS${A770B_MODEL_STORE:+; A770B_MODEL_STORE=$A770B_MODEL_STORE})" >&2; exit 2; }
  echo "▶ $CMD_DISPLAY"
  RAW_FILE=$(mktemp)
  trap 'rm -f "$RAW_FILE"' EXIT
  A770B_IMAGE_OPTIONS="$IMAGE_OPTIONS" A770B_SERVED_BACKEND="${BACKEND:-vulkan}" \
    bash "$A770B_SERVE_SCRIPT" bench --host-model "$MODEL" -- "${ARGS[@]}" > "$RAW_FILE"
  BUILD_ID="container"
else
  BENCH_BIN="${A770B_LLAMA_BENCH:-$(dirname "$A770B_LLAMA_BIN")/llama-bench}"
  ARGS=(-m "$MODEL" "${COMMON[@]}")
  # printed and run identically, so the printed command is what a reader can actually reproduce
  CMD_DISPLAY="MESA_VK_DEVICE_SELECT=$A770B_VK_DEVICE_SELECT GGML_VK_DISABLE_COOPMAT=$GGML_VK_DISABLE_COOPMAT $(sq "$BENCH_BIN") -m $(sq "$MODEL") $(_shell_join "${COMMON[@]}")"

  if [ "$DRY_RUN" = 1 ]; then
    echo "$CMD_DISPLAY"
    exit 0
  fi

  # only past this point does the script touch the GPU — a dry run never refuses
  [ -x "$BENCH_BIN" ] || { echo "⛔ llama-bench not found or not executable: $BENCH_BIN (set A770B_LLAMA_BENCH)" >&2; exit 2; }
  [ -r "$MODEL" ] || { echo "⛔ model not readable: $MODEL (A770B_MODELS=$A770B_MODELS${A770B_MODEL_STORE:+; A770B_MODEL_STORE=$A770B_MODEL_STORE})" >&2; exit 2; }

  echo "▶ $CMD_DISPLAY"
  # The fallbacks only. llama-bench --version prints its build line and exits non-zero on this build; under set -e
  # that would end the script before the benchmark ever ran, so the failure is tolerated and the git describe after
  # it names the build instead. On this build that --version line is the graphics driver's platform warning, not a
  # build at all, so the benchmark's own raw JSON (build_number/build_commit, read below) is preferred over both.
  BUILD_ID=$(MESA_VK_DEVICE_SELECT="$A770B_VK_DEVICE_SELECT" "$BENCH_BIN" --version 2>&1 | head -1 || true)
  [ -n "$BUILD_ID" ] || BUILD_ID=$(git -C "$(dirname "$BENCH_BIN")" describe --always --dirty 2>/dev/null || echo unknown)

  RAW_FILE=$(mktemp)
  trap 'rm -f "$RAW_FILE"' EXIT
  MESA_VK_DEVICE_SELECT="$A770B_VK_DEVICE_SELECT" GGML_VK_DISABLE_COOPMAT="$GGML_VK_DISABLE_COOPMAT" \
    "$BENCH_BIN" "${ARGS[@]}" > "$RAW_FILE"
fi

# the build that actually ran the benchmark, from the measurement's own rows (build_number/build_commit); the
# --version line and the git describe above stay as its fallbacks. The decision lives in harness/bench_build_id.py
# so a test can drive it with a synthetic raw file, without the card; it prints a line whatever it is handed.
BUILD_ID=$(python3 "$(dirname "$0")/bench_build_id.py" "$RAW_FILE" "$BUILD_ID" 2>/dev/null || printf '%s\n' "$BUILD_ID")

mkdir -p "$A770B_DATA/results"
OUT="$A770B_DATA/results/${PROFILE}-bench-$(date +%Y%m%d-%H%M%S).json"
FLAGS_STR=$(printf '%q ' "${ARGS[@]}"); FLAGS_STR="${FLAGS_STR% }"

python3 - "$OUT" "$PROFILE" "$MODEL" "$BUILD_ID" "$FLAGS_STR" "$PROMPT" "$GEN" "$DEPTHS" "$RAW_FILE" <<'PY'
import json, sys

out, profile, model, build_id, flags, prompt, gen, depths, raw_file = sys.argv[1:10]
prompt, gen = int(prompt), int(gen)
with open(raw_file) as f:
    raw = json.load(f)
rows = raw if isinstance(raw, list) else raw.get("results", [])

doc = {"profile": profile, "model": model, "build": build_id, "flags": flags, "raw": raw}
with open(out, "w") as f:
    json.dump(doc, f, indent=2)
    f.write("\n")

def field(row, *names):
    for n in names:
        if n in row and row[n] is not None:
            return row[n]
    return None

for d in depths.split(","):
    depth = int(d)
    pp = tg = None
    for row in rows:
        row_depth = field(row, "n_depth", "d") or 0
        if int(row_depth) != depth:
            continue
        n_prompt = int(field(row, "n_prompt", "p") or 0)
        n_gen = int(field(row, "n_gen", "n") or 0)
        ts = field(row, "avg_ts", "t/s")
        if n_prompt == prompt and n_gen == 0 and ts is not None:
            pp = ts
        elif n_gen == gen and n_prompt == 0 and ts is not None:
            tg = ts
    pp_str = f"{pp:.1f}" if pp is not None else "-"
    tg_str = f"{tg:.1f}" if tg is not None else "-"
    print(f"depth {depth}: pp{prompt} {pp_str} tok/s · tg{gen} {tg_str} tok/s")
PY

echo "wrote $OUT"
