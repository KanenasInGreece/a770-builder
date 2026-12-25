#!/usr/bin/env bash
# ladder.sh — the one command a stranger runs to produce a registry row. Runs the rungs AGENTS.md's "The ladder"
# names, in the order it names them, stopping at the first failure (a later rung is wasted on a model that failed
# an earlier one):
#   1. load and VRAM at the target window  — serve_compose.sh start, for every engine. MemAvailable and VRAM are sampled here.
#   2. one llama-benchy call                — harness/bench_http.sh at prompt size 8192 when that size fits the
#                                            served window, otherwise the largest standard size that fits.
#   3. the standard speed rung              — harness/bench_http.sh for every admitted engine, the full speed set, server left up.
#                                         bring/speed/count come from harness/roles.py. SGLang is
#                                         started from compose/b70-sglang.yaml, not attached.
#   4. the window rung                      — harness/ctx_sweep.sh 8000 <far end>  (VRAM/kernel-log safety read;
#                                              its measured time to first token is what a prefill limit reads)
#   5. the depth probe, now graded          — harness/depth_probe.sh <far end>  (caps useful_ctx where it fails)
#   6. the task rung                        — harness/run_suite.sh <profile>  (or --model/--ctx — see below)
# harness/cancel_repro.sh (AGENTS.md's rung 6, "the cancel reproduction") is a one-off, once-per-model check an
# operator runs by hand; it is not part of this ladder.
#
#   ladder.sh <profile-or-gguf> [--ctx N] [--kv f16|q8_0|q4_0] [--kv-v f16|q8_0|q4_0] [--extra "<flags>"]
#             [--timeout S] [--seat <path>] [--suite <suite.json>] [--reviewer <profile>] [--fresh] [--dry-run]
#
# <profile-or-gguf> is either a name already in the installed card's registry (config/registry/<card>.<mode>.json — every knob
# comes from the row) or a bare GGUF (in A770B_MODELS or A770B_MODEL_STORE) or an absolute path — a model with NO row yet, the case the
# ladder exists for ("no script computes useful_ctx, grades the depth probe, fills speed.bench, or writes a
# registry row" — an adversarial review). For a GGUF, --ctx is required; --kv/--kv-v/--extra/--timeout default the
# way harness/run_suite.sh's own --model flow does (q8_0/q8_0/none/1500s). Rung 3 runs only when given a
# registry profile name — a bare GGUF has no row yet, so it is SKIPPED with a clear note; every other rung,
# task rung included (harness/run_suite.sh --model <gguf> --ctx <n>, the very capability this project added
# so a new GGUF can climb the task rung before it has a row), still runs.
#
# The last step is harness/ladder_row.py — a file rather than a heredoc, so a test can drive it and an operator can
# re-run it over the artefacts a terminated run left behind. It writes ONE JSON,
# $A770B_DATA/results/<label>-ladder-<date>.json, holding every rung's numbers (whatever ran,
# including a rung that failed or was skipped), then prints a REGISTRY ROW: useful_ctx is the served context
# unless A770B_ABSORB_MAX_S sets a prefill limit (prefill-absorb-v1), capped at 8,000 when the depth probe
# fails; speed.decode_tps/prefill_tps filled from
# speed.bench.at_depth by depth (kit/PROFILE.md §2); vram_gib_after_load, memavailable_drop_gb (the host
# MemAvailable drop across the load — recorded in the results JSON's computed block, not printed in the row;
# ram_gb_extra itself is never computed here, it is transcribed by hand from the server log's *_Host … buffer size
# lines at -lv 4, and printed null), suite (harness/suite_report.py --json on the task rung's results file) and instrument
# (the instrument that results file recorded; empty when it recorded none, never the live kit/suite.json) filled in; use_for, fit.write, capability and measured_on left as clearly marked placeholders
# IN THE ROW ITSELF (measured_on is a required field of the schema, so it is printed as __TODO__ rather than
# omitted, unlike the identity fields below) — none of these are ever derived from a measurement, they are written
# by hand from what the ladder showed (kit/PROFILE.md §2) — and a closing note lists the identity fields (source,
# family, architecture, quant, category, weight_class, params_b, capability_source, sampling, task_t1) the ladder
# never fills at all, transcribed once by hand from the GGUF's own metadata and the model's public card.
# --dry-run prints every rung's command and writes nothing.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
# shellcheck disable=SC1091
. "$here/env.sh"; . "$here/guard.sh"
# env.sh restores an exported A770B_REPLACE. This script has no --replace flag.
# Rung 6 passes --replace on local-build.sh itself. A value left in the shell
# must not replace a loaded model.
unset A770B_REPLACE
# never, or a seat file that cannot be read, refuses before the dry-run and before any rung.
refuse_replacement_job kit || exit $?
die(){ echo "⛔ $*" >&2; exit 2; }
# Empty is unset. Anything else must be a positive integer number of seconds.
python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import profiling_contract; profiling_contract.parse_absorb_limit()' "$here" || exit $?
serving_pid_matches_engine(){
  python3 - "$here/host_memory.py" "$1" "$ENGINE" <<'PY'
import sys
sys.path.insert(0, sys.argv[1].rsplit("/", 1)[0])
import host_memory
raise SystemExit(0 if host_memory.process_matches_engine(sys.argv[2], sys.argv[3]) else 1)
PY
}
# shellcheck disable=SC1091
. "$here/serve_envelope.sh"
# tokenizer_dir <model> — directory containing tokenizer.json or tokenizer_config.json.
# Prints that directory. Returns 1 when neither file is there.
tokenizer_dir() {
  local model dir
  model="$1"
  if [ "${ENGINE:-}" = strata ]; then
    if [ -n "${A770B_TOKENIZER_DIR:-}" ]; then
      python3 "$here/strata_managed.py" check-tokenizer "$A770B_TOKENIZER_DIR" || return $?
      printf '%s\n' "$A770B_TOKENIZER_DIR"
      return 0
    fi
    bash "$here/serve_strata.sh" eval-tokenizer "$model"
    return $?
  fi
  if [ -n "${A770B_TOKENIZER_DIR:-}" ]; then
    dir="$A770B_TOKENIZER_DIR"
  elif [ -d "$model" ]; then
    dir="$model"
  else
    dir=$(dirname -- "$model")
  fi
  if [ -f "$dir/tokenizer.json" ] || [ -f "$dir/tokenizer_config.json" ]; then
    python3 "$here/strata_managed.py" check-tokenizer "$dir" || return $?
    printf '%s\n' "$dir"
    return 0
  fi
  return 1
}

