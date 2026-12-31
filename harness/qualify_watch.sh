#!/usr/bin/env bash
# qualify_watch.sh <jobdir> <container-id-file> — stall and driver watch.
# A run is in flight only when guard.sh run_pid_alive says so. Speed never
# stops a run, and a stage wall only logs a warning. A770B_WATCH_BACKSTOP_S
# (seconds, unset: none) lets a caller stop a progressing run that has written
# nothing for that long. Test hooks are programs.
set -u
umask 077
job=${1:?job directory}
cidfile=${2:?container id file}
here=$(cd "$(dirname "$0")" && pwd)
# Variables below come from env.sh. The shell follows that source.
source "$here/env.sh" || exit 2
source "$here/guard.sh"
exec 7>&- 9>&- || true

poll=${WD_POLL:-60}
check_limit_vars A770B_WATCH_BACKSTOP_S || exit 2
backstop=${A770B_WATCH_BACKSTOP_S:-0}
dk=${WD_DOCKER:-${A770B_DOCKER:-docker}}
logs=${WD_LOGDIR:-$A770B_DATA/logs}
py=(python3 "$here/qualify_lib.py")
scan=(python3 "$here/qualify_scan.py")

is_running() {
  if [ -n "${WD_RUNNING_BIN:-}" ]; then
    "$WD_RUNNING_BIN"
    return
  fi
  run_pid_alive "${WD_RUNPID:-$A770B_DATA/logs/run.pid}" >/dev/null
}

do_stop() {
  if [ -n "${WD_STOP_BIN:-}" ]; then
    "$WD_STOP_BIN"
    return
  fi
  bash "$A770B_PROJECT/skills/local-build/scripts/local-build.sh" stop-run
}

say() {
  if [ -L "$job/watchdog.log" ] || [ -L "$job" ]; then
    return 0
  fi
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$job/watchdog.log"
}

record_trip() {
  local rule=$1
  shift
  printf '%s\n' "$*" | "${py[@]}" status-merge --job "$job" --trip-rule "$rule" >/dev/null
}

trip_stage() {
  local rule=$1
  shift
  say "TRIP: $*"
  if [ ! -L "$job/watchdog-trips.log" ] && [ ! -L "$job" ]; then
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$job/watchdog-trips.log"
  fi
  record_trip "$rule" "$*"
  if [ -L "$job/watchdog.log" ] || [ -L "$job" ]; then
    do_stop >/dev/null 2>&1 || true
  else
    do_stop >> "$job/watchdog.log" 2>&1 || true
  fi
  [ "${WD_NOFINALSLEEP:-0}" = 1 ] || sleep 90
}

trip_driver() {
  local line=$1 pid="" start="" now=""
  # stop-run first, then the recorded suite pid. The 90s post-stop sleep is not
  # waited here: the suite child must be signalled as soon as stop-run returns.
  if [ -L "$job" ] || [ -L "$job/DRIVER_ERROR" ] || [ -L "$job/SUITE_SKIP" ]; then
    say "refusing a symlink driver marker"
    return 0
  fi
  printf '%s\n' "$line" > "$job/DRIVER_ERROR"
  printf '1\n' > "$job/SUITE_SKIP"
  if [ -f "$job/suite.pid" ] && [ ! -L "$job/suite.pid" ]; then
    pid=$(tr -d '[:space:]' < "$job/suite.pid" 2>/dev/null || true)
    if [ -f "$job/suite.start" ] && [ ! -L "$job/suite.start" ]; then
      start=$(tr -d '[:space:]' < "$job/suite.start" 2>/dev/null || true)
    fi
  fi
  say "TRIP: fresh engine/driver error: $line"
  if [ ! -L "$job/watchdog-trips.log" ] && [ ! -L "$job" ]; then
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "fresh engine/driver error: $line" >> "$job/watchdog-trips.log"
  fi
  record_trip "driver" "fresh engine/driver error: $line"
  if [ -L "$job/watchdog.log" ] || [ -L "$job" ]; then
    do_stop >/dev/null 2>&1 || true
  else
    do_stop >> "$job/watchdog.log" 2>&1 || true
  fi
  if [ -n "$pid" ] && [ -n "$start" ]; then
    now=$("${py[@]}" starttime "$pid" 2>/dev/null || true)
    if [ "$now" = "$start" ]; then
      kill -TERM "$pid" 2>/dev/null || true
    fi
  fi
}

