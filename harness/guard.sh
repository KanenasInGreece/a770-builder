#!/usr/bin/env bash
# guard.sh — shared guards for the builder harness (sourced, never executed). Needs env.sh sourced first.
# Canonical refusal of protected checkouts, worktree validation, verified pids, run lock, safe host-side git,
# VRAM readings that refuse to fail open, the built-in budget gate.

# guard_path_policy <path> — THE PATH POLICY, and its only home: the trees this harness must never remove, replace
# or write over. It judges a path ALONE — whether or not it exists, and whether or not it is a git tree — which is
# what lets it run BEFORE the destructive operation rather than after it. That ordering is the point: run_suite.sh's
# --fresh removal and both of its seat exports delete the seat path outright, and until this function existed the
# only check was guard_worktree, which cannot run that early (it also proves the path is a self-contained clone —
# false by construction for a seat about to be created, and for the kit seat, which is an export, not a clone).
# guard_worktree now calls this and keeps its clone checks on top, so both callers enforce one rule.
# Echoes the resolved path on success; exits 2 on any refusal.
# _paths_overlap <canon_a> <canon_b> — true when two canonical paths are identical or either is an ancestor of the other.
_paths_overlap(){
  local a="$1" b="$2"
  [ "$a" = "$b" ] && return 0
  [ "$a" = "/" ] || [ "$b" = "/" ] && return 0
  case "$a" in "$b"/*) return 0 ;; esac
  case "$b" in "$a"/*) return 0 ;; esac
  return 1
}

# _path_is_inside <canon_path> <canon_parent> — true when canon_path equals or is inside canon_parent.
_path_is_inside(){
  local p="$1" parent="$2"
  [ "$p" = "$parent" ] && return 0
  [ "$parent" = "/" ] && return 0
  case "$p" in "$parent"/*) return 0 ;; esac
  return 1
}

guard_path_policy(){
  local p="$1" real r r_real prot prot_real
  [ -n "$A770B_REFUSE" ] || { echo "⛔ A770B_REFUSE is empty — list the live checkouts this seat must never touch (colon-separated) in builder.env before running" >&2; exit 2; }
  [ -n "$p" ] || { echo "⛔ empty path" >&2; exit 2; }
  # -m, not -e: a path that does not exist yet is still judged (every component that DOES exist is still resolved
  # through its symlinks, so a link planted where the seat will be cannot point the removal somewhere else)
  real=$(realpath -m -- "$p" 2>/dev/null) || { echo "⛔ cannot resolve path: $p" >&2; exit 2; }
  local IFS=':'; for r in $A770B_REFUSE; do
    [ -n "$r" ] || continue
    r_real=$(realpath -m -- "$r" 2>/dev/null) || continue
    if _path_is_inside "$real" "$r_real"; then
      echo "⛔ refusing: $p resolves to a protected live checkout ($r_real)" >&2; exit 2
    elif _path_is_inside "$r_real" "$real"; then
      echo "⛔ refusing: $p is an ancestor of a protected live checkout ($r_real)" >&2; exit 2
    fi
  done; unset IFS
  # the agent homes, the operator's configuration and keys, and the harness's own project directory.
  # Canonical overlap in either direction is refused so an ancestor (e.g. $HOME or /) can never wipe a protected tree.
  for prot in \
    "$HOME/.claude" "$HOME/.grok" "$HOME/.codex" "$HOME/.gemini" \
    "$HOME/.config" "$HOME/.ssh" "$A770B_PROJECT" \
    "${A770B_DATA:+$A770B_DATA/logs}" "${A770B_DATA:+$A770B_DATA/results}" \
    "${A770B_DATA:+$A770B_DATA/hidden}" "${A770B_DATA:+$A770B_DATA/seat-cache}" \
    "${A770B_HIDDEN_ROOT:-}"
  do
    [ -n "$prot" ] || continue
    prot_real=$(realpath -m -- "$prot" 2>/dev/null) || continue
    if _path_is_inside "$real" "$prot_real"; then
      echo "⛔ refusing: $real is an agent home, operator ground, harness state or the harness itself ($prot_real)" >&2; exit 2
    elif _path_is_inside "$prot_real" "$real"; then
      echo "⛔ refusing: $real is an ancestor of an agent home, operator ground, harness state or the harness itself ($prot_real)" >&2; exit 2
    fi
  done
  printf '%s\n' "$real"
}

# guard_worktree <path> — echoes the canonical path on success; exits 2 on any refusal.
guard_worktree(){
  local wt="$1" real top
  [ -n "$A770B_REFUSE" ] || { echo "⛔ A770B_REFUSE is empty — list the live checkouts this seat must never touch (colon-separated) in builder.env before running" >&2; exit 2; }
  [ -n "$wt" ] || { echo "⛔ empty worktree path" >&2; exit 2; }
  real=$(realpath -e -- "$wt" 2>/dev/null) || { echo "⛔ worktree does not exist: $wt" >&2; exit 2; }
  # the path policy first, in its one home; everything below it is the clone check this function adds on top
  guard_path_policy "$real" >/dev/null
  [ ! -L "$real/.git" ] || { echo "⛔ $real/.git is a symlink — the seat's repository metadata must be its own" >&2; exit 2; }
  [ -d "$real/.git" ] || { echo "⛔ $real is not a self-contained git clone (needs a .git DIRECTORY; linked worktrees of a live checkout are refused)" >&2; exit 2; }
  top=$(git -c core.fsmonitor= -c core.hooksPath=/dev/null -C "$real" rev-parse --show-toplevel 2>/dev/null | xargs -r realpath -e 2>/dev/null || true)
  [ -n "$top" ] || { echo "⛔ $real is not inside a git working tree" >&2; exit 2; }
  gitdir=$(git -c core.fsmonitor= -c core.hooksPath=/dev/null -C "$real" rev-parse --absolute-git-dir 2>/dev/null | xargs -r realpath -e 2>/dev/null || true)
  [ "$gitdir" = "$real/.git" ] || { echo "⛔ $real's repository metadata resolves to $gitdir, not to its own .git" >&2; exit 2; }
  [ "$top" = "$real" ] || { echo "⛔ $real is a subdirectory of a worktree ($top); pass the worktree root" >&2; exit 2; }
  # $top needs no separate policy pass: the line above has just proved it is $real, which the policy already judged.
  printf '%s\n' "$real"
}

# guard_seat_config <worktree> — exits 2 when the seat root holds a path OpenCode 1.19.6 reads as project
# configuration. Its permission rules, agents, plugins, tools, MCP servers and providers there outrank the profile in
# OPENCODE_CONFIG. Called by every script that launches OpenCode, before it starts anything. OPENCODE_DISABLE_PROJECT_CONFIG
# is not the answer: it also drops the repository's AGENTS.md.
guard_seat_config(){
  local wt="$1" name
  for name in opencode.json opencode.jsonc .opencode; do
    [ -e "$wt/$name" ] || [ -L "$wt/$name" ] || continue
    echo "⛔ refusing: $wt/$name exists. OpenCode reads it as project configuration, which overrides the harness's permission rules and can load code. Remove it from the seat, or from the repository the seat is cloned from; local-build.sh reset removes an untracked one" >&2
    exit 2
  done
}

# safe_git <worktree> <args…> — host-side git against a tree the sandboxed model can write to. Every config-driven
# code path is neutralised on the command line (review finding: a model-written .git/config would otherwise run on the
# host at the next `git status`); the sandbox additionally mounts .git/config, .git/hooks and .git/info read-only.
# Diffs go through safe_git_diff, which adds --no-ext-diff --no-textconv (an empty diff.external would itself mean "run an
# empty command", so the external-diff path is closed per call, not by config).
safe_git(){ local wt="$1"; shift; GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null GIT_TERMINAL_PROMPT=0 \
  git -c core.fsmonitor= -c core.pager=cat -c core.hooksPath=/dev/null -c core.sshCommand=/bin/false -c credential.helper= \
      -c filter.lfs.smudge= -c filter.lfs.clean= -c filter.lfs.process= -c filter.lfs.required=false \
      -c core.editor=/bin/false -c core.askPass=/bin/false -c protocol.allow=never -C "$wt" "$@"; }

# safe_git_diff <worktree> <args…> — a diff with every external program disabled.
safe_git_diff(){ local wt="$1"; shift; safe_git "$wt" diff --no-ext-diff --no-textconv "$@"; }

# seat_dirty <worktree> — lists everything in the seat that is not committed, INCLUDING ignored files (a model can plant
# a .venv, a CLAUDE.md or an agent settings file that the plain status never shows). Ignored files are listed one by one
# (status would collapse an ignored directory), and only the harness's own brief copies, Local_Documentation/briefs/brief-<stamp>.md,
# are exempt — by exact name, in the status output and among ignored files alike, so nothing else can hide in that directory.
seat_dirty(){ { safe_git "$1" status --porcelain --untracked-files=all 2>/dev/null | grep -vE '^\?\? Local_Documentation/briefs/brief-[0-9]{8}-[0-9]{6}\.md$'; safe_git "$1" ls-files --others --ignored --exclude-standard 2>/dev/null | grep -vE '^Local_Documentation/briefs/brief-[0-9]{8}-[0-9]{6}\.md$' | sed 's/^/!! /'; } || true; }

# reset_worktree <worktree> — discard everything the model did in the seat: tracked changes, untracked AND ignored files
# (-x; an operator's own ignored files in the seat go too — keep no state there), keeping only Local_Documentation/briefs.
# Every call is safe_git because the model owned the tree.
reset_worktree(){ local wt="$1"
  safe_git "$wt" checkout -- . 2>/dev/null || true
  # a briefs path that is not a real directory (a symlink the model left) goes first: git clean's exemption would keep it
  [ -L "$wt/Local_Documentation/briefs" ] && rm -f -- "$wt/Local_Documentation/briefs"
  [ -L "$wt/Local_Documentation" ] && rm -f -- "$wt/Local_Documentation"
  safe_git "$wt" clean -fdxq -e /Local_Documentation/briefs 2>/dev/null || true
  # git clean leaves an untracked directory that is itself a repository. An untracked OpenCode configuration path
  # (guard_seat_config) must not outlive the run that wrote it, whatever it holds.
  local name tracked
  for name in opencode.json opencode.jsonc .opencode; do
    [ -d "${wt:?}/.git" ] || break
    tracked=$(safe_git "$wt" ls-files -- "$name" 2>/dev/null) || continue
    [ -n "$tracked" ] || rm -rf -- "${wt:?}/$name"
  done
  # the briefs directory keeps only the harness's own copies; anything else planted there goes with the rest
  [ -d "$wt/Local_Documentation/briefs" ] && find "$wt/Local_Documentation/briefs" -mindepth 1 -regextype posix-extended ! -regex '.*/brief-[0-9]{8}-[0-9]{6}\.md' -exec rm -rf -- {} + 2>/dev/null
  echo "worktree reset: $(seat_dirty "$wt" | wc -l) entries remain"
}