tokenizer_err_msg() {
  if [ "$1" = 2 ]; then
    printf 'tokenizer refused for %s (Strata pack stub; set A770B_TOKENIZER_DIR or eval_tokenizer)\n' "$2"
  else
    printf 'no tokenizer.json or tokenizer_config.json for %s\n' "$2"
  fi
}

[ $# -ge 1 ] || die "usage: ladder.sh <profile-or-gguf> [--ctx N] [--kv f16|q8_0|q4_0] [--kv-v f16|q8_0|q4_0] [--extra \"<flags>\"] [--reasoning on|off] [--reasoning-budget N] [--timeout S] [--seat <path>] [--suite <suite.json>] [--reviewer <profile>] [--fresh] [--dry-run]"
SPEC="$1"; shift
CTX_ARG=""; KV_ARG=""; KV_V_ARG=""; EXTRA_ARG=""; TIMEOUT_ARG=""; SEAT=""; SUITE=""; REVIEWER=""; REASONING_ARG=""; BUDGET_ARG=""; FRESH=0; DRYRUN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --ctx) CTX_ARG="${2:?window}"; shift 2 ;;
    --kv) KV_ARG="${2:?kv cache type}"; shift 2 ;;
    --kv-v) KV_V_ARG="${2:?kv_v cache type}"; shift 2 ;;
    --extra) EXTRA_ARG="${2:?extra llama-server flags}"; shift 2 ;;
    --reasoning) REASONING_ARG="${2:?on|off}"; shift 2 ;;
    --reasoning-budget) BUDGET_ARG="${2:?token budget}"; shift 2 ;;
    --timeout) TIMEOUT_ARG="${2:?seconds}"; shift 2 ;;
    --seat) SEAT="${2:?path}"; shift 2 ;;
    --suite) SUITE="${2:?path}"; shift 2 ;;
    --reviewer) REVIEWER="${2:?reviewer profile name}"; shift 2 ;;
    --fresh) FRESH=1; shift ;;
    --dry-run) DRYRUN=1; shift ;;
    *) die "unknown arg $1" ;;
  esac
done

PROFILE_NAME=""
if a770b_is_profile "$SPEC"; then
  PROFILE_NAME="$SPEC"
  [ -z "$CTX_ARG" ] && [ -z "$KV_ARG" ] && [ -z "$KV_V_ARG" ] && [ -z "$EXTRA_ARG" ] \
    || die "refusing: --ctx/--kv/--kv-v/--extra override a registry profile's own served values — pass a bare GGUF instead of a profile name to set them"
  GGUF=$(a770b_model_path "$(a770b_profile_var "$PROFILE_NAME" MODEL)")
  CTX=$(a770b_profile_var "$PROFILE_NAME" CTX)
  KV=$(a770b_profile_var "$PROFILE_NAME" KV)
  KV_V=$(a770b_profile_var "$PROFILE_NAME" KV_V); KV_V="${KV_V:-$KV}"
  EXTRA=$(a770b_profile_var "$PROFILE_NAME" EXTRA)
  REAS=$(a770b_profile_var "$PROFILE_NAME" REASONING); REAS="${REAS:-off}"
  BUDGET=$(a770b_profile_var "$PROFILE_NAME" THINKING_BUDGET); BUDGET="${BUDGET:-}"
  TIMEOUT="${TIMEOUT_ARG:-$(a770b_profile_var "$PROFILE_NAME" TIMEOUT)}"
  BACKEND=$(a770b_profile_var "$PROFILE_NAME" BACKEND)
  BACKEND="${BACKEND:-${A770B_SERVED_BACKEND:-vulkan}}"
  NAME="$PROFILE_NAME"
else
  GGUF=$(a770b_model_path "$SPEC")
  [ -n "$CTX_ARG" ] || die "--ctx N is required for a GGUF with no registry row ('$SPEC' is not one of: $A770B_PROFILES)"
  CTX="$CTX_ARG"; KV="${KV_ARG:-q8_0}"; KV_V="${KV_V_ARG:-$KV}"; EXTRA="${EXTRA_ARG:-}"; REAS="${REASONING_ARG:-off}"; BUDGET="${BUDGET_ARG:-}"
  TIMEOUT="${TIMEOUT_ARG:-1500}"
  BACKEND="${A770B_SERVED_BACKEND:-vulkan}"
  NAME=$(basename "$GGUF"); NAME="${NAME%.gguf}"
fi
# The profile field is the engine. An omitted field follows the backend: vllm stays vllm,
# sglang stays sglang, and any other omitted engine stays llama.cpp. A named engine the
# skill would refuse is already refused there; this is not a second resolver.
ENGINE=""
if [ -n "$PROFILE_NAME" ]; then
  ENGINE=$(a770b_profile_var "$PROFILE_NAME" ENGINE)
fi
if [ -z "$ENGINE" ]; then
  case "$BACKEND" in
    vllm) ENGINE=vllm ;;
    sglang) ENGINE=sglang ;;
    *) ENGINE="llama.cpp" ;;
  esac
fi
# bring, speed, and count are roles.py's answers. The ladder does not keep a second copy.
BRING=$(python3 "$here/roles.py" bring "$ENGINE") || die "roles.py bring refused engine '$ENGINE'"
if [ "$ENGINE" = strata ]; then
  [ "$BACKEND" = strata ] && [ -n "$PROFILE_NAME" ] || die "Strata requires a profile with backend strata"
  [ -z "$REVIEWER" ] || die "a managed Strata ladder holds one server through all rungs; --reviewer switches it"
  [ -z "$EXTRA" ] || die "Strata engine flags belong in the prepared config"
  A770B_ALIAS=$(bash "$here/serve_strata.sh" config-model "$GGUF") || die "Strata prepared config failed preflight"
  export A770B_ALIAS
else
  select_serve_envelope "$BACKEND"