# llama.cpp prints nothing while a long reply decodes. Its token and decode counters still move.
token_counters() {
  {
    if [ -n "${WD_METRICS_BIN:-}" ]; then
      "$WD_METRICS_BIN"
    else
      a770b_curl -sf --max-time 10 "http://$A770B_HOST:$A770B_PORT/metrics"
    fi
  } 2>/dev/null | grep -E '^llamacpp:(prompt_tokens_total|tokens_predicted_total|n_decode_total)[ {]' || true
}

now_s() {
  if [ -n "${WD_NOWFILE:-}" ]; then
    cat "$WD_NOWFILE"
  else
    date +%s
  fi
}

jget() {
  printf '%s' "$1" | python3 -c 'import json,sys; v=json.load(sys.stdin).get(sys.argv[1]); print("" if v is None else v)' "$2"
}

log_epoch() {
  local base stamp d8 h6
  base=$(basename "$1")
  stamp=$(printf '%s\n' "$base" | sed -n 's/^build-\([0-9]\{8\}\)-\([0-9]\{6\}\).*/\1 \2/p')
  [ -n "$stamp" ] || return 1
  d8=${stamp%% *}
  h6=${stamp#* }
  date -d "${d8:0:4}-${d8:4:2}-${d8:6:2} ${h6:0:2}:${h6:2:2}:${h6:4:2}" +%s
}

last_ts=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
stall=0
inflight_l=0
last_counters=""
engine=""
polls=0
lastedit_t=$(now_s)
progress_t=$lastedit_t
prev_newest=""
lastedits=-1
warned2=""
warned4=""
tripped_log=""
prev_cid=""
# A Strata job has no container: no cid file is read and no docker logs are run.
job_engine=""
if [ -f "$job/plan.json" ] && [ ! -L "$job/plan.json" ]; then
  job_engine=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("engine") or "")' "$job/plan.json" 2>/dev/null || true)
fi
[ "$job_engine" != strata ] || say "Strata engine logs are not scanned"