# patch_symlinks <worktree> <patch> — apply the patch to a throwaway copy of the index, so the answer is git's own
# reading of it, whatever its headers say. Prints each path it would leave as a new or changed symlink (mode 120000),
# quoted. Returns 0 for none, 1 for some, 2 when the patch could not be applied there. The seat is not written.
patch_symlinks(){
  local wt="$1" patch tmp rc=0
  patch=$(realpath -e -- "$2") || return 2
  tmp=$(mktemp -d) || return 2
  (
    export GIT_INDEX_FILE="$tmp/index" GIT_OBJECT_DIRECTORY="$tmp/objects" GIT_ALTERNATE_OBJECT_DIRECTORIES="$wt/.git/objects"
    mkdir "$tmp/objects" || exit 2
    [ ! -f "$wt/.git/index" ] || cp -- "$wt/.git/index" "$tmp/index" || exit 2
    safe_git "$wt" ls-files -s -z > "$tmp/before" && safe_git "$wt" apply --cached "$patch" \
      && safe_git "$wt" ls-files -s -z > "$tmp/after" || exit 2
    python3 -I -B -c 'import sys
read = lambda p: open(p, "rb").read().split(b"\0")
before = set(read(sys.argv[1]))
links = [r.split(b"\t", 1)[1] for r in read(sys.argv[2]) if r.startswith(b"120000 ") and r not in before]
for path in links:
    print(repr(path.decode("utf-8", "backslashreplace")))
sys.exit(1 if links else 0)' "$tmp/before" "$tmp/after"
  ) || rc=$?
  rm -rf -- "${tmp:?}"
  [ "$rc" -le 1 ] || rc=2
  return "$rc"
}

# llama_pid_alive <pidfile> — prints the pid only if it is alive AND is a llama-server process.
llama_pid_alive(){
  local pf="$1" pid comm
  [ -f "$pf" ] || return 1
  pid=$(cat "$pf" 2>/dev/null); [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  comm=$(cat "/proc/$pid/comm" 2>/dev/null || true)
  [ "$comm" = "llama-server" ] || return 1
  printf '%s\n' "$pid"
}

# run_pid_alive <pidfile> — prints the pid only if it is alive AND is this harness's run leader.
# With a caller fence the leader's comm is timeout. With no clock it is the sandbox (bash sandbox_run.sh)
# or unconfined opencode. The cmdline must name sandbox_run.sh or opencode run. A stale or foreign pid is refused.
run_pid_alive(){
  local pf="$1" pid comm cmdline
  [ -f "$pf" ] || return 1
  pid=$(cat "$pf" 2>/dev/null); [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  comm=$(cat "/proc/$pid/comm" 2>/dev/null || true)
  cmdline=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
  case "$cmdline" in *sandbox_run.sh*|*"opencode run"*) : ;; *) return 1;; esac
  if ! run_lead_pid "$pid"; then
    case "$comm" in timeout|bash|opencode|sandbox_run.sh) : ;; *) return 1;; esac
  fi
  printf '%s\n' "$pid"
}