fi
SPEED=$(python3 "$here/roles.py" speed "$ENGINE") || die "roles.py speed refused engine '$ENGINE'"
COUNT=$(python3 "$here/roles.py" count "$ENGINE") || die "roles.py count refused engine '$ENGINE'"
KIT=$(python3 "$here/roles.py" kit) || die "roles.py kit failed"
# the depth probe must leave room for the reasoning budget plus the answer: a fixed answer-only budget (320) starves
# a thinking card of its answer — the class of defect that made the serious-sycl probe come back empty. The budget
# is never hard-coded here: it is the row's own thinking budget (or the caller's, for a bare GGUF), or off.
case "$REAS" in on|off) ;; *) die "reasoning must be on or off (got '$REAS')" ;; esac
case "$BUDGET" in ''|-1|0|[0-9]*) ;; *) die "reasoning budget must be a non-negative integer, 0 or -1 (got '$BUDGET')" ;; esac
GEN=320
if [ "$REAS" = "on" ]; then
  case "$BUDGET" in
    0) GEN=320 ;;            # thinking cut off immediately — answer-only budget
    ''|-1) GEN=4096 ;;       # unbudgeted thinking — a generous room, matching bench_model.sh's reasoning gate
    *) GEN=$((BUDGET + 320)) ;;
  esac
fi
SEAT_IS_OURS=0; [ -n "$SEAT" ] || SEAT_IS_OURS=1
SEAT="${SEAT:-$A770B_DATA/kit-seat}"
# serve_compose.sh writes the sidecar only when all four are set. This script calls
# it directly, so rung 6's serve() would otherwise see no identity and recreate the load.
if [ -n "$PROFILE_NAME" ]; then
  A770B_LIVE_CARD=$(a770b_profile_var "$PROFILE_NAME" CARD)
  A770B_LIVE_BACKEND=$(a770b_profile_var "$PROFILE_NAME" BACKEND)
  A770B_LIVE_MODE=$(a770b_profile_var "$PROFILE_NAME" MODE)
  A770B_LIVE_PROFILE=$PROFILE_NAME
else
  A770B_LIVE_CARD=""; A770B_LIVE_BACKEND=""; A770B_LIVE_MODE=""; A770B_LIVE_PROFILE=""
fi
export A770B_LIVE_CARD A770B_LIVE_BACKEND A770B_LIVE_MODE A770B_LIVE_PROFILE
# a seat is a path, never a flag: '--seat --fresh' would otherwise make the seat the string '--fresh'
case "$SEAT" in -*) die "the seat path looks like an option ('$SEAT') — pass --seat <path>";; esac
# and the data directory a seat is replaced under has to be a real one, never empty and never the root
{ [ -n "$A770B_DATA" ] && [ "$A770B_DATA" != "/" ]; } || die "A770B_DATA is not a directory a seat may be replaced under: '$A770B_DATA'"
DATE=$(date +%Y%m%d-%H%M%S)
OUT="$A770B_DATA/results/${NAME}-ladder-${DATE}.json"
LOGDIR="$A770B_DATA/logs"

# the far end: 100000 unless the served window itself ends sooner (never sweep or probe past what the row can hold).
# The window has to hold the reply and the chat template as well as the prompt, so leave room for them: a probe sized
# to exactly CTX asks the server for a request it can only turn down.
FAR_END=100000
# Keep the existing margin for short replies and reserve the full generation budget for reasoning probes.
FAR_HEADROOM=$((GEN + 64))
[ "$FAR_HEADROOM" -ge 1024 ] || FAR_HEADROOM=1024
FAR_ROOM=$((CTX - FAR_HEADROOM))
[ "$FAR_ROOM" -lt "$FAR_END" ] 2>/dev/null && FAR_END="$FAR_ROOM"
[ "$FAR_END" -gt 8000 ] || die "the served window ($CTX) leaves a far end of $FAR_END tokens, at or below the sweep's 8000-token shallow point — this ladder needs a window above $((8000 + FAR_HEADROOM)) tokens"

SPEED_ROOM=$((CTX - 1024))
SPEED_SIZES=()
for sz in 8192 32768 65536 100000; do
  [ "$sz" -le "$SPEED_ROOM" ] && SPEED_SIZES+=("$sz")
done
# Rung 2's one prompt. 8192 when it fits; otherwise the largest of the standard sizes that fits.
# Empty when none of 8192, 32768, 65536, 100000 fit the served window.
initial_pp(){
  local sz best=""
  if [ 8192 -le "$SPEED_ROOM" ]; then
    printf '%s\n' 8192
    return 0
  fi
  for sz in 8192 32768 65536 100000; do
    [ "$sz" -le "$SPEED_ROOM" ] && best=$sz
  done
  [ -n "$best" ] && printf '%s\n' "$best"
}

