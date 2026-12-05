#!/usr/bin/env bash
# capture_task.sh — after a build run, capture what the model did for review, then reset the worktree.
#   capture_task.sh <label> <worktree> <build-log>
# Writes $A770B_DATA/results/<label>.task.md: git status, the tracked diff, every new file (the harness's own brief copy
# under Local_Documentation/briefs/ excepted; a path that is a symlink or lies under one is named and left out), the pytest summary the
# model reported INSIDE the run (never re-executed here), the opencode transcript tail, and the server-side timing
# distribution; and <label>.patch, the complete change (tracked diff + every new file) that `local-build.sh verify`
# re-applies to a clean seat to run the tests inside the sandbox. Then resets the worktree to clean. All git here is safe_git: config-driven code paths neutralised,
# because the model owns the tree.
set -euo pipefail
. "$(dirname "$0")/env.sh"; . "$(dirname "$0")/guard.sh"
LABEL="${1:?label}"; WT=$(guard_worktree "${2:?worktree}"); BLOG="${3:?build log}"
[ -f "$BLOG" ] || { echo "⛔ build log not found: $BLOG" >&2; exit 2; }
OUT="$A770B_DATA/results/$LABEL.task.md"; PATCH="$A770B_DATA/results/$LABEL.patch"; TMPLOG=$(mktemp)
trap 'rm -f -- "$TMPLOG" "$TMPLOG.none"' EXIT
# The engine is the one the host recorded. sglang and vllm read the usage file.
# llama.cpp reads the container log. No recorded engine is unmeasured.
# True when this project's container is running, publishes this run's port,
# and that port is on this host: loopback, or the published address itself.
container_is_attached_server(){
  local container="$1" line host
  host="${A770B_HOST:-}"
  line=$("$A770B_DOCKER" inspect --format '{{.State.Running}} {{json .NetworkSettings.Ports}}' "$container" 2>/dev/null) || return 1
  case "$line" in
    true\ *) ;;
    *) return 1 ;;
  esac
  # One binding. Docker prints HostIp before HostPort. A loopback host needs a
  # binding that answers on this machine: an empty address, every interface, or loopback.
  case "${host,,}" in
    127.0.0.1|localhost|::1)
      local ip
      for ip in '' 0.0.0.0 :: 127.0.0.1 ::1; do
        printf '%s\n' "$line" | grep -F -q "{\"HostIp\":\"${ip}\",\"HostPort\":\"${A770B_PORT}\"}" && return 0
      done
      return 1
      ;;
  esac
  printf '%s\n' "$line" | grep -F -q "{\"HostIp\":\"${host}\",\"HostPort\":\"${A770B_PORT}\"}"
}
capture_timings(){
  local usage="$A770B_DATA/logs/usage.json"
  local engine="${A770B_SERVED_ENGINE:-}"
  local container="${A770B_COMPOSE_PROJECT}-llama-1"
  local since_file="$A770B_DATA/logs/run-since"
  local since=""
  case "$engine" in
    strata)
      # Read Strata token counts from the usage tap. Streams without usage are unmeasured.
      if [ "${A770B_ATTACHED:-}" = 1 ]; then echo "engine: strata (attached)"; else echo "engine: strata (managed)"; fi
      python3 "$A770B_PROJECT/harness/engine_record.py" capture --usage "$usage"
      ;;
    sglang|vllm)
      python3 "$A770B_PROJECT/harness/engine_record.py" capture --usage "$usage"
      ;;
    llama.cpp)
      # An attached server is this container only when the container is running,
      # publishes this run's port, and that port is on this host. The stamp is
      # written when the build starts. Without it the log is an older run.
      if [ -f "$since_file" ]; then
        since=$(tr -d '[:space:]' < "$since_file" || true)
      fi
      # No stamp: do not inspect and do not read the log. The log is an older run.
      if [ -z "$since" ] || { [ "${A770B_ATTACHED:-}" = 1 ] && ! container_is_attached_server "$container"; }; then
        python3 "$A770B_PROJECT/harness/engine_record.py" capture --unmeasured
      else
        # llama.cpp writes on the container's stderr; docker logs sends that to this process's stderr.
        # Do not pass a colour-stripping flag: this docker does not accept one, and discarding
        # stderr made a refused flag look like an empty log (C9 s1-frontend, 2026-09-19).
        # The build log is not a count. An empty second file keeps the transcript unread.
        "$A770B_DOCKER" logs --since "$since" "$container" > "$TMPLOG" 2>&1 || true
        : > "$TMPLOG.none"
        python3 "$A770B_PROJECT/harness/engine_record.py" capture "$TMPLOG" "$TMPLOG.none"
      fi
      ;;
    *)
      python3 "$A770B_PROJECT/harness/engine_record.py" capture --unmeasured
      ;;
  esac
}
# a name or link target with a control character is shell-quoted, so it cannot add lines to the report
shown(){ case "$1" in *[[:cntrl:]]*) printf '%q' "$1" ;; *) printf '%s' "$1" ;; esac; }
# the first directory above a path that is now a symlink, in LINKED_DIR
under_link(){
  local rest="$1" dir=""
  while [[ "$rest" == */* ]]; do
    dir+="${rest%%/*}"; rest="${rest#*/}"
    if [ -L "$WT/$dir" ]; then LINKED_DIR="$dir"; return 0; fi
    dir+=/
  done
  return 1
}
# Tracked paths the model turned into a symlink, or retargeted (git's own mode for the worktree side), and tracked paths
# below a directory it turned into one: git lists those as deleted, but they were not deleted. NUL-separated throughout,
# and excluded as literal pathspecs, the linked directory once for all that is below it (git refuses a pathspec beyond
# a symlink). A repository's unchanged symlinks are not in the diff.
LINKS=(); BELOW=(); NOLINKS=(); declare -A linked_dirs=()
while IFS= read -r -d '' meta && IFS= read -r -d '' f; do
  if under_link "$f"; then
    BELOW+=("$f")
    [ -n "${linked_dirs[x$LINKED_DIR]:-}" ] || { linked_dirs[x$LINKED_DIR]=1; NOLINKS+=(":(top,exclude,literal)$LINKED_DIR"); }
    continue
  fi
  case "$meta" in :??????\ 120000\ *) LINKS+=("$f"); NOLINKS+=(":(top,exclude,literal)$f") ;; esac