# run_lead_pid <pid> — true only when <pid> is THIS project's harness/run_lead.py (the leader build_local.sh starts).
# Two forms, and no other: python3 <abs-script> <--|--timeout>, and python3 -I -B <abs-script> <--|--timeout>.
# The script argument is that exact file by absolute path. That leader records a stop itself (it exits
# 128+signal whatever the worker does), so stop-run may rely on either form.
run_lead_pid(){
  local pid="$1" comm want got script delim
  local -a argv=()
  comm=$(cat "/proc/$pid/comm" 2>/dev/null) || return 1
  case "$comm" in python3|python3.[0-9]*) : ;; *) return 1;; esac
  mapfile -d '' -t argv < "/proc/$pid/cmdline" 2>/dev/null || return 1
  if [ "${argv[1]:-}" = -I ] && [ "${argv[2]:-}" = -B ]; then
    script="${argv[3]:-}"
    delim="${argv[4]:-}"
  else
    script="${argv[1]:-}"
    delim="${argv[2]:-}"
  fi
  case "$script" in /*) : ;; *) return 1;; esac
  case "$delim" in --|--timeout) : ;; *) return 1;; esac
  want=$(realpath -e -- "$A770B_PROJECT/harness/run_lead.py" 2>/dev/null) || return 1
  got=$(realpath -e -- "$script" 2>/dev/null) || return 1
  [ "$got" = "$want" ]
}

# run_owner_pid <leader-pid> <owner-pid> — true only when <owner-pid> is a build_local.sh that supports stop-run's
# USR1 owner channel, positively: it is bash running THIS project's harness/build_local.sh as its script (argv[1],
# by realpath — an argument naming the file elsewhere on the line does not count), the leader's own environment
# declares it (A770B_RUN_OWNER_PID=<owner-pid>, which only a protocol-aware build_local.sh exports), and the
# kernel shows a USR1 handler installed (SigCgt). A legacy owner has no handler, and USR1's default action would
# kill it; an unrelated parent is not declared. Anything unreadable is "not verified".
run_owner_pid(){
  local leader="$1" owner="$2" comm want got cgt
  local -a argv=()
  [[ "$leader" =~ ^[1-9][0-9]*$ ]] && [[ "$owner" =~ ^[1-9][0-9]*$ ]] && [ "$owner" != 1 ] || return 1
  comm=$(cat "/proc/$owner/comm" 2>/dev/null) || return 1
  [ "$comm" = bash ] || return 1
  mapfile -d '' -t argv < "/proc/$owner/cmdline" 2>/dev/null || return 1
  [ "${#argv[@]}" -ge 2 ] || return 1
  case "${argv[0]}" in bash|*/bash) : ;; *) return 1;; esac
  case "${argv[1]}" in /*) : ;; *) return 1;; esac
  want=$(realpath -e -- "$A770B_PROJECT/harness/build_local.sh" 2>/dev/null) || return 1
  got=$(realpath -e -- "${argv[1]}" 2>/dev/null) || return 1
  [ "$got" = "$want" ] || return 1
  tr '\0' '\n' < "/proc/$leader/environ" 2>/dev/null | grep -qx "A770B_RUN_OWNER_PID=$owner" || return 1
  cgt=$(sed -n 's/^SigCgt:[[:space:]]*//p' "/proc/$owner/status" 2>/dev/null) || return 1
  [[ "$cgt" =~ ^[0-9a-fA-F]+$ ]] || return 1
  (( (16#$cgt >> 9) & 1 ))                                       # bit 9 is SIGUSR1 (10)
}

# _recorded_worker_group_pid <file> — print the pid from run_lead.py's worker-group file, or return 1.
# The file is one line "<pid> <starttime>". The pid must still exist, lead its own process group, and
# still have that start time (proc(5) field 22, the 20th field after the comm). A recycled pid fails the
# start time. A symlink is not read. This is the guard; it signals nothing.
_recorded_worker_group_pid(){
  local file="${1:-}" line pid start extra stat
  local -a fields=()
  [ -n "$file" ] && [ ! -L "$file" ] && [ -f "$file" ] || return 1
  IFS= read -r line < "$file" || return 1
  [ -n "$line" ] || return 1
  read -r pid start extra <<< "$line" || return 1
  [ -n "$pid" ] && [ -n "$start" ] && [ -z "$extra" ] || return 1
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
  [[ "$start" =~ ^[0-9]+$ ]] || return 1
  [ -r "/proc/$pid/stat" ] || return 1
  stat=$(cat "/proc/$pid/stat" 2>/dev/null) || return 1
  stat=${stat##*)}                                             # drop the comm, which may itself contain spaces or ')'
  read -ra fields <<< "$stat" || return 1
  [ "${#fields[@]}" -ge 20 ] || return 1
  [ "${fields[2]}" = "$pid" ] || return 1                      # pgrp: it leads the group a signal to -pid reaches
  [ "${fields[19]}" = "$start" ] || return 1                   # starttime: not a pid reused since the file was written
  printf '%s\n' "$pid"
}

# signal_recorded_worker_group <file> — the one helper build_local.sh and stop-run both use.
# The identity is checked once, before TERM. A member that is not the recorded pid can survive that TERM
# (the recorded pid exits and is reaped, and the old re-check then returned without a KILL). After TERM,
# poll the group itself: kill -0 -- -pid. A pgid is not reused while any member lives. KILL that group if
# it is still there. Nothing is signalled by process name. A live run_lead.py leader forwards its own TERM.
signal_recorded_worker_group(){
  local file="${1:-}" pid i
  pid=$(_recorded_worker_group_pid "$file") || return 1
  echo "▶ recorded worker group $pid matches $file; signaling that group" >&2
  kill -s TERM -- "-$pid" 2>/dev/null || true
  i=0
  while [ "$i" -lt 10 ]; do
    kill -0 -- "-$pid" 2>/dev/null || return 0                 # no member of that group is left
    sleep 0.05
    i=$((i + 1))
  done
  kill -0 -- "-$pid" 2>/dev/null || return 0
  kill -s KILL -- "-$pid" 2>/dev/null || return 1
}

# A start that waits for a model load has no time limit and holds the card lock, so it records itself in
# logs/start-wait ("pid starttime") and stop / stop-run ask it to end by writing the same line to
# start-wait.stop. The waiter reads that and cleans up what it started; start-wait.ended holds its line and then
# asked, clean or unclean. The asker takes no lock, signals nothing and runs no docker; a line that does not name the
# live waiter is ignored.
# Fields of /proc/<pid>/stat after the command name: state first, starttime twentieth.
_proc_identity(){
  sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | awk '$1 != "Z" && $1 != "X" {print $20}'
}
_start_wait_write(){ # <file> <line> — by rename, so a symlink at the name is replaced, never followed
  local tmp
  tmp=$(mktemp "$A770B_DATA/logs/.start-wait.XXXXXX") && printf '%s\n' "$2" > "$tmp" && mv -f -- "$tmp" "$1"
}
_start_wait_read(){ [ -f "$1" ] && [ ! -L "$1" ] && head -n 1 "$1" 2>/dev/null; }
start_wait_begin(){
  local file="$A770B_DATA/logs/start-wait"
  mkdir -p "$A770B_DATA/logs"
  A770B_START_WAIT_ID="$$ $(_proc_identity $$)"
  # start-wait.ended stays: after a reload's rollback begins to wait, the asker may not have read it yet
  rm -f -- "$file.stop"
  _start_wait_write "$file" "$A770B_START_WAIT_ID" \
    || echo "⚠ could not record this wait: stop cannot end it" >&2
}
start_wait_asked(){
  [ -n "${A770B_START_WAIT_ID:-}" ] || return 1
  [ "$(_start_wait_read "$A770B_DATA/logs/start-wait.stop")" = "$A770B_START_WAIT_ID" ] || return 1
  _start_wait_write "$A770B_DATA/logs/start-wait.ended" "$A770B_START_WAIT_ID"$'\n'asked || true
}
start_wait_result(){ # <clean|unclean> — how the teardown after a request ended
  local ended="$A770B_DATA/logs/start-wait.ended"
  [ -n "${A770B_START_WAIT_ID:-}" ] || return 0
  [ "$(_start_wait_read "$ended")" = "$A770B_START_WAIT_ID" ] || return 0
  _start_wait_write "$ended" "$A770B_START_WAIT_ID"$'\n'"$1" || true
}
start_wait_done(){
  local file="$A770B_DATA/logs/start-wait"
  [ -n "${A770B_START_WAIT_ID:-}" ] || return 0
  [ "$(_start_wait_read "$file")" != "$A770B_START_WAIT_ID" ] || rm -f -- "$file" "$file.stop"
  A770B_START_WAIT_ID=""
}
# start_wait_stop — 0: a waiting start was asked to end and has cleaned up. 1: no start is waiting, or it had already
# finished waiting. Exits 3 when the card cannot be called free.
start_wait_stop(){
  local file="$A770B_DATA/logs/start-wait" id pid
  id=$(_start_wait_read "$file") || return 1
  pid=${id%% *}
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] && [ "$id" = "$pid $(_proc_identity "$pid")" ] || return 1
  _start_wait_write "$file.stop" "$id" || { echo "⛔ cannot write the stop request in $A770B_DATA/logs" >&2; exit 2; }
  echo "▶ asked the waiting start (pid $pid) to end"
  # the waiter's own cleanup, not model work
  for _ in $(seq 1 600); do
    [ "$(_start_wait_read "$file")" = "$id" ] && [ "$id" = "$pid $(_proc_identity "$pid")" ] || break
    sleep 0.2
  done
  if [ "$(_start_wait_read "$file")" = "$id" ] && [ "$id" = "$pid $(_proc_identity "$pid")" ]; then
    echo "⛔ the waiting start (pid $pid) has not ended after 120 s; nothing was signalled" >&2
    exit 3
  fi
  if [ "$(_start_wait_read "$file.ended")" != "$id" ]; then
    # still recorded: the waiter died. Gone: it finished waiting before it read the request.
    if [ "$(_start_wait_read "$file")" = "$id" ]; then
      rm -f -- "$file" "$file.stop"
      echo "⛔ the waiting start (pid $pid) died without cleaning up: the card is NOT known to be free" >&2
      exit 3
    fi
    [ "$(_start_wait_read "$file.stop")" != "$id" ] || rm -f -- "$file.stop"
    echo "the start (pid $pid) had already finished waiting; it was not ended"
    return 1
  fi
  if [ "$(sed -n 2p "$file.ended")" != clean ]; then
    echo "⛔ the waiting start (pid $pid) could not remove what it started: the card is NOT free. Read its output" >&2
    exit 3
  fi
  rm -f -- "$file.ended"
}

# Lock ordering (single order across the entire harness): card_lock (FD 9) MUST be acquired before seat_lock (FD 7).
# Inherited locks are trusted only when A770B_*_LOCK_PATH matches the canonical lock path, FD 9/7 points to the same
# (st_dev, st_ino) as the lock file, and a non-blocking flock probe confirms the lock is actively held on that inode.
_inherited_lock_valid(){
  local fd="$1" lock="$2" env_path="${3:-}"
  [ -n "$env_path" ] || return 1
  python3 -c '
import fcntl, os, sys
fd = int(sys.argv[1])
target = os.path.realpath(sys.argv[2])
env_path = os.path.realpath(sys.argv[3])
if target != env_path:
    sys.exit(1)
try:
    st_fd = os.fstat(fd)
    st_target = os.stat(target)
except OSError:
    sys.exit(1)
if (st_fd.st_dev, st_fd.st_ino) != (st_target.st_dev, st_target.st_ino):
    sys.exit(1)
probe = os.open(target, os.O_RDONLY)
try:
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        fcntl.flock(probe, fcntl.LOCK_UN)
        sys.exit(1)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(1)
    sys.exit(0)
finally:
    os.close(probe)
' "$fd" "$lock" "$env_path" 2>/dev/null
}

# card_lock — take the exclusive card lock on FD 9 for the rest of this shell (inherits across phases in the same run).
card_lock(){
  local lock
  mkdir -p "$A770B_DATA/logs"
  lock=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$A770B_DATA/logs/local-build.lock")
  if _inherited_lock_valid 9 "$lock" "${A770B_CARD_LOCK_PATH:-}"; then
    export A770B_CARD_LOCK_PATH="$lock"
    return 0
  fi
  if [ -n "${A770B_SEAT_LOCK_PATH:-}" ] && _inherited_lock_valid 7 "$A770B_SEAT_LOCK_PATH" "$A770B_SEAT_LOCK_PATH"; then
    echo "⛔ lock order violation: seat lock ($A770B_SEAT_LOCK_PATH) is held without card lock — acquire card_lock before seat_lock" >&2
    exit 2
  fi
  exec 9>"$lock"
  flock -n 9 || { sleep 0.3; flock -n 9; } || { echo "⛔ another local-build run holds the card lock ($lock) — one run at a time on this card" >&2; exit 2; }
  export A770B_CARD_LOCK_PATH="$lock"
}
run_lock(){ card_lock "$@"; }

# seat_lock <seat-dir> — take the exclusive seat lock on FD 7 after resolving canonical seat path (always after card_lock when both are needed).
seat_lock(){
  local raw="${1:-}" canon lock
  [ -n "$raw" ] || { echo "⛔ seat_lock requires a seat path" >&2; exit 2; }
  mkdir -p "$A770B_DATA/logs/seat-locks"
  IFS=$'\t' read -r canon lock < <(python3 -c '
import hashlib, os, sys
canon = os.path.realpath(sys.argv[1])
h = hashlib.sha256(canon.encode("utf-8")).hexdigest()
print(canon + "\t" + os.path.realpath(os.path.join(sys.argv[2], "logs", "seat-locks", h + ".lock")))
' "$raw" "$A770B_DATA")
  if _inherited_lock_valid 7 "$lock" "${A770B_SEAT_LOCK_PATH:-}"; then
    export A770B_SEAT_LOCK_PATH="$lock"
    return 0
  fi
  if [ -n "${A770B_SEAT_LOCK_PATH:-}" ] && _inherited_lock_valid 7 "$A770B_SEAT_LOCK_PATH" "$A770B_SEAT_LOCK_PATH"; then
    echo "⛔ another seat lock is already held in this process ($A770B_SEAT_LOCK_PATH) — cannot also lock $canon" >&2
    exit 2
  fi
  exec 7>"$lock"
  flock -n 7 || { sleep 0.3; flock -n 7; } || { echo "⛔ another harness run holds the seat lock for $canon ($lock)" >&2; exit 2; }
  export A770B_SEAT_LOCK_PATH="$lock"
}

# Seat provenance (stored outside the writable seat under $A770B_DATA/logs/disposable-seats/ and paired with a
# per-instance nonce inside $seat/.git/a770-seat-nonce so inode reuse on a recreated directory is rejected).
seat_provenance_file(){
  python3 -c '
import hashlib, os, sys
canon = os.path.realpath(sys.argv[1])
print(os.path.join(sys.argv[2], "logs", "disposable-seats", hashlib.sha256(canon.encode("utf-8")).hexdigest() + ".json"))
' "$1" "$A770B_DATA"
}

clear_seat_provenance(){
  local seat="${1:-}"
  [ -n "$seat" ] || return 0
  python3 -c '
import hashlib, os, sys
seat, data_dir = sys.argv[1], sys.argv[2]
canon = os.path.realpath(seat)
prov = os.path.join(data_dir, "logs", "disposable-seats", hashlib.sha256(canon.encode("utf-8")).hexdigest() + ".json")
try:
    os.unlink(prov)
except OSError:
    pass
' "$seat" "$A770B_DATA"
}

record_seat_provenance(){
  local seat="$1"
  [ -n "$seat" ] || return 1
  python3 -c '
import hashlib, json, os, secrets, sys, tempfile, time
seat, data_dir = sys.argv[1], sys.argv[2]
if os.path.islink(seat):
    sys.exit(1)
canon = os.path.realpath(seat)
st = os.stat(canon)
if not os.path.isdir(canon):
    sys.exit(1)
git_dir = os.path.join(canon, ".git")
if os.path.islink(git_dir) or (os.path.exists(git_dir) and not os.path.isdir(git_dir)):
    sys.exit(1)
os.makedirs(git_dir, exist_ok=True)
nonce_path = os.path.join(git_dir, "a770-seat-nonce")
if os.path.islink(nonce_path):
    sys.exit(1)
nonce = secrets.token_hex(16)
fd_n, tmp_n = tempfile.mkstemp(prefix=".seat-nonce-", dir=git_dir)
try:
    with os.fdopen(fd_n, "w", encoding="utf-8") as fn:
        fn.write(nonce + "\n")
    os.replace(tmp_n, nonce_path)
except Exception:
    try: os.unlink(tmp_n)
    except OSError: pass
    raise
dest_dir = os.path.join(data_dir, "logs", "disposable-seats")
os.makedirs(dest_dir, exist_ok=True)
dest = os.path.join(dest_dir, hashlib.sha256(canon.encode("utf-8")).hexdigest() + ".json")
if os.path.islink(dest):
    os.unlink(dest)
payload = {
    "owner": "a770-builder/run_suite",
    "seat": canon,
    "dev": st.st_dev,
    "ino": st.st_ino,
    "nonce": nonce,
    "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
fd, tmp = tempfile.mkstemp(prefix=".seat-prov-", dir=dest_dir)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, sort_keys=True)
        f.write("\n")
    os.replace(tmp, dest)
except Exception:
    try: os.unlink(tmp)
    except OSError: pass
    raise
' "$seat" "$A770B_DATA"
}

verify_seat_provenance(){
  local seat="$1"
  [ -n "$seat" ] || return 1
  [ ! -L "$seat" ] || return 1
  python3 -c '
import hashlib, hmac, json, os, sys
seat, data_dir = sys.argv[1], sys.argv[2]
if os.path.islink(seat) or not os.path.isdir(seat):
    sys.exit(1)
canon = os.path.realpath(seat)
st = os.stat(canon)
git_dir = os.path.join(canon, ".git")
if os.path.islink(git_dir) or not os.path.isdir(git_dir):
    sys.exit(1)
nonce_path = os.path.join(git_dir, "a770-seat-nonce")
if os.path.islink(nonce_path) or not os.path.isfile(nonce_path):
    sys.exit(1)
try:
    with open(nonce_path, encoding="utf-8") as fn:
        seat_nonce = fn.read().strip()
except Exception:
    sys.exit(1)
prov = os.path.join(data_dir, "logs", "disposable-seats", hashlib.sha256(canon.encode("utf-8")).hexdigest() + ".json")
if os.path.islink(prov) or not os.path.isfile(prov):
    sys.exit(1)
try:
    with open(prov, encoding="utf-8") as f:
        data = json.load(f)
except Exception:
    sys.exit(1)
ledger_nonce = data.get("nonce") if isinstance(data, dict) else None
ok = (
    isinstance(data, dict)
    and data.get("owner") == "a770-builder/run_suite"
    and data.get("seat") == canon
    and data.get("dev") == st.st_dev
    and data.get("ino") == st.st_ino
    and isinstance(ledger_nonce, str)
    and len(ledger_nonce) >= 16
    and bool(seat_nonce)
    and hmac.compare_digest(seat_nonce, ledger_nonce)
)
sys.exit(0 if ok else 1)
' "$seat" "$A770B_DATA"
}

# VRAM on the builder card. harness/vram.py is the one reader of it. Refuses to fail open: without a reading the caller must have set A770B_ALLOW_NO_NVTOP=1.
# -1 (not just when nvtop is absent) when the number of matching devices is not exactly one or A770B_GPU_MATCH is empty — an ambiguous match never picks d[0].
# Absolute from the moment this file is sourced, so a later cd cannot point it elsewhere.
_VRAM_PY="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null && pwd)/vram.py"
# A value from a `nvtop -s` that exited non-zero (reader exit 3) is followed by -1 under pipefail, which no caller
# accepts as a figure, and stands alone without it.
_vram_field(){
  local rc=0
  python3 "$_VRAM_PY" "$1" "${A770B_GPU_MATCH:-}" "${A770B_CARD:-}" "${A770B_CARD_VRAM_TOTAL:-}" || rc=$?
  case "$rc" in
    0) ;;
    3) if [[ -o pipefail ]]; then echo -1; fi ;;
    *) echo -1 ;;
  esac
  return 0
}
# gpu_match_count — the number of nvtop devices whose device_name contains A770B_GPU_MATCH; -1 without readings (nvtop absent, match empty, or JSON unreadable).
gpu_match_count(){ _vram_field count; }
require_vram_readings(){
  [ -n "${A770B_GPU_MATCH:-}" ] && command -v nvtop >/dev/null && [ "$(_vram_field total)" -gt 0 ] && return 0
  [ "$A770B_ALLOW_NO_NVTOP" = 1 ] && { echo "⚠ no VRAM readings (nvtop absent or card '$A770B_GPU_MATCH' not found) — A770B_ALLOW_NO_NVTOP=1, the VRAM cap is NOT enforced" >&2; return 0; }
  echo "⛔ no VRAM readings: install nvtop and make A770B_GPU_MATCH match the builder card in 'nvtop -s' (or set A770B_ALLOW_NO_NVTOP=1 on a card that draws no desktop)" >&2; return 1
}
# gpu_used_gib [tagged] — used GiB. With `tagged`, a figure that did not come from nvtop's byte figures is printed as
# "<source> <GiB>" (source: fdinfo or mem_util), from the same read as the figure.
gpu_used_gib(){
  local r u src
  r=$(_vram_field reading)
  case "$r" in *$'\n'*) r=-1 ;; esac
  u=${r%% *}; src=${r#* }
  case "$u" in
    ''|*[!0-9]*) echo "unavailable"; return 1 ;;
  esac
  if [ "${1:-}" = tagged ] && [ "$src" != nvtop ]; then printf '%s ' "$src"; fi
  python3 -c "print($u/2**30)"
}
gpu_free_mb(){
  local f
  f=$(_vram_field free)
  case "$f" in
    ''|*[!0-9]*) echo "unavailable"; return 1 ;;
    *) echo $((f/1048576)) ;;
  esac
}
# vram_source_note — one stderr line naming the source when nvtop's byte figures are not it; for sampled peaks.
vram_source_note(){
  local r
  r=$(gpu_used_gib tagged 2>/dev/null) || return 0
  case "$r" in *" "*) echo "VRAM source: ${r% *} (nvtop gives no byte figures; each sample is the larger of fdinfo and mem_util)" >&2 ;; esac
}