if [ "$DRYRUN" = 1 ]; then
  FRESH_FLAG=""; { [ "$FRESH" = 1 ] || [ "$SEAT_IS_OURS" = 1 ]; } && FRESH_FLAG=" --fresh"
  echo "[dry-run] ladder for ${PROFILE_NAME:-$GGUF} — ctx=$CTX kv=$KV/$KV_V extra='$EXTRA' reasoning=$REAS timeout=${TIMEOUT}s far_end=$FAR_END"
  echo "[dry-run] bring: $BRING"
  # Dry-run does not probe a port and does not treat a listening server as attached.
  if [ "$BRING" = attach ]; then
    echo "[dry-run] rung 1/6: STOPPED before serve_compose.sh — bring is attach, so this ladder does not start a server"
    echo "[dry-run] rung 2/6: STOPPED before serve_compose.sh — bring is attach, so this ladder does not start a server"
  else
    _vllm_image=""
    if [ -n "$PROFILE_NAME" ]; then
      _vllm_image=$(a770b_profile_var "$PROFILE_NAME" VLLM_IMAGE)
    fi
    _image_prefix=""
    if [ -n "$_vllm_image" ]; then
      _image_prefix="A770B_VLLM_IMAGE=$_vllm_image "
    fi
    _live_prefix=""
    if [ -n "$A770B_LIVE_PROFILE" ]; then
      _live_prefix="A770B_LIVE_CARD=$A770B_LIVE_CARD A770B_LIVE_BACKEND=$A770B_LIVE_BACKEND A770B_LIVE_MODE=$A770B_LIVE_MODE A770B_LIVE_PROFILE=$A770B_LIVE_PROFILE "
    fi
    load_preview="A770B_SERVED_BACKEND=$A770B_SERVED_BACKEND A770B_COMPOSE_FILE=$A770B_COMPOSE_FILE"
    load_preview+=" ${_image_prefix}${_live_prefix}KV_K=$KV KV_V=$KV_V REASONING=$REAS THINKING_MODE=$REAS"
    load_preview+=" THINKING_BUDGET=$BUDGET bash harness/serve_compose.sh start $GGUF $CTX${EXTRA:+ $EXTRA}"
    if [ "$ENGINE" = strata ]; then load_preview="bash harness/serve_strata.sh start $GGUF $CTX"; fi
    echo "[dry-run] rung 1/6: $load_preview — host RAM/swap sampled continuously; VRAM sampled after load"
    echo "[dry-run] host memory: continuous timestamped RAM/swap and serving-process cgroup samples through all six rungs -> $LOGDIR/$NAME.host-memory.jsonl"
    _pp=$(initial_pp || true)
    if [ -z "$_pp" ]; then
      echo "[dry-run] rung 2/6: STOPPED — no standard prompt size fits the served window ($CTX, far end $FAR_END)"
    else
      tok_rc=0; tok=$(tokenizer_dir "$GGUF") || tok_rc=$?
      if [ "$tok_rc" = 0 ]; then
        echo "[dry-run] rung 2/6: one llama-benchy call through harness/$SPEED at prompt size $_pp"
        bash "$here/$SPEED" --dry-run --base-url "http://$A770B_HOST:$A770B_PORT" --served-model-name "$A770B_ALIAS" --tokenizer "$tok" --pp "$_pp"
      else
        echo "[dry-run] rung 2/6: STOPPED — $(tokenizer_err_msg "$tok_rc" "$GGUF")"
      fi
    fi
  fi
  if [ "$ENGINE" = strata ]; then
    echo "[dry-run] evidence: managed Strata launch record, config digest, executable digest, and native logs"
  else
    echo "[dry-run] evidence: $A770B_DOCKER logs ${A770B_COMPOSE_PROJECT}-llama-1 2>&1 | python3 harness/engine_evidence.py log --engine $ENGINE --log - --model $GGUF --out $LOGDIR/$NAME.evidence.json"
  fi
  if [ -z "$PROFILE_NAME" ]; then
    echo "[dry-run] rung 3/6: SKIPPED — the speed rung runs only when given a registry profile name; $GGUF has no row yet"
  elif [ "$BRING" = attach ] && [ "${A770B_ATTACHED:-}" != 1 ]; then
    echo "rung 3/6: not run — bring is attach and no server is attached"
  elif [ "${#SPEED_SIZES[@]}" -eq 0 ]; then
    echo "[dry-run] rung 3/6: STOPPED — no standard prompt sizes fit the served window ($CTX, far end $FAR_END)"
  else
    tok_rc=0; tok=$(tokenizer_dir "$GGUF") || tok_rc=$?
    if [ "$tok_rc" = 0 ]; then
      echo "[dry-run] rung 3/6: leave the server up; bash harness/$SPEED"
      bash "$here/$SPEED" --dry-run --base-url "http://$A770B_HOST:$A770B_PORT" --served-model-name "$A770B_ALIAS" --tokenizer "$tok" --pp "${SPEED_SIZES[@]}"
    else
      echo "[dry-run] rung 3/6: STOPPED — $(tokenizer_err_msg "$tok_rc" "$GGUF")"
    fi
  fi
  tok_rc=0; tok=$(tokenizer_dir "$GGUF") || tok_rc=$?
  if [ "$tok_rc" = 0 ]; then
    case "$ENGINE" in
      vllm|sglang|strata)
        echo "[dry-run] rung 4/6: A770B_SWEEP_STREAM=1 bash harness/ctx_sweep.sh --tokenize openai --model $A770B_ALIAS --tokenizer $tok 8000 $FAR_END"
        ;;
      *)
        echo "[dry-run] rung 4/6: bash harness/ctx_sweep.sh --tokenize openai --model $A770B_ALIAS --tokenizer $tok 8000 $FAR_END"
        ;;
    esac
    if [ "$COUNT" = unmeasured ]; then
      echo "[dry-run]           both are sized in real tokens from the tokenizer directory; neither has a time limit unless the caller sets one"
    fi
    echo "[dry-run] rung 5/6: bash harness/depth_probe.sh $FAR_END --tokenize openai --model $A770B_ALIAS --tokenizer $tok --gen $GEN  (graded: PASS/FAIL per question, exit 0 iff >=2/3, exit 3 iff the server never answered)"
  else
    _tok_err=$(tokenizer_err_msg "$tok_rc" "$GGUF")
    echo "[dry-run] rung 4/6: STOPPED — $_tok_err"
    echo "[dry-run] rung 5/6: STOPPED — $_tok_err"
  fi
  if [ -n "$PROFILE_NAME" ]; then
    echo "[dry-run] rung 6/6: bash harness/$KIT $PROFILE_NAME $SEAT${SUITE:+ --suite $SUITE}${REVIEWER:+ --reviewer $REVIEWER}$FRESH_FLAG"
  else
    EXTRA_DRY=""; [ -n "$EXTRA" ] && EXTRA_DRY=" --extra '$EXTRA'"
    echo "[dry-run] rung 6/6: bash harness/$KIT --model $GGUF --ctx $CTX --kv $KV --kv-v $KV_V$EXTRA_DRY --reasoning $REAS${BUDGET:+ --reasoning-budget $BUDGET} --timeout $TIMEOUT $SEAT${SUITE:+ --suite $SUITE}${REVIEWER:+ --reviewer $REVIEWER}$FRESH_FLAG"
  fi
  echo "[dry-run] writes: $OUT, then prints a REGISTRY ROW to paste (useful_ctx, speed, vram_gib_after_load, suite, instrument computed; ram_gb_extra printed null — transcribe it by hand from the server log's *_Host … buffer size lines at verbosity 4; use_for/fit.write/capability left as placeholders)"
  echo "[dry-run] nothing written"
  exit 0
fi

# A run does not download OpenCode. Refuse before a server starts. Dry-run already exited above.
a770b_require_opencode_v1 || exit 2