while [ -e "$job/WATCH" ]; do
  if [ -n "${QUALIFY_WATCH_PARENT:-}" ]; then
    kill -0 "$QUALIFY_WATCH_PARENT" 2>/dev/null || break
  fi
  [ "${WD_NOSLEEP:-0}" = 1 ] || sleep "$poll"
  polls=$((polls + 1))
  [ -z "${WD_MAX_POLLS:-}" ] || [ "$polls" -le "$WD_MAX_POLLS" ] || break
  t=$(now_s)
  if is_running >/dev/null 2>&1; then
    newest=""
    if [ -f "$logs/last-build.log.path" ]; then
      newest=$(head -n 1 "$logs/last-build.log.path" 2>/dev/null || true)
      [ -f "$newest" ] || newest=""
    fi
    if [ -z "$newest" ]; then
      newest=$(ls -t "$logs"/build-*.log 2>/dev/null | head -n 1 || true)
    fi
    if [ -z "${QUALIFY_STAGE_START:-}" ] && [ -f "$job/stage-start" ] && [ ! -L "$job/stage-start" ]; then
      QUALIFY_STAGE_START=$(tr -d '[:space:]' < "$job/stage-start" 2>/dev/null || true)
    fi
    if [ -n "$newest" ] && [ -n "${QUALIFY_STAGE_START:-}" ]; then
      stamp=$(log_epoch "$newest" || true)
      if [ -n "$stamp" ] && [ "$stamp" -lt "$QUALIFY_STAGE_START" ]; then
        newest=""
      fi
    fi
    if [ -n "$newest" ]; then
      if [ "$newest" != "$prev_newest" ]; then
        prev_newest=$newest
        lastedits=-1
        lastedit_t=$t
      fi
      stamp=$(log_epoch "$newest" || true)
      if [ -n "$stamp" ]; then
        w=$((t - stamp))
        if [ "$w" -ge 7200 ] && [ "$warned2" != "$newest" ]; then
          warned2=$newest
          say "WARN: stage wall over 2 h (no stop): $newest"
        fi
        if [ "$w" -ge 14400 ] && [ "$warned4" != "$newest" ]; then
          warned4=$newest
          say "WARN: stage wall over 4 h (no stop): $newest"
        fi
      fi
      clean=$(sed 's/\x1b\[[0-9;]*m//g' "$newest")
      edits=$(printf '%s\n' "$clean" | grep -c -E '^← ' || true)
      if [ "$edits" != "$lastedits" ]; then
        lastedits=$edits
        lastedit_t=$t
      fi
      rep=$(printf '%s\n' "$clean" | awk '/^[A-Z][a-z]/ && NF>=6' | sort | uniq -c | sort -rn | head -n 1 | awk '{print $1+0}')
      if [ "${rep:-0}" -ge 8 ] && [ $((t - lastedit_t)) -ge 900 ] && [ "$newest" != "$tripped_log" ]; then
        tripped_log=$newest
        trip_stage "prose" "8+ identical prose lines (x$rep), no Write/Edit for 15 min: $newest"
        stall=0
        continue
      fi
      if [ "$backstop" -gt 0 ] && [ $((t - lastedit_t)) -ge "$backstop" ] && [ $((t - progress_t)) -lt 1800 ] && [ "$newest" != "$tripped_log" ]; then
        tripped_log=$newest
        trip_stage "backstop" "no Write/Edit for ${backstop}s (A770B_WATCH_BACKSTOP_S) while the engine was still progressing: $newest"
        stall=0
        continue
      fi
    fi
    cid=""
    phase=""
    if [ -f "$job/status.json" ] && [ ! -L "$job/status.json" ]; then
      phase=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("phase") or "")' "$job/status.json" 2>/dev/null || true)
    fi
    # Warm-reuse runs keep the phase 3 container/server into phase 5.
    # On non-reuse runs, phase 5 starts a new container and $cidfile is dead.
    if [ "$job_engine" != strata ] && [ "$phase" = suite ] && [ "${A770B_QUALIFY_STUB:-}" != 1 ] && ! command -v a770b-qualify-serve >/dev/null 2>&1; then
      live="$A770B_DATA/logs/llamacpp-a770.cid"
      if [ -f "$live" ] && [ ! -L "$live" ]; then
        cid=$(tr -d '[:space:]' < "$live" 2>/dev/null || true)
      fi
    fi
    if [ "$job_engine" != strata ] && [ -z "$cid" ] && [ -f "$cidfile" ] && [ ! -L "$cidfile" ]; then
      cid=$(tr -d '[:space:]' < "$cidfile" 2>/dev/null || true)
    fi
    if [ -n "$cid" ]; then
      if [ "$cid" != "$prev_cid" ]; then
        prev_cid=$cid
        inflight_l=0
        last_counters=""
        stall=0
        last_ts=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
      fi
      res=$("$dk" logs --timestamps --since "$last_ts" "$cid" 2>&1 | "${scan[@]}" "$last_ts")
      fresh=$(jget "$res" last_ts)
      # An empty scan must not rewind --since and replay old lines.
      [ -n "$fresh" ] && last_ts=$fresh
      err=$(jget "$res" error)
      if [ -n "$err" ]; then
        trip_driver "$err"
        stall=0
        inflight_l=0
        continue
      fi
      nl=$(jget "$res" new_lines)
      clk=$(jget "$res" clock)
      [ -z "$clk" ] || engine=$clk
      zi=$(jget "$res" zero_inflight)
      mi=$(jget "$res" moving_inflight)
      la=$(jget "$res" launches)
      re=$(jget "$res" releases)
      inflight_l=$((inflight_l + la - re))
      [ "$inflight_l" -ge 0 ] || inflight_l=0
      verdict=idle
      if [ "$engine" = vllm ]; then
        if [ "${mi:-0}" -gt 0 ]; then
          verdict=moving
        elif [ "${zi:-0}" -gt 0 ]; then
          verdict=stalled
        fi
      else
        if [ "$inflight_l" -gt 0 ]; then
          counters=$(token_counters)
          moved=0
          if [ -n "$counters" ]; then
            [ -z "$last_counters" ] || [ "$counters" = "$last_counters" ] || moved=1
            last_counters=$counters
          fi
          if [ "${nl:-0}" -gt 0 ] || [ "$moved" = 1 ]; then
            verdict=moving
          else
            verdict=stalled
          fi
        else
          last_counters=""
        fi
      fi
      case "$verdict" in
        stalled) stall=$((stall + 1)) ;;
        *) stall=0 ;;
      esac
      if [ "$verdict" = moving ]; then
        progress_t=$t
      fi
      say "poll: new-lines=${nl:-0} engine=${engine:-?} inflight=$inflight_l verdict=$verdict stall=$stall"
      if [ "$stall" -ge 10 ]; then
        trip_stage "stall" "zero-progress stall: request in flight, no engine output and no token counter moved for 10 consecutive polls"
        stall=0
        inflight_l=0
      fi
    fi
  else
    stall=0
    inflight_l=0
    last_ts=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
  fi
done
say "watchdog exit"