# kernel_resets_since <journalctl --since ARG> — count of kernel-log lines since ARG matching A770B_RESET_PATTERN
# (Intel's Xe driver wording by default; a non-Intel driver's user sets A770B_RESET_PATTERN in builder.env — see
# config/builder.env.example for how to find their own driver's wording). The ONE place this grep is made, so
# every caller (ctx_sweep.sh, bench_model.sh) reads the same, configurable pattern rather than a hard-coded one.
kernel_resets_since(){ journalctl -k --since "$1" 2>/dev/null | grep -ciE "$A770B_RESET_PATTERN" || true; }

# a770b_ensure_corpus_file — makes sure $A770B_CORPUS_FILE exists, GENERATING it via kit/corpus.py when it is
# missing (one line, the same command config/builder.env.example and kit/corpus.py's own docstring name), and
# says what it did. The corpus is part of the instrument, not a convenience: a caller that silently fell back to
# a different corpus (the seat's own source files, say) would hand a stranger a different prompt at every point on
# the curve than the one this workstation measured, so nothing here falls back — generation failure REFUSES (exit
# 2, nothing left half-written) with the exact command to run by hand.
a770b_ensure_corpus_file(){
  [ -n "${A770B_CORPUS_FILE:-}" ] || { echo "⛔ A770B_CORPUS_FILE is empty" >&2; return 2; }
  if [ -f "$A770B_CORPUS_FILE" ]; then echo "corpus: $A770B_CORPUS_FILE (already generated)"; return 0; fi
  echo "corpus: $A770B_CORPUS_FILE is missing — generating it: python3 $A770B_PROJECT/kit/corpus.py generate --out $A770B_CORPUS_FILE"
  if python3 "$A770B_PROJECT/kit/corpus.py" generate --out "$A770B_CORPUS_FILE"; then
    return 0
  else
    echo "⛔ could not generate the corpus — run by hand and fix what it reports: python3 $A770B_PROJECT/kit/corpus.py generate --out $A770B_CORPUS_FILE" >&2
    return 2
  fi
}