# Stop ONLY the exact container ID this ladder run started, never project-level compose down.
unset A770B_OWNED_CIDS_FILE
_serve="${A770B_SERVE_SCRIPT:-$here/serve_compose.sh}"
if [ "$ENGINE" = strata ]; then _serve="$here/serve_strata.sh"; fi
STRATA_EVIDENCE=""
_ladder_started=0
LADDER_CID=""
HOST_MEMORY_LOG=""
HOST_PID_FILE=""
HOST_MONITOR_PID=""
stop_host_monitor(){
  if [ -n "$HOST_MONITOR_PID" ]; then
    kill -TERM "$HOST_MONITOR_PID" 2>/dev/null || true
    wait "$HOST_MONITOR_PID" 2>/dev/null || true
    HOST_MONITOR_PID=""
  fi
}
_ladder_stop() {
  local rc=$? stop_rc=0
  stop_host_monitor
  [ -z "$HOST_PID_FILE" ] || rm -f -- "$HOST_PID_FILE"
  [ "$_ladder_started" = 1 ] || return 0
  _ladder_started=0
  if [ -n "$LADDER_CID" ]; then
    bash "$_serve" stop-id "$LADDER_CID" || stop_rc=$?
  else
    echo "⚠ no recorded container id for this ladder run — refusing project-wide compose down" >&2
    stop_rc=3
  fi
  if [ "$stop_rc" -ne 0 ]; then
    echo "⚠ could not stop the server this ladder started" >&2
    [ "$rc" -eq 0 ] && rc=1
  fi
  exit "$rc"
}
trap _ladder_stop EXIT

card_lock
if [ "$ENGINE" = strata ]; then
  _managed_rc=0
  bash "$_serve" id >/dev/null || _managed_rc=$?
  [ "$_managed_rc" = 1 ] || die "stop any owned Strata before starting a measurement ladder"
fi
mkdir -p "$A770B_DATA/results" "$A770B_DATA/logs"
LOGDIR="$A770B_DATA/logs"
FAIL_RUNG=""; FAIL_MSG=""
HOST_MEMORY_LOG="$LOGDIR/$NAME.host-memory-$DATE-$$.jsonl"
HOST_PID_FILE="$LOGDIR/$NAME.serving-pid-$$"
HOST_MEMORY_ENFORCEMENT_FILE="$LOGDIR/$NAME.budget-gate-$DATE-$$.receipt"
: > "$HOST_PID_FILE"
HOST_MEMORY_ENFORCEMENT=unknown
[ "$BRING" != attach ] || HOST_MEMORY_ENFORCEMENT=none
export A770B_BUDGET_GATE_RECEIPT="$HOST_MEMORY_ENFORCEMENT_FILE"
rm -f -- "$HOST_MEMORY_ENFORCEMENT_FILE"
HOST_MEMORY_GUARDS=(--min-floor-mib "$A770B_MIN_AVAIL_MB" --min-floor-enforcement "$HOST_MEMORY_ENFORCEMENT")
# 7>&- 9>&-: the sampler must not hold the card or seat lock. --owner-pid: it ends on its own if this shell dies
# without running its exit trap (OOM kill, SIGKILL), so it never outlives the run it measures.
python3 "$here/host_memory.py" monitor --out "$HOST_MEMORY_LOG" --interval 1 --pid-file "$HOST_PID_FILE" \
  "${HOST_MEMORY_GUARDS[@]}" --enforcement-file "$HOST_MEMORY_ENFORCEMENT_FILE" --owner-pid "$$" \
  >/dev/null 2>&1 7>&- 9>&- & HOST_MONITOR_PID=$!
sleep 0.1
if ! kill -0 "$HOST_MONITOR_PID" 2>/dev/null; then
  echo "⚠ host memory monitor did not start; this ladder will lack continuous RAM/swap samples" >&2
  HOST_MONITOR_PID=""
fi
# An attach bring with no A770B_ATTACHED=1 fails before serve_compose.sh, before the speed
# script, and before any container command. Dry-run never reaches this branch.
if [ "$BRING" = attach ] && [ "${A770B_ATTACHED:-}" != 1 ]; then
  FAIL_RUNG="bring"
  FAIL_MSG="bring is attach and no server is attached"
fi
# A missing SGLang env file is refused here, before serve_compose.sh, which is a
# container command.
if [ "$ENGINE" = sglang ]; then
  if [ ! -f "$A770B_COMPOSE_ENV_FILE" ]; then
    _sglang_env_ok=1
    for _v in A770B_SGLANG_IMAGE A770B_DRM_CARD A770B_DRM_RENDER \
        A770B_SGLANG_CARD_NODE A770B_SGLANG_RENDER_NODE \
        A770B_RENDER_GID A770B_VIDEO_GID; do
      [ -n "${!_v:-}" ] || _sglang_env_ok=0
    done
    if [ "$_sglang_env_ok" = 0 ]; then
      echo "⛔ A770B_SERVE=compose needs $A770B_COMPOSE_ENV_FILE (or the envelope's image/DRM/GID values in the environment) — copy ${A770B_COMPOSE_ENV_FILE}.example and edit it" >&2
      FAIL_RUNG=bring
      FAIL_MSG="sglang env file is missing"
    fi
  fi
fi
echo "═══ ladder: ${PROFILE_NAME:-$GGUF} — ctx $CTX kv $KV/$KV_V — $(date -Is)"