done < <(safe_git_diff "$WT" --raw -z --no-renames)
# the complete change, untruncated, for `verify`: tracked diff, then each new file as a creation diff (--binary so binary assets round-trip through git apply)
{ safe_git_diff "$WT" --binary -- . "${NOLINKS[@]}"
  safe_git "$WT" ls-files --others --exclude-standard -z | { grep -zvE '^Local_Documentation/briefs/brief-[0-9]{8}-[0-9]{6}\.md$' || true; } | while IFS= read -r -d '' f; do
    [ -L "$WT/$f" ] && continue                                   # a symlink is named in the report, never followed or applied
    safe_git_diff "$WT" --binary --no-index -- /dev/null "$f" || true; done
} > "$PATCH"
# the diff is taken into a file first: piping it into head made git die of SIGPIPE on a diff over 400 lines, and under
# pipefail that aborted the capture before the reset, leaving the seat dirty while the skill reported it clean
DIFF="$A770B_DATA/logs/capture-$LABEL.diff"; safe_git_diff "$WT" -- . "${NOLINKS[@]}" > "$DIFF"
{
echo "# Task capture — $LABEL — $(date -Is)"
echo; echo "## git status (worktree)"; safe_git "$WT" status --porcelain
if [ ${#LINKS[@]} -gt 0 ]; then
  echo; echo "## changed paths that are now symlinks (not read, not in the diff or the patch)"
  for f in "${LINKS[@]}"; do printf -- '- %s — SYMLINK to %s\n' "$(shown "$f")" "$(shown "$(readlink -- "$WT/$f")")"; done
fi
if [ ${#BELOW[@]} -gt 0 ]; then
  echo; echo "## tracked paths now under a symlinked directory (not read, not in the diff or the patch; not deletions)"
  for f in "${BELOW[@]}"; do printf -- '- %s\n' "$(shown "$f")"; done
fi
echo; echo "## diff (tracked, first 400 lines; the complete change is the patch)"; echo '```diff'; head -400 -- "$DIFF"; echo '```'
echo; echo "## new files"
safe_git "$WT" ls-files --others --exclude-standard -z | { grep -zvE '^Local_Documentation/briefs/brief-[0-9]{8}-[0-9]{6}\.md$' || true; } | while IFS= read -r -d '' f; do
  echo; if [ -L "$WT/$f" ]; then echo "### $(shown "$f") — SYMLINK to $(shown "$(readlink -- "$WT/$f")"), not read, not in the patch (the host never follows a link the model made)"; continue; fi
  echo "### $(shown "$f")"; echo '```'; head -200 -- "$WT/$f"; echo '```'; done
echo; echo "## ignored files the run left behind (names only; removed by the reset, never applied by verify)"
safe_git "$WT" ls-files --others --ignored --exclude-standard | grep -vE '^Local_Documentation/briefs/brief-[0-9]{8}-[0-9]{6}\.md$' || echo "none"
echo; echo "## pytest summary as reported by the model inside the run (UNVERIFIED, proven only by verify, NOT re-executed here)"
grep -E '[0-9]+ (passed|failed|error)' "$BLOG" | tail -3 || echo "no pytest summary line in the transcript"
echo; echo "## run specification"
if [ -n "${A770B_SPEC:-}" ] && [ -f "$A770B_SPEC" ]; then
  ( umask 077; cp -- "$A770B_SPEC" "$A770B_DATA/results/$LABEL.spec.json" )
  ECHO=$(cat "$A770B_DATA/logs/last-build.echo.path" 2>/dev/null || true)
  if [ -n "$ECHO" ] && [ -f "$ECHO" ]; then ( umask 077; cp -- "$ECHO" "$A770B_DATA/results/$LABEL.echo.json" ); echo '```json'; cat -- "$ECHO"; echo '```'; else echo "no echo file: the renderer wrote none"; fi
  echo "specification kept as $A770B_DATA/results/$LABEL.spec.json; the echo, what was actually rendered, as $A770B_DATA/results/$LABEL.echo.json"
else
  echo "none: the run had no specification, so the profile is the template's defaults"
fi
echo; echo "## opencode transcript tail"; echo '```'; { grep -vE '^\s*$' "$BLOG" || true; } | tail -30 | cut -c1-300; echo '```'
echo; echo "## server-side timings during the run"
capture_timings
echo; echo "## sandbox oom"
# An early stop can leave this run without an OOM record.
# Capture reports not recorded when the record is absent or unreadable.
if [ -f "$A770B_DATA/logs/sandbox-oom.json" ] && [ ! -L "$A770B_DATA/logs/sandbox-oom.json" ]; then
  python3 -I -B -c 'import json,sys
try:
    body = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    raise SystemExit(1)
if not isinstance(body, dict):
    raise SystemExit(1)
print(body.get("oom", "unknown"))' \
    "$A770B_DATA/logs/sandbox-oom.json" 2>/dev/null || echo "not recorded"
else
  echo "not recorded"
fi
# The label is read from the lock at capture time. It is not stored on the live server.
if [ -n "${PROFILE:-}" ]; then
  echo
  echo "## engine"
  _engine_label=$(python3 -B "$A770B_PROJECT/harness/engine_check.py" labels --profile "$PROFILE" --running-image "${A770B_RUNNING_IMAGE:-}" --strata-commit "${A770B_STRATA_COMMIT:-}" 2>/dev/null || true)
  if [ -n "$_engine_label" ]; then
    printf '%s\n' "$_engine_label"
  else
    echo "none"
  fi
fi
} > "$OUT" 2>&1
rm -f -- "$TMPLOG"
rm -f -- "$DIFF"
echo "captured → $OUT ($(wc -l < "$OUT") lines) · patch $PATCH ($(wc -l < "$PATCH") lines)"
reset_worktree "$WT"