# health_status <url> — one GET, and the status word the answer carries; "no answer" when nothing comes back. It informs
# the operator reading the log and never refuses: another service's health says nothing about this host or this card.
health_status(){ local body word
  body=$(curl -s --max-time 5 --max-filesize 65536 "$1" 2>/dev/null) || body=""
  [ -n "$body" ] || { echo "no answer"; return 0; }
  # the first "status" field in the body, printable characters only, at most 40 of them: the answer is another service's
  # text and lands on the operator's terminal, so control characters never pass
  word=$(printf '%s' "$body" | tr -d '[:cntrl:]' | grep -oE '"status"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed -E 's/.*"([^"]*)"$/\1/' | cut -c1-40)
  [ -n "$word" ] && echo "$word" || echo "answered, no status field"
}

# project_llama_ids — containers in this compose project whose service is llama, including exited ones
# (`docker ps -aq`). The four framework names are never selected, even when they carry the same project label.
# A container whose compose files are another worktree is still this project, so it is listed here;
# compose ps filtered by this checkout's files does not see it. A caller that needs a live container
# skips an id when _pid_if_running prints nothing.
project_llama_ids(){
  command -v "$A770B_DOCKER" >/dev/null 2>&1 || return 0
  local id name
  while IFS= read -r id; do
    [ -n "$id" ] || continue
    name=$("$A770B_DOCKER" inspect -f '{{.Name}}' "$id" 2>/dev/null || true)
    name=${name#/}
    case "$name" in
      vllm-embed|vllm-rerank|neo4j-memory|postgres-vector) continue ;;
    esac
    printf '%s\n' "$id"
  done < <("$A770B_DOCKER" ps -aq \
      --filter "label=com.docker.compose.project=${A770B_COMPOSE_PROJECT}" \
      --filter "label=com.docker.compose.service=llama" 2>/dev/null || true)
  return 0
}