# ── rung 1: load and VRAM. rung 2: one llama-benchy call. The server stays up for rung 3. ──
BENCH_MODEL_JSON=""
avail_before=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo 2>/dev/null || echo "")
# Keep the server PID separate from the monitor's own cgroup. The monitor started before the load and reads this
# PID file on each sample so its receipt covers the load and every later rung.
HOST_BEFORE=""
HOST_AFTER=""
if [ -z "$FAIL_RUNG" ]; then
  echo "▶ rung 1/6 — load ($(basename "$_serve")); MemAvailable and VRAM"
  if [ "$BRING" = attach ]; then
    echo "bring is attach — not starting a server" >&2
  else
    _q=""; _tool=""; _reason=""; _vllm_image=""
    if [ -n "$PROFILE_NAME" ]; then
      _q=$(a770b_profile_var "$PROFILE_NAME" QUANT)
      _tool=$(a770b_profile_var "$PROFILE_NAME" TOOL_PARSER)
      _reason=$(a770b_profile_var "$PROFILE_NAME" REASONING_PARSER)
      _vllm_image=$(a770b_profile_var "$PROFILE_NAME" VLLM_IMAGE)
    fi
    _t0=$(date +%s.%N)
    # This start only. A vLLM row may name an image the pinned compose file does not hold.
    _start_rc=0
    if [ "$ENGINE" = strata ]; then
      STRATA_EVIDENCE=$(bash "$_serve" start "$GGUF" "$CTX") || _start_rc=$?
    else
      (
        set -f   # EXTRA is split into words below; a word holding * ? or [ is not replaced by file names
        if [ -n "$_vllm_image" ]; then export A770B_VLLM_IMAGE="$_vllm_image"; fi
        # shellcheck disable=SC2086  # EXTRA is a deliberate word list, expanded unquoted, as in local-build.sh's serve()
        A770B_LIVE_CARD="$A770B_LIVE_CARD" A770B_LIVE_BACKEND="$A770B_LIVE_BACKEND" \
          A770B_LIVE_MODE="$A770B_LIVE_MODE" A770B_LIVE_PROFILE="$A770B_LIVE_PROFILE" \
          KV_K="$KV" KV_V="$KV_V" REASONING="$REAS" THINKING_MODE="$REAS" THINKING_BUDGET="$BUDGET" \
          QUANT="$_q" TOOL_PARSER="$_tool" REASONING_PARSER="$_reason" \
          bash "$_serve" start "$GGUF" "$CTX" $EXTRA
      ) || _start_rc=$?
    fi
    if [ "$_start_rc" != 0 ]; then
      FAIL_RUNG="load"; FAIL_MSG="$(basename "$_serve") failed"
    else
      _ladder_started=1
      if [ "$ENGINE" = strata ]; then
        LADDER_CID=$(bash "$_serve" id) || die "managed Strata instance disappeared after startup"
        serving_pid=$(bash "$_serve" pid 2>/dev/null || true)
      else
        LADDER_CID=$(cat "$A770B_DATA/logs/llamacpp-a770.cid" 2>/dev/null || true)
        serving_pid=""
        if [[ "$LADDER_CID" =~ ^[0-9a-f]{64}$ ]]; then
          serving_pid=$("$A770B_DOCKER" inspect --format '{{.State.Pid}}' "$LADDER_CID" 2>/dev/null || true)
        fi
      fi
      if [[ "${serving_pid:-}" =~ ^[1-9][0-9]*$ ]]; then printf '%s\n' "$serving_pid" > "$HOST_PID_FILE"; fi
      _vram_src=""
      if _vram=$(gpu_used_gib tagged); then
        case "$_vram" in *" "*) _vram_src=${_vram% *}; _vram=${_vram##* } ;; esac
        _vram_val="$_vram"
        _vram_ok=1
      elif [ "${A770B_ALLOW_NO_NVTOP:-0}" = 1 ]; then
        _vram_val=""
        _vram_ok=1
        echo "⚠ VRAM after load: unavailable (A770B_ALLOW_NO_NVTOP=1 — recording null in $NAME)" >&2
      else
        _vram_ok=0
        FAIL_RUNG="load"; FAIL_MSG="VRAM telemetry unavailable after load"
      fi
      if [ "$_vram_ok" = 1 ]; then
        _load=$(T0="$_t0" T1="$(date +%s.%N)" python3 -c 'import os; print(round(float(os.environ["T1"]) - float(os.environ["T0"]), 1))')
        LOAD_JSON="$A770B_DATA/results/${NAME}-load-${DATE}-$$.json"
        python3 - "$LOAD_JSON" "$NAME" "$GGUF" "$CTX" "$_load" "$_vram_val" "$_vram_src" <<'PY'
import json, sys
out, label, gguf, ctx, load_s, vram, source = sys.argv[1:8]
doc = {"label": label, "gguf": gguf, "ctx": int(ctx), "load_s": float(load_s), "vram_gib_after_load": float(vram) if vram else None}
if source:
    doc["vram_source"] = source
with open(out, "w", encoding="utf-8") as fh:
    json.dump(doc, fh)
PY
        BENCH_MODEL_JSON="$LOAD_JSON"
      fi
    fi
  fi
  if [ -z "$FAIL_RUNG" ]; then
    _pp=$(initial_pp || true)
    if [ "$BRING" = attach ] && [ "${A770B_ATTACHED:-}" != 1 ]; then
      FAIL_RUNG="initial-speed"; FAIL_MSG="bring is attach and no server is attached"
    elif [ -z "$_pp" ]; then
      FAIL_RUNG="initial-speed"; FAIL_MSG="no standard prompt size fits the served window ($CTX, far end $FAR_END)"
    else
      tok_rc=0; tok=$(tokenizer_dir "$GGUF") || tok_rc=$?
      if [ "$tok_rc" = 0 ]; then
        echo "▶ rung 2/6 — one llama-benchy call (harness/$SPEED) at prompt size $_pp"
        if ! bash "$here/$SPEED" --base-url "http://$A770B_HOST:$A770B_PORT" --served-model-name "$A770B_ALIAS" --tokenizer "$tok" --pp "$_pp"; then
          FAIL_RUNG="initial-speed"; FAIL_MSG="$SPEED failed"
        fi
      else
        FAIL_RUNG="initial-speed"; FAIL_MSG=$(tokenizer_err_msg "$tok_rc" "$GGUF")
      fi
    fi
  fi
fi
avail_after=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo 2>/dev/null || echo "")
if [ -z "$(cat "$HOST_PID_FILE" 2>/dev/null)" ] && [ "$BRING" = attach ]; then
  serving_pid=""
  if command -v ss >/dev/null 2>&1; then
    serving_pid=$(ss -H -lptn "sport = :$A770B_PORT" 2>/dev/null | sed -nE 's/.*pid=([0-9]+).*/\1/p' | head -1)
  fi
  if [[ "${serving_pid:-}" =~ ^[1-9][0-9]*$ ]] && serving_pid_matches_engine "$serving_pid"; then
    printf '%s\n' "$serving_pid" > "$HOST_PID_FILE"
  else
    echo "⚠ attached listener process does not identify as $ENGINE; serving cgroup will remain unmeasured" >&2
  fi
fi

EVIDENCE_PATH="$STRATA_EVIDENCE"
if [ "$ENGINE" != strata ] && [ -z "$FAIL_RUNG" ] && [ "$BRING" != attach ]; then
  ev_out="$LOGDIR/$NAME.evidence.json"
  ev_container="${LADDER_CID:-${A770B_COMPOSE_PROJECT}-llama-1}"
  if ev_logtext=$("$A770B_DOCKER" logs "$ev_container" 2>&1) \
      && printf '%s\n' "$ev_logtext" | python3 "$here/engine_evidence.py" \
           log --engine "$ENGINE" --log - --model "$GGUF" --out "$ev_out"; then
    python3 - "$here" "$ev_out" "$A770B_DATA/logs/profiling.json" <<'PY' || true
import sys
sys.path.insert(0, sys.argv[1])
import profiling_contract
profiling_contract.merge_receipt_file(sys.argv[2], sys.argv[3])
PY
    EVIDENCE_PATH="$ev_out"
  else
    echo "⚠ could not write serve evidence for $NAME (the container log or engine_evidence.py failed) — continuing" >&2
  fi
fi

# ── rung 3: speed. The server from load stays up. This rung does not stop it.
BENCH_SPEED_JSON=""
if [ -z "$FAIL_RUNG" ]; then
  if [ -z "$PROFILE_NAME" ]; then
    echo "⚠ skipping: the speed rung runs only when given a registry profile name, and $GGUF has no row yet — its speed.bench and the registry's decode_tps/prefill_tps four keys will be empty in this row"
  elif [ "$BRING" = attach ] && [ "${A770B_ATTACHED:-}" != 1 ]; then
    FAIL_RUNG="speed"; FAIL_MSG="bring is attach and no server is attached"
  elif [ "${#SPEED_SIZES[@]}" -eq 0 ]; then
    FAIL_RUNG="speed"; FAIL_MSG="no standard prompt sizes fit the served window ($CTX, far end $FAR_END)"
  else
    tok_rc=0; tok=$(tokenizer_dir "$GGUF") || tok_rc=$?
    if [ "$tok_rc" = 0 ]; then
      echo "▶ rung 3/6 — standard speed ($SPEED, server left up)"
      SPEED_LOG="$LOGDIR/ladder-bench-http-$$.log"
      HTTP_OUT="$A770B_DATA/results/${NAME}-http-$(date +%Y%m%d-%H%M%S).json"
      mapped="${HTTP_OUT%.json}.mapped.json"
      if bash "$here/$SPEED" --base-url "http://$A770B_HOST:$A770B_PORT" --served-model-name "$A770B_ALIAS" --tokenizer "$tok" --save-result "$HTTP_OUT" --pp "${SPEED_SIZES[@]}" 2>&1 | tee "$SPEED_LOG"; then
        [ -f "$mapped" ] && BENCH_SPEED_JSON="$mapped"
      else
        [ -f "$mapped" ] && BENCH_SPEED_JSON="$mapped"
        FAIL_RUNG="speed"; FAIL_MSG="$SPEED failed — see $SPEED_LOG"
      fi
    else
      FAIL_RUNG="speed"; FAIL_MSG=$(tokenizer_err_msg "$tok_rc" "$GGUF")
    fi
  fi
fi

# ── rung 4: the window rung (ctx_sweep.sh). The server from load stays up. No new stop. ─────────────────────
# count() is unmeasured: window and depth are not handed a speed file.
CTX_SWEEP_LOG=""
if [ -z "$FAIL_RUNG" ]; then
  echo "▶ rung 4/6 — window (ctx_sweep.sh at 8000 and $FAR_END)"
  tok_rc=0; tok=$(tokenizer_dir "$GGUF") || tok_rc=$?
  if [ "$tok_rc" = 0 ]; then
    CTX_SWEEP_LOG="$LOGDIR/ladder-ctx-sweep-$$.log"
    SWEEP_ARGS=(--tokenize openai --model "$A770B_ALIAS" --tokenizer "$tok")
    # Those streamed rates are a client clock, not llama.cpp timings.
    ( case "$ENGINE" in vllm|sglang|strata) export A770B_SWEEP_STREAM=1 ;; esac
      bash "$here/ctx_sweep.sh" "${SWEEP_ARGS[@]}" 8000 "$FAR_END" 2>&1 | tee "$CTX_SWEEP_LOG" ); rc=${PIPESTATUS[0]:-$?}
    [ "$rc" = 0 ] || { FAIL_RUNG="window"; FAIL_MSG="ctx_sweep.sh failed (exit $rc) — see $CTX_SWEEP_LOG"; }
  else
    FAIL_RUNG="window"; FAIL_MSG=$(tokenizer_err_msg "$tok_rc" "$GGUF")
  fi
fi

# ── rung 5: the depth probe, once per model and window, now graded — server still up from load ──────────────
DEPTH_LOG=""
if [ -z "$FAIL_RUNG" ]; then
  echo "▶ rung 5/6 — depth probe at $FAR_END (graded: PASS/FAIL per question)"
  DEPTH_LOG="$LOGDIR/ladder-depth-probe-$$.log"
  PROBE_ARGS=(--gen "$GEN")
  run_probe=1
  tok_rc=0; tok=$(tokenizer_dir "$GGUF") || tok_rc=$?
  if [ "$tok_rc" = 0 ]; then
    PROBE_ARGS+=(--tokenize openai --model "$A770B_ALIAS" --tokenizer "$tok")
  else
    FAIL_RUNG="depth-setup"; FAIL_MSG=$(tokenizer_err_msg "$tok_rc" "$GGUF")
    run_probe=0
  fi
  if [ "$run_probe" = 1 ]; then
  bash "$here/depth_probe.sh" "$FAR_END" "${PROBE_ARGS[@]}" 2>&1 | tee "$DEPTH_LOG"; rc=${PIPESTATUS[0]}
  case "$rc" in
    0) ;;
    1) FAIL_RUNG="depth"; FAIL_MSG="the depth probe answered fewer than two of three correctly — see $DEPTH_LOG" ;;
    3) FAIL_RUNG="depth-no-answer"
       FAIL_MSG="the server never answered the depth probe — the prompt was turned down, the connection ended, or a set time limit cut it off. The model was never asked, so this says nothing about its quality at depth; see $DEPTH_LOG" ;;
    *) FAIL_RUNG="depth-setup"; FAIL_MSG="the depth probe could not be set up (exit $rc) — see $DEPTH_LOG" ;;
  esac
  fi