# _pid_if_running <id> — the host pid, or nothing when the container is stopped (pid 0) or inspect fails.
_pid_if_running(){
  local p
  p=$("$A770B_DOCKER" inspect -f '{{.State.Pid}}' "$1" 2>/dev/null || true)
  if [ -n "$p" ] && [ "$p" != 0 ]; then printf '%s\n' "$p"; fi
}

# _compose_envfile_has_val <env_file> <var> — true when env_file is a regular file and its
# last <var>= line is non-empty after stripping \r and matching outer quotes.
_compose_envfile_has_val(){
  local env_file="${1:-}" var="${2:-}" line val
  [ -n "$env_file" ] && [ -f "$env_file" ] && [ -n "$var" ] || return 1
  case "$var" in
    *[!A-Za-z0-9_]*) return 1 ;;
  esac
  line=$(grep -E "^[[:space:]]*${var}=" "$env_file" | tail -n 1 || true)
  [ -n "$line" ] || return 1
  val="${line#*=}"
  val="${val//$'\r'/}"
  case "$val" in
    \"*\") val="${val#\"}"; val="${val%\"}" ;;
    \'*\') val="${val#\'}"; val="${val%\'}" ;;
  esac
  [ -n "$val" ]
}

# compose_interp_exec <docker-compose args...> — ONLY for read-only/teardown compose calls
# (ps, down); never use for up or run. Exports interpolation fallbacks in a subshell when
# unset in both the environment and any --env-file so the caller's shell is never mutated.
compose_interp_exec(){
  local _env_file="" _arg _next_is_env=0 _pair _var _fallback
  for _arg in "$@"; do
    if [ "$_next_is_env" = 1 ]; then
      _env_file="$_arg"
      _next_is_env=0
      continue
    fi
    case "$_arg" in
      --env-file) _next_is_env=1 ;;
      --env-file=*) _env_file="${_arg#--env-file=}" ;;
    esac
  done
  (
    for _pair in \
      "A770B_LLAMA_IMAGE=a770-builder/teardown-placeholder:unused" \
      "A770B_VLLM_IMAGE=a770-builder/teardown-placeholder:unused" \
      "A770B_SGLANG_IMAGE=a770-builder/teardown-placeholder:unused" \
      "A770B_RENDER_GID=65533" \
      "A770B_VIDEO_GID=65532" \
      "A770B_CONTAINER_UID=1000" \
      "A770B_CONTAINER_GID=1000" \
      "A770B_MODELS=." \
      "A770B_API_KEY_FILE=/dev/null" \
      "A770B_PORT=7890" \
      "A770B_DRM_CARD=/dev/null" \
      "A770B_DRM_RENDER=/dev/null" \
      "A770B_SGLANG_CARD_NODE=/dev/null" \
      "A770B_SGLANG_RENDER_NODE=/dev/null" \
      "A770B_VK_DEVICE_SELECT=0:0" \
      "A770B_ONEAPI_DEVICE_SELECTOR=level_zero:gpu" \
      "A770B_BY_PATH_DIR=." \
      "A770B_SGLANG_MODEL_DIR=." \
      "A770B_SGLANG_MODEL_NAME=model" \
      "A770B_SGLANG_PACK=." \
      "A770B_SGLANG_PLUGIN=." \
      "A770B_SGLANG_NVTIER=." \
      "A770B_SGLANG_MOE_PY=." \
      "A770B_SGLANG_MOE_SO=." \
      "A770B_SGLANG_QSA_SO=." \
      "A770B_SGLANG_HC=." \
      "A770B_SGLANG_N107QSA=." \
      "A770B_SGLANG_QSA_BASE=." \
      "A770B_SGLANG_QSA_OVERLAY=." \
      "A770B_SGLANG_TCACHE=."
    do
      _var="${_pair%%=*}"
      _fallback="${_pair#*=}"
      if [ -z "${!_var:-}" ] && ! _compose_envfile_has_val "$_env_file" "$_var"; then
        export "$_var=$_fallback"
      fi
    done
    # stop, ps and down do not serve a model. A colon list is not a bind source:
    # the envelope would interpolate `/a:/b:/models` and compose would reject it.
    # The first directory is enough for the file to parse. bench does not use
    # this path; it resolves the directory that holds the model.
    if [ -z "${A770B_MODEL_MOUNT_DIR:-}" ] && ! _compose_envfile_has_val "$_env_file" "A770B_MODEL_MOUNT_DIR"; then
      _mount_fallback="${A770B_MODELS:-.}"
      _mount_fallback="${_mount_fallback%%:*}"
      [ -n "$_mount_fallback" ] || _mount_fallback="."
      export A770B_MODEL_MOUNT_DIR="$_mount_fallback"
    fi
    exec "$A770B_DOCKER" compose "$@"
  )
}

# compose_project_pids — the host pids of the compose project's running containers, one per line (empty when none,
# when docker is absent, or when the envelope does not exist). A container shares the host PID namespace, so its
# llama-server shows up in pgrep; these pids are what budget_gate subtracts to tell its OWN container from a foreign
# host server (pgrep and a pidfile alone lie for a container). The file set is the envelope plus
# logs/compose-argv.override.json when that file exists, and any other project llama container the file set misses.
compose_project_pids(){
  command -v "$A770B_DOCKER" >/dev/null 2>&1 || return 0
  [ -f "$A770B_COMPOSE_FILE" ] || return 0
  local id seen=" " ov="$A770B_DATA/logs/compose-argv.override.json"
  local shard="$A770B_DATA/logs/compose-shards.override.json"
  local -a files=(-f "$A770B_COMPOSE_FILE")
  [ -f "$shard" ] && [ ! -L "$shard" ] && files+=(-f "$shard")
  [ -f "$ov" ] && files+=(-f "$ov")
  while IFS= read -r id; do
    [ -n "$id" ] || continue
    seen="$seen$id "
    _pid_if_running "$id"
  done < <(compose_interp_exec -p "$A770B_COMPOSE_PROJECT" "${files[@]}" ps -q 2>/dev/null || true)
  while IFS= read -r id; do
    [ -n "$id" ] || continue
    case "$seen" in *" $id "*) continue ;; esac
    _pid_if_running "$id"
  done < <(project_llama_ids)
  return 0
}
# compose_project_running — true when the project has at least one running container.
compose_project_running(){
  [ -n "$(compose_project_pids)" ]
}

# budget_gate — the built-in gate: host RAM, no stray llama-server, VRAM on the builder card, optional health URL, port.
# Replaced entirely by A770B_BUDGET_GATE when that is set.
budget_gate(){
  if [ -n "$A770B_BUDGET_GATE" ]; then
    env -u A770B_BUDGET_GATE_RECEIPT bash "$A770B_BUDGET_GATE" check
    return $?
  fi
  local ok=1 avail free
  require_vram_readings || return 1
  avail=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
  if [ -n "$A770B_BUDGET_GATE_RECEIPT" ]; then
    local receipt_tmp="${A770B_BUDGET_GATE_RECEIPT}.tmp.$$"
    if mkdir -p "$(dirname "$A770B_BUDGET_GATE_RECEIPT")" 2>/dev/null \
        && printf '{"enforcement":"launch","sampled_at":"%s"}\n' "$(date -Is)" > "$receipt_tmp" \
        && mv -f -- "$receipt_tmp" "$A770B_BUDGET_GATE_RECEIPT"; then
      :
    else
      rm -f -- "$receipt_tmp" 2>/dev/null || true
      echo "⚠ could not record the built-in host RAM guard receipt" >&2
    fi
  fi
  if [ "$avail" -ge "$A770B_MIN_AVAIL_MB" ]; then printf '  %-30s %s\n' "host MemAvailable (MB)" "$avail ≥ $A770B_MIN_AVAIL_MB"; else printf '⛔ %-30s %s\n' "host MemAvailable (MB)" "$avail < $A770B_MIN_AVAIL_MB"; ok=0; fi
  if [ "$A770B_SERVE" = compose ]; then
    # a llama-server that is not one of THIS project's containers is foreign; this project's own container is ours
    local ours foreign=0 p
    ours=" $(compose_project_pids | tr '\n' ' ') "
    for p in $(pgrep -x llama-server 2>/dev/null || true); do
      case "$ours" in *" $p "*) ;; *) foreign=1;; esac
    done
    if [ "$foreign" = 1 ]; then printf '⛔ %-30s %s\n' "other llama-server" "running outside this compose project — one GPU process per card"; ok=0; else printf '  %-30s %s\n' "other llama-server" "none"; fi
  elif pgrep -x llama-server >/dev/null && ! llama_pid_alive "$A770B_DATA/logs/llamacpp-a770.pid" >/dev/null; then printf '⛔ %-30s %s\n' "other llama-server" "running outside this harness — one GPU process per card"; ok=0; else printf '  %-30s %s\n' "other llama-server" "none"; fi
  if free=$(gpu_free_mb); then
    if [ "$free" -ge "$A770B_MIN_VRAM_MB" ]; then printf '  %-30s %s\n' "VRAM free on $A770B_GPU_MATCH (MB)" "$free ≥ $A770B_MIN_VRAM_MB"; else printf '⛔ %-30s %s\n' "VRAM free on $A770B_GPU_MATCH (MB)" "$free < $A770B_MIN_VRAM_MB"; ok=0; fi
  elif [ "${A770B_ALLOW_NO_NVTOP:-0}" = 1 ]; then
    printf '  %-30s %s\n' "VRAM free on $A770B_GPU_MATCH (MB)" "unavailable (A770B_ALLOW_NO_NVTOP=1)"
  else
    printf '⛔ %-30s %s\n' "VRAM free on $A770B_GPU_MATCH (MB)" "unavailable"; ok=0
  fi
  if [ -n "$A770B_HEALTH_URL" ]; then printf '  %-30s %s\n' "health $A770B_HEALTH_URL" "$(health_status "$A770B_HEALTH_URL") (informational, never a refusal)"; fi
  case " $A770B_FRAMEWORK_PORTS " in *" $A770B_PORT "*) printf '⛔ %-30s %s\n' "port $A770B_PORT" "is a protected port"; ok=0;; esac
  [ "$ok" = 1 ] || { echo "⛔ budget refused — nothing started"; return 1; }
  echo "✅ budget ok"
}

# What is loaded on the card, from the live sidecar and then the running servers.
# One line, and always success: idle, profile NAME, unknown, or unreadable.
# peek does not delete the sidecar. A failed docker listing is unreadable, not idle,
# so a card that cannot be proved free is not treated as empty.
loaded_model() {
  local peek_json="" name="" out="" rc=0
  local pidf="$A770B_DATA/logs/llamacpp-a770.pid"
  local side="$A770B_DATA/logs/live-backend.json"
  if [ -f "$pidf" ]; then
    peek_json=$(python3 "$A770B_PROJECT/harness/live_backend.py" peek \
      --path "$side" --pidfile "$pidf" 2>/dev/null) || peek_json=""
    if [ -n "$peek_json" ]; then
      name=$(printf '%s' "$peek_json" | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("profile") or "")
except Exception:
    sys.exit(1)' 2>/dev/null) || name=""
      if printf '%s' "$name" | grep -qxE '[a-z][a-z0-9-]*'; then
        printf 'profile %s\n' "$name"
        return 0
      fi
      printf 'unknown\n'
      return 0
    fi
  fi
  if [ -n "${A770B_DOCKER:-}" ] && [ -n "${A770B_COMPOSE_PROJECT:-}" ]; then
    out=$("$A770B_DOCKER" ps -q \
      --filter "label=com.docker.compose.project=${A770B_COMPOSE_PROJECT}" \
      --filter "label=com.docker.compose.service=llama" 2>/dev/null) || rc=$?
    if [ "$rc" -ne 0 ]; then
      printf 'unreadable\n'
      return 0
    fi
    if printf '%s\n' "$out" | grep -q '[^[:space:]]'; then
      printf 'unknown\n'
      return 0
    fi
  fi
  rc=0
  python3 "$A770B_PROJECT/harness/strata_managed.py" id >/dev/null 2>&1 || rc=$?
  if [ "$rc" -eq 1 ]; then
    printf 'idle\n'
  elif [ "$rc" -eq 0 ]; then
    printf 'unknown\n'
  else
    printf 'unreadable\n'
  fi
}