fi

# ── rung 6: the task, under the model's own card line ────────────────────────────────────────────────────────
SUITE_RESULTS_JSON=""
if [ -z "$FAIL_RUNG" ]; then
  echo "▶ rung 6/6 — task (run_suite.sh)"
  RS_ARGS=()
  if [ -n "$PROFILE_NAME" ]; then RS_ARGS=("$PROFILE_NAME" "$SEAT")
  else
    RS_ARGS=(--model "$GGUF" --ctx "$CTX" --kv "$KV" --kv-v "$KV_V" --reasoning "$REAS")
    # run_suite.sh refuses an empty --extra value (${2:?…}), so a bare GGUF with no extra flags must not pass one
    [ -n "$EXTRA" ] && RS_ARGS+=(--extra "$EXTRA")
    [ -n "$BUDGET" ] && RS_ARGS+=(--reasoning-budget "$BUDGET")
    RS_ARGS+=(--timeout "$TIMEOUT" "$SEAT")
  fi
  [ -n "$SUITE" ] && RS_ARGS+=(--suite "$SUITE")
  [ -n "$REVIEWER" ] && RS_ARGS+=(--reviewer "$REVIEWER")
  # a ladder run owns the kit's own scratch seat and replaces it without being asked: a leftover from an earlier
  # run stopped the task rung of all three profiles on 2026-09-09, in under a second, before any model work. A seat
  # the operator named by hand keeps run_suite.sh's guard.
  { [ "$FRESH" = 1 ] || [ "$SEAT_IS_OURS" = 1 ]; } && RS_ARGS+=(--fresh)
  RS_LOG="$LOGDIR/ladder-run-suite-$$.log"
  if [ "$BRING" != attach ] && [ "$ENGINE" != strata ]; then
    A770B_LADDER_RUN=1 bash "$here/$KIT" "${RS_ARGS[@]}" 2>&1 | tee "$RS_LOG"; rc=${PIPESTATUS[0]}
  else
    bash "$here/$KIT" "${RS_ARGS[@]}" 2>&1 | tee "$RS_LOG"; rc=${PIPESTATUS[0]}
  fi
  SUITE_RESULTS_JSON=$(grep -oE '[^ ]+-suite-[0-9]{8}-[0-9]{6}-[0-9]+\.json' "$RS_LOG" | tail -1)
  [ "$rc" = 0 ] || { FAIL_RUNG="task"; FAIL_MSG="run_suite.sh exited $rc — see $RS_LOG"; }
fi

SUITE_JSON=""
if [ -n "$SUITE_RESULTS_JSON" ] && [ -f "$SUITE_RESULTS_JSON" ]; then
  SUITE_JSON=$(python3 "$here/suite_report.py" "$SUITE_RESULTS_JSON" --json 2>/dev/null || true)
fi
stop_host_monitor

# The row is labelled with the instrument the task rung wrote into its results file.
# A missing file, or a file that recorded none, leaves the label empty. The live
# kit/suite.json is not a substitute.
ladder_recorded_instrument() {
  local path="${1:-}"
  if [ -z "$path" ] || [ ! -f "$path" ]; then
    printf '%s' ""
    return 0
  fi
  python3 -c 'import json,sys
try:
    doc=json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    raise SystemExit(0)
value=doc.get("instrument") if isinstance(doc, dict) else None
if isinstance(value, str) and value.strip() and value.strip() != "unknown":
    print(value.strip(), end="")
' "$path"
}
INSTRUMENT=$(ladder_recorded_instrument "${SUITE_RESULTS_JSON:-}")

if [ "$ENGINE" = strata ] && [ -n "${EVIDENCE_PATH:-}" ]; then
  if observed=$(bash "$here/serve_strata.sh" observe "$EVIDENCE_PATH"); then
    EVIDENCE_PATH="$observed"
  else
    echo "⚠ could not capture Strata pinned-host-memory evidence before row rendering" >&2
  fi
fi

# ── the last step: read every rung's own output, compute what no single rung produces (useful_ctx by
# prefill-absorb-v1, memavailable_drop_gb from rung 1's MemAvailable sampling, the speed table — ram_gb_extra
# is never computed here, it is transcribed by hand from the server log's *_Host … buffer size lines at verbosity 4),
# write the ONE ladder results JSON to $OUT, and print
# the REGISTRY ROW to paste. It lives in harness/ladder_row.py, not in a heredoc here, so it can be called: a test
# drives it with a real run's rung outputs, and an operator can re-run it by hand over the artefacts a terminated
# run left behind. Every argument below is this script's own, in this order; the last is the generation timestamp
# the results document is stamped with, which this ladder passes as the current time. Exits 1 if a rung failed.
python3 "$here/ladder_row.py" "$OUT" "$NAME" "$GGUF" "$CTX" "$KV" "$KV_V" "$REAS" "$EXTRA" "$TIMEOUT" "${PROFILE_NAME:-}" \
  "$INSTRUMENT" "$FAR_END" "${avail_before:-}" "${avail_after:-}" \
  "$BENCH_MODEL_JSON" "${BENCH_SPEED_JSON:-}" "${CTX_SWEEP_LOG:-}" "${DEPTH_LOG:-}" \
  "${SUITE_JSON:-}" "${SUITE_RESULTS_JSON:-}" "${FAIL_RUNG:-}" "${FAIL_MSG:-}" "$(date +%Y-%m-%dT%H:%M:%S)" \
  "${EVIDENCE_PATH:-}" "${HOST_BEFORE:-}" "${HOST_AFTER:-}" "${HOST_MEMORY_LOG:-}" "$ENGINE" "$BACKEND"
grc=$?
[ "$grc" = 0 ] && echo "✓ ladder complete" || echo "⛔ ladder incomplete — read the note above" >&2
exit "$grc"