# The model basename recorded in the live sidecar, or empty when it cannot be read.
# live_backend.py rejects a slash, so this is never a path. A matching base name
# does not prove the same file is loaded. switch_fence compares the mounted file
# or the mark, and says so when neither resolves.
_sidecar_model_name() {
  local peek_json="" model=""
  local pidf="$A770B_DATA/logs/llamacpp-a770.pid"
  local side="$A770B_DATA/logs/live-backend.json"
  [ -f "$pidf" ] || return 0
  peek_json=$(python3 "$A770B_PROJECT/harness/live_backend.py" peek \
    --path "$side" --pidfile "$pidf" 2>/dev/null) || return 0
  model=$(printf '%s' "$peek_json" | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("model") or "")
except Exception:
    sys.exit(1)' 2>/dev/null) || return 0
  case "$model" in
    ""|*/*) return 0 ;;
  esac
  printf '%s\n' "$model"
}

# One resolved host path mounted under /models, or AMBIGUOUS when several files
# are bound and none is the single file of the sidecar's base name. Empty when
# no container mount identifies a file: the caller then reads the mark.
# The sidecar cannot store a path, so this bind is what is actually loaded.
_mounted_weights_path() {
  local name="${1:-}" cid="" json="" n=0
  [ -n "${A770B_DOCKER:-}" ] && [ -n "${A770B_COMPOSE_PROJECT:-}" ] || return 0
  cid=$("$A770B_DOCKER" ps -q \
    --filter "label=com.docker.compose.project=${A770B_COMPOSE_PROJECT}" \
    --filter "label=com.docker.compose.service=llama" 2>/dev/null) || return 0
  n=$(printf '%s\n' "$cid" | grep -c '[^[:space:]]' || true)
  if [ "$n" -gt 1 ]; then
    printf 'AMBIGUOUS\n'
    return 0
  fi
  [ "$n" = 1 ] || return 0
  cid=$(printf '%s\n' "$cid" | grep '[^[:space:]]' | head -n 1)
  json=$("$A770B_DOCKER" inspect -f '{{json .Mounts}}' "$cid" 2>/dev/null) || return 0
  [ -n "$json" ] || return 0
  printf '%s' "$json" | python3 -c '
import json, os, sys
name = sys.argv[1]
try:
    mounts = json.loads(sys.stdin.read() or "[]")
except Exception:
    raise SystemExit(0)
if not isinstance(mounts, list):
    raise SystemExit(0)
found = []

def add(path):
    if path and os.path.isfile(path):
        real = os.path.realpath(path)
        if real not in found:
            found.append(real)

for item in mounts:
    if not isinstance(item, dict):
        continue
    source = str(item.get("Source") or "")
    dest = str(item.get("Destination") or "")
    if not source or not dest.startswith("/models"):
        continue
    if os.path.isfile(source):
        add(source)
    elif os.path.isdir(source) and name and dest.rstrip("/") == "/models":
        add(os.path.join(source, name))
if len(found) > 1 and name:
    matched = [path for path in found if os.path.basename(path) == name]
    if matched:
        found = matched
if len(found) == 1:
    print(found[0])
elif len(found) > 1:
    print("AMBIGUOUS")
' "$name"
}

# The mark's first line when that path exists. A bare name is not a file.
_mark_weights_raw() {
  local mark="$A770B_DATA/logs/llamacpp-a770.model" line=""
  [ -f "$mark" ] || return 0
  IFS= read -r line < "$mark" || true
  [ -n "$line" ] && [ -e "$line" ] || return 0
  printf '%s\n' "$line"
}

# A sentence naming two different files, when the mount or the mark resolves
# and the requested file does too. Empty when the live state has no path.
# An unidentified server is still a replacement; this only adds the paths.
_different_file_clause() {
  local wanted="${1:-}" mounted="" loaded_raw="" loaded_resolved="" wanted_resolved=""
  [ -n "$wanted" ] || return 0
  mounted=$(_mounted_weights_path "")
  if [ -n "$mounted" ] && [ "$mounted" != AMBIGUOUS ]; then
    loaded_raw=$mounted
    loaded_resolved=$mounted
  else
    loaded_raw=$(_mark_weights_raw)
    [ -n "$loaded_raw" ] || return 0
    loaded_resolved=$(readlink -f -- "$loaded_raw")
  fi
  [ -e "$wanted" ] || return 0
  wanted_resolved=$(readlink -f -- "$wanted")
  [ -n "$loaded_resolved" ] && [ "$loaded_resolved" != "$wanted_resolved" ] || return 0
  printf ' The loaded file is %s and the requested file is %s.' "$loaded_raw" "$wanted"
}

# One sentence, with a single full stop. A reason that already ends with one
# is not given another when the policy sentence is joined on.
_sentence() {
  local text="$1"
  text="${text#"${text%%[![:space:]]*}"}"
  text="${text%"${text##*[![:space:]]}"}"
  [ -n "$text" ] || return 0
  case "$text" in
    *[.!?]) printf '%s' "$text" ;;
    *) printf '%s.' "$text" ;;
  esac
}

# Refuse replacing a loaded model. Call only while the card lock is held, so the
# read and the later stop are one decision. The same profile may restart when the
# loaded file is the one requested, or when no file was named. The loaded file is
# the container bind under /models, or else the mark's first line. The sidecar
# records only a base name, and that name is not proof. When neither the mount
# nor the mark resolves, the refusal says the requested file was not compared.
# Idle is not a replacement. allow and an unset policy return before any server
# is queried. A failed reload stops the new server before the previous one
# starts, so that start sees an idle card. There is no separate bypass.
switch_fence() {
  local requested="${1:-${A770B_LIVE_PROFILE:-}}"
  local wanted="${2:-}"
  local state="" why="" policy="${A770B_SWITCH:-}" loaded_file="" base=""
  local mounted="" loaded_raw="" loaded_resolved="" wanted_resolved="" found=""
  if ! _inherited_lock_valid 9 "${A770B_CARD_LOCK_PATH:-}" "${A770B_CARD_LOCK_PATH:-}"; then
    echo "⛔ switch fence requires the card lock" >&2
    return 2
  fi
  case "$policy" in
    ""|allow) return 0 ;;
    ask|never) ;;
    *)
      echo "⛔ A770B_SWITCH must be ask, never or allow (it is '$policy')" >&2
      return 2
      ;;
  esac
  state=$(loaded_model)
  if [ "$state" = idle ]; then
    return 0
  fi
  if [ -n "$requested" ] && [ "$state" = "profile $requested" ]; then
    if [ -z "$wanted" ]; then
      return 0
    fi
    loaded_file=$(_sidecar_model_name)
    base=$(basename -- "$wanted")
    mounted=$(_mounted_weights_path "$loaded_file")
    if [ "$mounted" = AMBIGUOUS ]; then
      why="the loaded profile is $requested and the live mounts do not identify one loaded file. The sidecar records only the base name${loaded_file:+ $loaded_file}. The requested file was not compared with one resolved path or one mounted file."
    else
      if [ -n "$mounted" ]; then
        loaded_resolved=$mounted
        loaded_raw=$mounted
      else
        loaded_raw=$(_mark_weights_raw)
        if [ -n "$loaded_raw" ]; then
          loaded_resolved=$(readlink -f -- "$loaded_raw")
        fi
      fi
      if [ -e "$wanted" ]; then
        wanted_resolved=$(readlink -f -- "$wanted")
      elif [ "${wanted#/}" = "$wanted" ] && declare -F a770b_model_path >/dev/null; then
        found=$(a770b_model_path "$wanted" 2>/dev/null) || found=""
        if [ -n "$found" ] && [ -e "$found" ]; then
          wanted_resolved=$(readlink -f -- "$found")
        fi
      fi
      if [ -n "$loaded_resolved" ] && [ -n "$wanted_resolved" ] && [ "$loaded_resolved" = "$wanted_resolved" ]; then
        return 0
      fi
      if [ -n "$loaded_resolved" ] && [ -n "$wanted_resolved" ]; then
        why="the loaded profile is $requested ($loaded_raw) and the requested file is $wanted"
        if [ "$loaded_resolved" != "$loaded_raw" ]; then
          why="$why (resolved loaded path $loaded_resolved)"
        fi
        if [ "$wanted_resolved" != "$wanted" ]; then
          why="$why (resolved requested path $wanted_resolved)"
        fi
      elif [ -n "$loaded_file" ] && [ "$loaded_file" != "$base" ]; then
        why="the loaded profile is $requested ($loaded_file) and the requested file is $base. The live state has only those base names, not the resolved path or the mounted file."
      else
        why="the loaded profile is $requested and the live state has only the base name${loaded_file:+ $loaded_file}. The requested file was not compared with a resolved path or a mounted file."
      fi
    fi
  else
    case "$state" in
      "profile "*) why="the loaded profile is ${state#profile }" ;;
      unknown) why="a server is running and its profile cannot be identified" ;;
      *) why="the card could not be read, so a loaded model cannot be ruled out" ;;
    esac
    if [ -n "$wanted" ]; then
      why="$(_sentence "$why")$(_different_file_clause "$wanted")"
    fi
  fi
  why="$(_sentence "$why")"
  case "$policy" in
    ask)
      if [ "${A770B_REPLACE:-}" = 1 ]; then return 0; fi
      echo "⛔ switch refused: $why A770B_SWITCH=ask needs --replace to replace the loaded model." >&2
      return 2
      ;;
    never)
      echo "⛔ switch refused: $why A770B_SWITCH=never refuses a replacement even with --replace. Change A770B_SWITCH." >&2
      return 2
      ;;
  esac
}

# use --clear runs harness/seat_profile.py. When that reader cannot be read,
# the remedy is a reinstall or sync_local_build.sh. A bad file still names --clear.
seat_unusable_refusal() {
  if printf '%s\n' "${A770B_SEAT_LOCK_ERROR:-}" | grep -F -q 'could not be read'; then
    printf '%s\n' "the seat lock file is unusable (${A770B_SEAT_LOCK_ERROR}). harness/seat_profile.py cannot be read. Reinstall the skill or run sync_local_build.sh."
    return 0
  fi
  printf '%s\n' "the seat lock file is unusable (${A770B_SEAT_LOCK_ERROR}). Run local-build.sh use --clear."
}

# qualify and the kit can replace the loaded model. Under never, or with a bad
# seat file, refuse before any job directory or stage command.
refuse_replacement_job() {
  local who="${1:-kit}"
  if [ -n "${A770B_SEAT_LOCK_ERROR:-}" ]; then
    echo "⛔ $(seat_unusable_refusal) Nothing was started." >&2
    return 2
  fi
  case "${A770B_SWITCH:-}" in
    ""|allow|ask) return 0 ;;
    never)
      if [ "$who" = qualify ]; then
        echo "⛔ qualify serves the model under test, and the kit may serve that profile and a reviewer. Each of those can replace the model loaded on the card. A770B_SWITCH=never refuses that until A770B_SWITCH is changed. Nothing was started." >&2
      else
        echo "⛔ the kit serves the profile under test and, when a reviewer is named, stops that server and serves the reviewer. A770B_SWITCH=never refuses that replacement until A770B_SWITCH is changed. Nothing was started." >&2
      fi
      return 2
      ;;
    *)
      echo "⛔ A770B_SWITCH must be ask, never or allow (it is '${A770B_SWITCH}'). Nothing was started." >&2
      return 2
      ;;
  esac
}
