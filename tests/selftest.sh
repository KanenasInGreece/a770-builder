#!/usr/bin/env bash
# selftest.sh — what the harness can prove without the card: every script parses; the run specification is refused where it must be and rendered before the floor; the health line reads the four
# kinds of answer and strips what a hostile answer could put on a terminal; the seat's dirty check hides nothing but the
# harness's own brief copies; the capture survives a run that created no file. Run: bash tests/selftest.sh
set -uo pipefail
here=$(cd "$(dirname "$0")/.." && pwd); fail=0
for f in "$here"/harness/*.sh "$here"/skills/local-build/scripts/local-build.sh "$here"/release.sh "$here"/sync_local_build.sh; do
  [ -f "$f" ] || continue; bash -n "$f" || { echo "FAIL syntax: $f"; fail=1; }
done
# A run must not install OpenCode. The install command is setup-opencode --yes.
for f in "$here/skills/local-build/scripts/local-build.sh" "$here/harness/ladder.sh" "$here/harness/build_local.sh" "$here/harness/sandbox_run.sh" "$here/harness/measure_overhead.sh"; do
  if grep -q 'A770B_OPENCODE_FETCH=1' "$f"; then echo "FAIL $f still fetches OpenCode during a run"; fail=1; else echo "ok   offline: $(basename "$f") does not set A770B_OPENCODE_FETCH=1"; fi
done
grep -q 'setup-opencode' "$here/skills/local-build/scripts/local-build.sh" && echo "ok   offline: setup-opencode is the install command" || { echo "FAIL setup-opencode is missing"; fail=1; }
t=$(mktemp -d)
# The host PATH may be OpenCode 2, which the version gate refuses before the check under test. This stub is OpenCode 1
# with `run --dir`. _iso drops exported A770B_* names, so the directory is selected by PATH, not A770B_OPENCODE_BIN.
# The start-stamp check prefixes its own stub and stays first for that one call.
mkdir -p "$t/opencode1"
cat > "$t/opencode1/opencode" <<'EOF'
#!/bin/bash
case "${1:-}" in
  --version) printf '%s\n' '1.19.6'; exit 0 ;;
esac
if [ "${1:-}" = run ] && [ "${2:-}" = --help ]; then
  printf '%s\n' '  --dir   directory to run in'
  exit 0
fi
exit 0
EOF
chmod 755 "$t/opencode1/opencode"
export PATH="$t/opencode1:$PATH"
# the shipped registry is read-only for this script: every writer is pointed at a copy under $t. The directory
# listing, including a dot-prefixed leftover, and the sha256 of every file are recorded here and compared again
# at the very end, so a check that published a row into config/registry/ fails the run.
registry_manifest(){
  (cd "$here/config/registry" && ls -A1 | sort | while IFS= read -r name; do
    printf '%s\n' "$name"
    if [ -f "$name" ]; then sha256sum "$name"; fi
  done)
}
ship_registry_manifest=$(registry_manifest)
# isolation (I11): this machine's own ~/.config/a770-builder/builder(.<mode>).env must never reach the selftest's
# baseline, whatever mode it selects and whatever the calling shell already exported — clear every exported A770B_*
# this process carries, then set exactly the baseline the checks below assume: display mode, an empty XDG_CONFIG_HOME.
for v in $(compgen -A export A770B_); do
  case $v in A770B_PROJECT|A770B_REFUSE|A770B_DATA) ;; *) unset "$v";; esac
done
mkdir -p "$t/xdg"
export A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="${TMPDIR:-/tmp}/a770b-selftest-$$" A770B_CARD=a770 A770B_CARD_MODE=display XDG_CONFIG_HOME="$t/xdg"
. "$here/harness/env.sh"; . "$here/harness/guard.sh"
# A770B_KEEP / _iso — every I1-I10 check below that switches the mode or the registry re-sources env.sh in its own
# subshell; _iso clears whatever this process already has exported (this baseline's A770B_CARD_MODE included) except
# the names in A770B_KEEP, so each subshell resolves fresh from the files and exports it sets itself — nothing here,
# and nothing inherited from the calling shell, leaks into a check it was not given to.
A770B_KEEP="A770B_PROJECT A770B_REFUSE A770B_DATA A770B_GPU_MATCH A770B_CARD"
# A770B_PROFILES_FILE and A770B_VRAM_CAP_GIB are no longer exported by env.sh (they must not cross a process
# boundary, so a script that sources env.sh once in one mode and again in another, in a child process, resolves the
# child's own registry and cap). Being plain shell variables now, they are not caught by `compgen -A export` and
# survive a `(...)` subshell's fork from this baseline like any other local variable, so _iso unsets them by name too.
_iso(){ local v; for v in $(compgen -A export A770B_); do case " $A770B_KEEP " in *" $v "*) ;; *) unset "$v";; esac; done; unset A770B_PROFILES_FILE A770B_VRAM_CAP_GIB GGML_VK_DISABLE_COOPMAT; }
printf '{"status": "degraded", "version": "1"}\n' > "$t/degraded.json"
printf '{"status":"ok"}\n' > "$t/ok.json"
printf '{"version":"1"}\n' > "$t/nostatus.json"
printf '{"status" : "\033[2J\033[Hfake"}\n' > "$t/hostile.json"
check(){ local got; got=$(health_status "$1"); if [ "$got" = "$2" ]; then echo "ok   health: $2"; else echo "FAIL $1 -> '$got', expected '$2'"; fail=1; fi; }
check "file://$t/degraded.json" "degraded"
check "file://$t/ok.json" "ok"
check "file://$t/nostatus.json" "answered, no status field"
check "file://$t/missing.json" "no answer"
check "file://$t/hostile.json" "[2J[Hfake"
grep -q 'health_status "$A770B_HEALTH_URL"' "$here/harness/guard.sh" && echo "ok   gate: budget_gate prints health_status" || { echo "FAIL budget_gate does not call health_status"; fail=1; }
sed -n '/health_status "$A770B_HEALTH_URL"/p' "$here/harness/guard.sh" | grep -q 'ok=0' && { echo "FAIL the health line still refuses"; fail=1; }
# a seat with the harness's own brief copy is clean; anything else planted in that directory, or a symlink, is reported and reset
r="$t/seat"; git init -q "$r"; ( cd "$r" && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m init )
mkdir -p "$r/Local_Documentation/briefs"; echo brief > "$r/Local_Documentation/briefs/brief-20260907-120000.md"
n=$(seat_dirty "$r" | wc -l); [ "$n" = 0 ] && echo "ok   seat: the brief copy alone reads clean" || { echo "FAIL seat with only the brief copy reads dirty ($n)"; seat_dirty "$r"; fail=1; }
echo planted > "$r/Local_Documentation/briefs/evil.py"; ln -s /etc/hostname "$r/leak"
seat_dirty "$r" | grep -q 'Local_Documentation/briefs/evil.py' && echo "ok   seat: a planted file in briefs/ is reported" || { echo "FAIL planted briefs file hidden"; fail=1; }
seat_dirty "$r" | grep -q 'leak' && echo "ok   seat: a symlink is reported" || { echo "FAIL symlink hidden"; fail=1; }
reset_worktree "$r" >/dev/null; [ ! -e "$r/Local_Documentation/briefs/evil.py" ] && [ ! -L "$r/leak" ] && [ -f "$r/Local_Documentation/briefs/brief-20260907-120000.md" ] && echo "ok   reset: planted file and symlink gone, the brief copy kept" || { echo "FAIL reset left something or removed the brief"; fail=1; }
rm -rf "$r/Local_Documentation/briefs"; mkdir -p "$t/outside"; ln -s "$t/outside" "$r/Local_Documentation/briefs"
reset_worktree "$r" >/dev/null; [ ! -L "$r/Local_Documentation/briefs" ] && [ -d "$t/outside" ] && echo "ok   reset: a symlinked briefs directory is removed, its target untouched" || { echo "FAIL a symlinked briefs directory survived the reset or its target was harmed"; fail=1; }
# the capture on a run that made no file, and on one whose only new file is a symlink: it must finish and never read through the link
mkdir -p "$A770B_DATA/results" "$A770B_DATA/logs"; : > "$A770B_DATA/logs/llamacpp-a770.log"; echo "no pytest here" > "$t/build.log"
A770B_REFUSE=/nonexistent bash "$here/harness/capture_task.sh" selftest-empty "$r" "$t/build.log" >/dev/null 2>&1 && [ -f "$A770B_DATA/results/selftest-empty.task.md" ] && echo "ok   capture: a run with no new file still writes its report" || { echo "FAIL capture aborted on an empty new-file list"; fail=1; }
# a tracked change longer than the 400 lines the report shows must not abort the capture (it did: head closed the pipe, git died, pipefail stopped the script before the reset)
seq 1 600 > "$r/big.txt"; ( cd "$r" && git add big.txt && git -c user.name=t -c user.email=t@t commit -q -m big ); seq 1 600 | sed 's/$/ changed/' > "$r/big.txt"
A770B_REFUSE=/nonexistent bash "$here/harness/capture_task.sh" selftest-big "$r" "$t/build.log" >/dev/null 2>&1; bc=$?
if [ "$bc" = 0 ] && grep -q '## server-side timings' "$A770B_DATA/results/selftest-big.task.md" && [ "$(seat_dirty "$r" | wc -l)" = 0 ]; then echo "ok   capture: a change over 400 lines is captured whole and the seat is reset"; else echo "FAIL capture aborted on a long diff (exit $bc) or left the seat dirty"; fail=1; fi
echo "MARKER-$$" > "$t/secret"; ln -s "$t/secret" "$r/leak"
A770B_REFUSE=/nonexistent bash "$here/harness/capture_task.sh" selftest-link "$r" "$t/build.log" >/dev/null 2>&1
if grep -q "MARKER-$$" "$A770B_DATA/results/selftest-link.task.md" "$A770B_DATA/results/selftest-link.patch" 2>/dev/null; then echo "FAIL capture read through a symlink"; fail=1; else echo "ok   capture: a symlink is named, never read"; fi
# docker logs has no --no-color (unknown flag; discarding stderr made C9 look like it had no container log)
if grep -q -- '--no-color' "$here/harness/capture_task.sh"; then echo "FAIL capture: docker logs still passes --no-color, which this docker refuses"; fail=1
elif ! grep -q 'emit_llama_timings\|emit_prompt_tokens_from_build' "$here/harness/capture_task.sh" && [ "$(grep -c 'engine_record.py" capture' "$here/harness/capture_task.sh")" -ge 2 ]; then echo "ok   capture: docker logs has no --no-color and both capture paths call engine_record.py capture"
else echo "FAIL capture: an emit function survived or a capture path does not call engine_record.py capture"; fail=1; fi
# a stub docker that prints a llama.cpp slot log: capture must report n_gen_max from it, not "timings unavailable"
mkdir -p "$t/bin"
cat > "$t/bin/docker" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "$0.args"
cat "$0.log" >&2
EOF
chmod +x "$t/bin/docker"
cat > "$t/bin/docker.log" <<'LOG'
print_timing: id  0 | task 7 | n_gen =    100, tg =   4.49 t/s
print_timing: id  0 | task 7 | n_gen =  10082, tg =   4.49 t/s
slot release: id  0 | task 7 | stop processing: n_tokens = 21446, truncated = 0
prompt eval time =     15880.00 ms /  1601 tokens (    9.92 ms per token,   100.80 tokens per second)
eval time =     2245000.00 ms / 10082 tokens (  222.67 ms per token,     4.49 tokens per second)
LOG
r2="$t/capseat"; git init -q "$r2"; ( cd "$r2" && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m init )
rm -f -- "$A770B_DATA/logs/run-since"
A770B_REFUSE=/nonexistent A770B_SERVED_ENGINE=llama.cpp A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-n-gen-open "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'context was not measured' "$A770B_DATA/results/selftest-n-gen-open.task.md" \
  && ! grep -q 'n_gen_max=' "$A770B_DATA/results/selftest-n-gen-open.task.md"
then echo "ok   capture: a llama.cpp log with no start stamp is not this run"
else echo "FAIL capture: a llama.cpp log with no start stamp was counted"; fail=1; fi
if [ ! -s "$t/bin/docker.args" ]; then echo "ok   capture: a missing stamp does not read the container log"
else echo "FAIL capture: a missing stamp still ran docker"; fail=1; fi
printf '%s\n' '2020-01-01T00:00:00Z' > "$A770B_DATA/logs/run-since"
A770B_REFUSE=/nonexistent A770B_SERVED_ENGINE=llama.cpp A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-n-gen "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'n_gen_max=10082' "$A770B_DATA/results/selftest-n-gen.task.md" && grep -q 'turns_n_gen_ge_10000=1' "$A770B_DATA/results/selftest-n-gen.task.md" \
  && grep -F -q -x 'logs --since 2020-01-01T00:00:00Z a770-builder-llama-1' "$t/bin/docker.args"
then echo "ok   capture: a container log's last n_gen per turn is recorded, including a turn at the 10000 budget"
else echo "FAIL capture: stub llama log did not yield n_gen_max=10082 or was not limited to the stamp"; fail=1; fi
: > "$t/bin/docker.args"
printf '%s\n' '   ' > "$A770B_DATA/logs/run-since"
A770B_REFUSE=/nonexistent A770B_SERVED_ENGINE=llama.cpp A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-n-gen-blank "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'context was not measured' "$A770B_DATA/results/selftest-n-gen-blank.task.md" \
  && ! grep -q 'n_gen_max=' "$A770B_DATA/results/selftest-n-gen-blank.task.md" \
  && [ ! -s "$t/bin/docker.args" ]
then echo "ok   capture: a blank start stamp is not this run"
else echo "FAIL capture: a blank start stamp was counted or still ran docker"; fail=1; fi
printf '%s\n' '2020-01-01T00:00:00Z' > "$A770B_DATA/logs/run-since"
printf '%s\n' '[{"prompt_tokens":11,"completion_tokens":2,"total_tokens":13,"reasoning_tokens":0}]' > "$A770B_DATA/logs/usage.json"
A770B_REFUSE=/nonexistent A770B_ATTACHED=1 A770B_SERVED_ENGINE=sglang A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-usage "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'requests=1 prompt_tokens_total=11 gen_tokens_total=2' "$A770B_DATA/results/selftest-usage.task.md" \
  && grep -q 'rates not measured' "$A770B_DATA/results/selftest-usage.task.md" \
  && ! grep -q 'n_gen_max=' "$A770B_DATA/results/selftest-usage.task.md"
then echo "ok   capture: an attached sglang run reads the usage file and not the container log"
else echo "FAIL capture: attached sglang did not read the usage file"; fail=1; fi
printf '%s\n' '[{"prompt_tokens":6,"completion_tokens":1,"total_tokens":7,"cached_tokens":4}]' > "$A770B_DATA/logs/usage.json"
A770B_REFUSE=/nonexistent A770B_ATTACHED=1 A770B_SERVED_ENGINE=vllm A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-vllm "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'requests=1 prompt_tokens_total=6 gen_tokens_total=1' "$A770B_DATA/results/selftest-vllm.task.md" \
  && grep -q 'cached_tokens_total=4' "$A770B_DATA/results/selftest-vllm.task.md" \
  && ! grep -q 'n_gen_max=' "$A770B_DATA/results/selftest-vllm.task.md"
then echo "ok   capture: an attached vllm run reads the usage file, including cached tokens"
else echo "FAIL capture: attached vllm did not read the usage file"; fail=1; fi
A770B_REFUSE=/nonexistent A770B_ATTACHED=1 A770B_SERVED_ENGINE='' A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-unnamed "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'rates not measured' "$A770B_DATA/results/selftest-unnamed.task.md" \
  && grep -q 'context was not measured' "$A770B_DATA/results/selftest-unnamed.task.md" \
  && ! grep -q 'n_gen_max=' "$A770B_DATA/results/selftest-unnamed.task.md"
then echo "ok   capture: an attached run with no recorded engine does not read the container log"
else echo "FAIL capture: an unnamed attached engine fell through to the container log"; fail=1; fi
A770B_REFUSE=/nonexistent A770B_ATTACHED='' A770B_SERVED_ENGINE='' A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-noengine "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'context was not measured' "$A770B_DATA/results/selftest-noengine.task.md" \
  && ! grep -q 'n_gen_max=' "$A770B_DATA/results/selftest-noengine.task.md"
then echo "ok   capture: a run with no recorded engine does not read the container log"
else echo "FAIL capture: an empty engine fell through to the container log"; fail=1; fi
printf '%s\n' '{"usage":{"prompt_tokens":5},"choices":[]}' > "$t/build-fake.log"
: > "$t/bin/docker.log"
A770B_REFUSE=/nonexistent A770B_SERVED_ENGINE=llama.cpp A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-transcript "$r2" "$t/build-fake.log" >/dev/null 2>&1
transcript_section=$(awk 'BEGIN{p=0} /^## server-side timings during the run$/{p=1; buf=""; next} p{buf=buf $0 ORS} END{printf "%s", buf}' "$A770B_DATA/results/selftest-transcript.task.md")
if printf '%s\n' "$transcript_section" | grep -q 'context was not measured' \
  && ! printf '%s\n' "$transcript_section" | grep -q 'prompt_tokens_total=5'
then echo "ok   capture: a llama.cpp run with no container timings does not count the transcript"
else echo "FAIL capture: the transcript supplied a llama.cpp count"; fail=1; fi
# The stub log has the timing lines again. The default docker prints them on stderr and
# nothing for inspect, so deleting the attached check would count this log.
cat > "$t/bin/docker.log" <<'LOG'
print_timing: id  0 | task 7 | n_gen =  10082, tg =   4.49 t/s
prompt eval time =     15880.00 ms /  1601 tokens (    9.92 ms per token,   100.80 tokens per second)
eval time =     2245000.00 ms / 10082 tokens (  222.67 ms per token,     4.49 tokens per second)
LOG
A770B_REFUSE=/nonexistent A770B_ATTACHED=1 A770B_SERVED_ENGINE=llama.cpp A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-attached-llama "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'context was not measured' "$A770B_DATA/results/selftest-attached-llama.task.md" \
  && ! grep -q 'n_gen_max=' "$A770B_DATA/results/selftest-attached-llama.task.md"
then echo "ok   capture: an attached llama.cpp run whose container is not this server is unmeasured"
else echo "FAIL capture: an attached llama.cpp run read a container that was not shown to be the server"; fail=1; fi
cat > "$t/bin/docker-prove" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "$0.args"
case "$1" in
  inspect) cat "$0.inspect" ;;
  *) cat "$0.log" >&2 ;;
esac
EOF
chmod +x "$t/bin/docker-prove"
cp -- "$t/bin/docker.log" "$t/bin/docker-prove.log"
attached_unmeasured(){
  printf '%s\n' "$2" > "$t/bin/docker-prove.inspect"
  A770B_REFUSE=/nonexistent A770B_ATTACHED=1 A770B_SERVED_ENGINE=llama.cpp A770B_PORT=30260 A770B_HOST="$3" A770B_DOCKER="$t/bin/docker-prove" \
    bash "$here/harness/capture_task.sh" "$1" "$r2" "$t/build.log" >/dev/null 2>&1
  if grep -q 'context was not measured' "$A770B_DATA/results/$1.task.md" \
    && ! grep -q 'n_gen_max=' "$A770B_DATA/results/$1.task.md"
  then echo "ok   capture: $4"
  else echo "FAIL capture: $4"; fail=1; fi
}
: > "$t/bin/docker-prove.args"
rm -f -- "$A770B_DATA/logs/run-since"
printf '%s\n' 'true {"30260/tcp":[{"HostIp":"127.0.0.1","HostPort":"30260"}]}' > "$t/bin/docker-prove.inspect"
A770B_REFUSE=/nonexistent A770B_ATTACHED=1 A770B_SERVED_ENGINE=llama.cpp A770B_PORT=30260 A770B_HOST=127.0.0.1 A770B_DOCKER="$t/bin/docker-prove" bash "$here/harness/capture_task.sh" selftest-attached-nostamp "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'context was not measured' "$A770B_DATA/results/selftest-attached-nostamp.task.md" \
  && ! grep -q 'n_gen_max=' "$A770B_DATA/results/selftest-attached-nostamp.task.md" \
  && [ ! -s "$t/bin/docker-prove.args" ]
then echo "ok   capture: an attached llama.cpp run with no stamp does not run docker"
else echo "FAIL capture: an attached llama.cpp run with no stamp ran docker or was counted"; fail=1; fi
printf '%s\n' '2020-01-01T00:00:00Z' > "$A770B_DATA/logs/run-since"
attached_unmeasured selftest-attached-stopped 'false {"30260/tcp":[{"HostIp":"127.0.0.1","HostPort":"30260"}]}' 127.0.0.1 "a stopped container that publishes this port is unmeasured"
attached_unmeasured selftest-attached-otherport 'true {"9999/tcp":[{"HostIp":"127.0.0.1","HostPort":"9999"}]}' 127.0.0.1 "a running container on another port is unmeasured"
attached_unmeasured selftest-attached-remote 'true {"30260/tcp":[{"HostIp":"0.0.0.0","HostPort":"30260"}]}' 10.9.8.7 "a remote host is not this machine's container"
attached_unmeasured selftest-attached-split 'true {"8080/tcp":[{"HostIp":"127.0.0.1","HostPort":"30260"},{"HostIp":"10.9.8.7","HostPort":"9999"}]}' 10.9.8.7 "a port and an address from two bindings are not one server"
attached_unmeasured selftest-attached-lan 'true {"30260/tcp":[{"HostIp":"10.9.8.7","HostPort":"30260"}]}' 127.0.0.1 "a loopback host is not a container published on another address"
printf '%s\n' 'true {"30260/tcp":[{"HostIp":"127.0.0.1","HostPort":"30260"}]}' > "$t/bin/docker-prove.inspect"
A770B_REFUSE=/nonexistent A770B_ATTACHED=1 A770B_SERVED_ENGINE=llama.cpp A770B_PORT=30260 A770B_HOST=127.0.0.1 A770B_DOCKER="$t/bin/docker-prove" bash "$here/harness/capture_task.sh" selftest-attached-proven "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'n_gen_max=10082' "$A770B_DATA/results/selftest-attached-proven.task.md"
then echo "ok   capture: an attached llama.cpp run counts the container that publishes this port on this host"
else echo "FAIL capture: a container shown to be the attached server did not yield its log"; fail=1; fi
printf '%s\n' 'true {"30260/tcp":[{"HostIp":"10.9.8.7","HostPort":"30260"}]}' > "$t/bin/docker-prove.inspect"
A770B_REFUSE=/nonexistent A770B_ATTACHED=1 A770B_SERVED_ENGINE=llama.cpp A770B_PORT=30260 A770B_HOST=10.9.8.7 A770B_DOCKER="$t/bin/docker-prove" bash "$here/harness/capture_task.sh" selftest-attached-samehost "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'n_gen_max=10082' "$A770B_DATA/results/selftest-attached-samehost.task.md"
then echo "ok   capture: an attached llama.cpp run counts the container whose published address is this host"
else echo "FAIL capture: a container publishing this host and port was not counted"; fail=1; fi
printf '%s\n' 'true {"30260/tcp":[{"HostIp":"0.0.0.0","HostPort":"30260"}]}' > "$t/bin/docker-prove.inspect"
A770B_REFUSE=/nonexistent A770B_ATTACHED=1 A770B_SERVED_ENGINE=llama.cpp A770B_PORT=30260 A770B_HOST=127.0.0.1 A770B_DOCKER="$t/bin/docker-prove" bash "$here/harness/capture_task.sh" selftest-attached-any "$r2" "$t/build.log" >/dev/null 2>&1
if grep -q 'n_gen_max=10082' "$A770B_DATA/results/selftest-attached-any.task.md"
then echo "ok   capture: a loopback host counts the container published on every interface"
else echo "FAIL capture: a container published on every interface was not this host"; fail=1; fi
printf '%s\n' '[{"prompt_tokens":99,"completion_tokens":1,"total_tokens":100}]' > "$A770B_DATA/logs/usage.json"
printf '%s\n' '2020-01-01T00:00:00Z' > "$A770B_DATA/logs/run-since"
bash "$here/harness/build_local.sh" >/dev/null 2>&1 || true
A770B_REFUSE=/nonexistent A770B_SERVED_ENGINE=sglang A770B_DOCKER="$t/bin/docker" bash "$here/harness/capture_task.sh" selftest-stale "$r2" "$t/build.log" >/dev/null 2>&1
if [ ! -f "$A770B_DATA/logs/usage.json" ] && [ ! -f "$A770B_DATA/logs/run-since" ] \
  && grep -q 'context was not measured' "$A770B_DATA/results/selftest-stale.task.md" \
  && ! grep -q 'prompt_tokens_total=99' "$A770B_DATA/results/selftest-stale.task.md"
then echo "ok   capture: a refused build drops a stale usage file and log stamp, and the capture does not read them"
else echo "FAIL capture: a stale usage file or log stamp survived a refused build or was counted"; fail=1; fi
printf '%s\n' '{}' > "$t/one.json"
cat > "$t/one.md" <<'EOF'
requests=9 prompt_tokens_total=9 gen_tokens_total=9
## server-side timings during the run
requests=2 prompt_tokens_total=100 gen_tokens_total=40
EOF
if bash "$here/harness/run_one.sh" --timings-only "$t/one.json" "$t/one.md" 7 >/dev/null \
  && python3 - "$t/one.json" <<'PY'
import json, sys
got = json.load(open(sys.argv[1]))["task"]["server_timings"]
want = ["requests=2 prompt_tokens_total=100 gen_tokens_total=40"]
if got != want:
    print("FAIL one-row: server_timings=%r" % got)
    sys.exit(1)
print("ok   one-row: a requests line above the timings heading is not a count")
PY
then :
else echo "FAIL one-row: the reader was not run or kept the decoy"; fail=1; fi
mkdir -p "$t/xdg/a770-builder" "$t/stubbin"
printf '%s\n' 'k-selftest' > "$t/xdg/a770-builder/api.key"; chmod 600 "$t/xdg/a770-builder/api.key"
printf '%s\n' '#!/bin/bash' 'exit 0' > "$t/stubbin/curl"; chmod +x "$t/stubbin/curl"
cat > "$t/stubbin/opencode" <<'EOF'
#!/bin/bash
case "${1:-}" in
  --version) printf '%s\n' '1.19.6'; exit 0 ;;
esac
if [ "${1:-}" = run ] && [ "${2:-}" = --help ]; then
  printf '%s\n' '  --dir   directory to run in'
  exit 0
fi
if [ -f "$A770B_DATA/logs/run-since" ]; then cp -- "$A770B_DATA/logs/run-since" "$A770B_DATA/logs/run-since.at-opencode"; fi
exit 0
EOF
chmod +x "$t/stubbin/opencode"
stamp_profile=${A770B_PROFILES%% *}
rm -f -- "$A770B_DATA/logs/run-since.at-opencode"
SANDBOX=0 A770B_SPEC='' PROFILE="$stamp_profile" PATH="$t/stubbin:$PATH" bash "$here/harness/build_local.sh" "$r2" "stamp" >/dev/null 2>&1
if [ -f "$A770B_DATA/logs/run-since.at-opencode" ] \
  && grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{9}Z$' "$A770B_DATA/logs/run-since.at-opencode"
then echo "ok   build: the start stamp is written, with a fraction of a second, before opencode runs"
else echo "FAIL build: the start stamp was missing or whole seconds when opencode started"; fail=1; fi
bridge=$(awk '/SERVED_ENGINE/,/^  esac$/' "$here/harness/sandbox_run.sh")
sglang_arm=$(printf '%s\n' "$bridge" | awk '/sglang\|vllm/,/;;/')
other_arm=$(printf '%s\n' "$bridge" | awk '/^    \*)/,/;;/')
if printf '%s\n' "$sglang_arm" | grep -q 'usage_tap.py' \
  && printf '%s\n' "$sglang_arm" | grep -q -- '--out "$A770B_DATA/logs/usage.json"' \
  && printf '%s\n' "$other_arm" | grep -q 'socat' \
  && ! printf '%s\n' "$other_arm" | grep -q 'usage_tap.py'
then echo "ok   sandbox: sglang and vllm start the usage tap, and any other engine keeps socat"
else echo "FAIL sandbox: the bridge does not follow the recorded engine"; fail=1; fi
grep -q 'run lock:' "$here/skills/local-build/scripts/local-build.sh" && grep -q '"seat: ' "$here/skills/local-build/scripts/local-build.sh" || { echo "FAIL status does not report the lock and the seat"; fail=1; }
# verify used to substitute 1500s whenever --timeout was omitted, so a slow grader became a timeout.
if grep -q 'verify $label · timeout=none' "$here/skills/local-build/scripts/local-build.sh" \
  && grep -q 'FAIL (exit 124)' "$here/skills/local-build/scripts/local-build.sh" \
  && ! grep -q 'timeout:-1500' "$here/skills/local-build/scripts/local-build.sh"
then echo "ok   verify: an omitted --timeout is not a clock"
else echo "FAIL verify still defaults a clock"; fail=1; fi
# the run specification: the renderer refuses what the floor must not admit (I2), renders the floor after every addition
# (I1, I9), the build script accepts the long profile (I10), and the capture keeps the snapshot and the echo (I8)
RP="$here/harness/render_profile.py"; TPL="$here/config/opencode.profile.template.jsonc"; sd="$t/specseat"; mkdir -p "$sd"; echo "card text" > "$sd/card.md"
spec_refused(){ printf '%s' "$2" > "$t/spec.json"; if python3 "$RP" check --spec "$t/spec.json" --seat "$sd" 2>/dev/null; then echo "FAIL spec: $1 was admitted"; fail=1; else echo "ok   spec: $1 is refused"; fi; }
spec_refused "an unknown key" '{"skills":[]}'
spec_refused "a nested unknown key" '{"verify":{"timeout":5}}'
spec_refused "a git pattern" '{"bash_allow":["git push *"]}'
spec_refused "a bare wildcard" '{"bash_allow":["*"]}'
spec_refused "a card outside the seat" '{"card":"../spec.json"}'
spec_refused "a fit with a bad shape" '{"fit":{"estimate_s":600,"context_tokens":4000,"thinking":"off"}}'
spec_refused "a fit with a zero estimate" '{"fit":{"estimate_s":0,"context_tokens":4000,"thinking":"off","task":"s2-backend"}}'
printf '%s' '{"fit":{"estimate_s":600,"context_tokens":4000,"thinking":"off","task":"s2-backend"}}' > "$t/spec-fit.json"
if python3 "$RP" check --spec "$t/spec-fit.json" --seat "$sd" >/dev/null 2>&1; then echo "ok   spec: a well-formed fit is accepted"
else echo "FAIL spec: a well-formed fit was refused"; fail=1; fi
fn=$(awk 'BEGIN{p=0} /^stage_outcome\(\)\{/{p=1} p{print} p && /^\}/{exit}' "$here/harness/run_suite.sh")
if printf '%s\n' "$fn" | grep -q 'TIMEOUT_S\|timeout_s\|-ge\|-gt'; then
  echo "FAIL suite: stage_outcome compares the wall to timeout_s"; fail=1
else echo "ok   suite: stage_outcome does not compare the wall to timeout_s"; fi
spec_refused "a card over the limit" "{\"card\":{\"text\":\"$(head -c 8001 /dev/zero | tr '\0' x)\"}}"
ln -s "$t/spec.json" "$t/spec-link.json"; printf '{}' > "$t/spec.json"
if python3 "$RP" check --spec "$t/spec-link.json" --seat "$sd" 2>/dev/null; then echo "FAIL spec: a symlinked specification was admitted"; fail=1; else echo "ok   spec: a symlinked specification is refused"; fi
printf '{"bash_allow":["make check"],"card":"card.md","scope":{"edit":["a.py"]}}' > "$t/spec.json"
if python3 "$RP" render --template "$TPL" --out "$t/p.jsonc" --baseurl u --apikey k-selftest --ctx 1 --output 1 --name fast --spec "$t/spec.json" --seat "$sd" --echo "$t/p.echo.json" 2>/dev/null; then
  python3 - "$t/p.jsonc" "$t/p.echo.json" <<'PY' || fail=1
import json,sys,re
t=open(sys.argv[1]).read(); b=t[t.index('"bash": {'):]; e=json.load(open(sys.argv[2]))
ok=True
if not (b.index('"make check": "allow"') < b.index('"git commit*": "deny"')): print("FAIL floor: the caller's pattern is not before the floor"); ok=False
last_allow=b.rfind('"allow"'); first_floor=b.index('"git commit*": "deny"')
if not (last_allow < first_floor): print("FAIL floor: an allow renders after the floor"); ok=False
d=json.loads("\n".join(l for l in t.splitlines() if not l.lstrip().startswith("//")))
if d["permission"]["edit"]!={"*":"deny","a.py":"allow"}: print("FAIL scope: edit rules wrong"); ok=False
if d["agent"]["local-builder"]["prompt"].strip()!="card text": print("FAIL card: prompt is not the card"); ok=False
if "k-selftest" in json.dumps(e): print("FAIL echo: the key leaked into the echo"); ok=False
if len(e.get("rendered_sha256",""))!=64: print("FAIL echo: no rendered hash"); ok=False
print("ok   spec: the caller's pattern renders before the floor, the floor after every allow, the card and the scope land, the echo carries the hash and not the key" if ok else "FAIL spec render")
sys.exit(0 if ok else 1)
PY
else echo "FAIL spec: a valid specification was refused"; fail=1; fi
grep -q 'a770b_is_profile "\$PROFILE"' "$here/harness/build_local.sh" && echo "ok   build: the long profile is accepted" || { echo "FAIL build_local.sh rejects the long profile"; fail=1; }
printf '%s\n' "$t/p.echo.json" > "$A770B_DATA/logs/last-build.echo.path"
A770B_REFUSE=/nonexistent A770B_SPEC="$t/spec.json" bash "$here/harness/capture_task.sh" selftest-spec "$r" "$t/build.log" >/dev/null 2>&1
if [ -f "$A770B_DATA/results/selftest-spec.spec.json" ] && [ -f "$A770B_DATA/results/selftest-spec.echo.json" ] && grep -q '## run specification' "$A770B_DATA/results/selftest-spec.task.md" && grep -q 'rendered_sha256' "$A770B_DATA/results/selftest-spec.task.md"; then echo "ok   capture: the specification and its echo are kept beside the patch and printed"; else echo "FAIL capture did not keep or print the specification"; fail=1; fi
# the linter over every bash file, when a shellcheck can be found: on PATH, or through uvx (shellcheck-py bundles the binary, --offline so the cache decides); inside the sandbox neither exists, and the check reports itself skipped rather than failing offline
if command -v shellcheck >/dev/null 2>&1; then SC="shellcheck"; elif command -v uvx >/dev/null 2>&1 && uvx --offline --from shellcheck-py shellcheck --version >/dev/null 2>&1; then SC="uvx --offline --from shellcheck-py shellcheck"; else SC=""; fi
if [ -n "$SC" ]; then
  if $SC -S warning "$here"/harness/*.sh "$here"/skills/local-build/scripts/*.sh "$here"/tests/*.sh "$here"/release.sh; then echo "ok   shellcheck: no finding at warning level or above"; else echo "FAIL shellcheck: findings at warning level or above, listed above"; fail=1; fi
else echo "skip shellcheck: none on PATH and none in the uv cache (install shellcheck, or once online: uvx --from shellcheck-py shellcheck --version)"; fi
# KU3 — harness/run_suite.sh: a fake local-build.sh (A770B_LOCAL_BUILD) stands in for the real one, so the runner is
# proved without the card. A throwaway kit/ fixture: three stages (one that verifies PASS, one that verifies FAIL,
# and one commentary-only stage — "counts_toward_pass": false, always PASS, standing in for S0 — that must NOT
# move the totals) plus one reference exercise (kit/reference/reference.json, appended after the stages); the
# fixture never touches the real kit/ another unit is writing. Checks the runner's own per-stage export of
# kit/seat/ (kit/hidden/solutions/<id>/ pasted for every preceding stage — s0-pass's solution file must be in the
# seat by the time s1-fail runs, s1-fail's own solution by the time s2-note runs, and ref-cpp-example's export
# must carry neither, being a plain export — the fake local-build.sh's run case `ls`s the seat it was given so
# this can be checked), its results JSON (one PASS, one FAIL, the failing id named, the commentary stage present
# but excluded, the reference entry present, each stage's "seat_state" naming what was pasted) and that
# suite_report.py --json reports on it.
ku3="$t/ku3"; mkdir -p "$ku3/seat" "$ku3/tasks" "$ku3/reference" "$ku3/hidden/solutions/s0-pass" "$ku3/hidden/solutions/s1-fail" "$ku3/seat-ls"
echo "fixture" > "$ku3/seat/README.md"
echo "s0-pass solved" > "$ku3/hidden/solutions/s0-pass/SOLVED-s0-pass.marker"
echo "s1-fail solved" > "$ku3/hidden/solutions/s1-fail/SOLVED-s1-fail.marker"
for st in s0-pass s1-fail s2-note ref-cpp-example; do
  echo "brief $st" > "$ku3/tasks/$st.md"
  printf '{}' > "$ku3/tasks/$st.spec.json"
done
cat > "$ku3/suite.json" <<JSON
{"suite": "SUITE-TEST", "kit_version": "1", "stages": [
  {"id": "s0-pass", "language": "python", "brief": "$ku3/tasks/s0-pass.md", "spec": "$ku3/tasks/s0-pass.spec.json",
   "grader": {"working": null, "conformance": null, "budget_lines": 100, "rubric": null}},
  {"id": "s1-fail", "language": "python", "brief": "$ku3/tasks/s1-fail.md", "spec": "$ku3/tasks/s1-fail.spec.json",
   "grader": {"working": null, "conformance": null, "budget_lines": 100, "rubric": null}},
  {"id": "s2-note", "language": "prose", "brief": "$ku3/tasks/s2-note.md", "spec": "$ku3/tasks/s2-note.spec.json",
   "grader": {"working": null, "conformance": null, "budget_lines": 60, "rubric": null}, "counts_toward_pass": false}
]}
JSON
cat > "$ku3/reference/reference.json" <<JSON
{"entries": [{"id": "ref-cpp-example", "language": "cpp", "brief": "$ku3/tasks/ref-cpp-example.md",
  "spec": "$ku3/tasks/ref-cpp-example.spec.json", "grader": {"working": null, "conformance": null, "budget_lines": 50, "rubric": null}}]}
JSON
rm -f "$ku3/argv.log"
cat > "$ku3/fake-local-build.sh" <<'FAKE'
#!/usr/bin/env bash
set -uo pipefail
printf '%s\n' "$*" >> "$KU3_ARGV_LOG"
case "${1:-}" in
  run)
    shift; WT="$1"; BRIEF="$2"; shift 2
    label="fake-$(basename "$BRIEF" .md)"
    ls "$WT" > "$KU3_SEAT_LS_DIR/$label.ls" 2>/dev/null || true
    mkdir -p "$A770B_DATA/results"
    { echo "# fake capture"; echo "requests=9 prompt_tokens_total=9 gen_tokens_total=9"; echo "## server-side timings during the run"; echo "requests=2 prompt_tokens_total=100 gen_tokens_total=40"; } > "$A770B_DATA/results/$label.task.md"
    { echo "--- a/x.py"; echo "+++ b/x.py"; echo "+line one"; echo "+line two"; } > "$A770B_DATA/results/$label.patch"
    echo "▶ capture: $A770B_DATA/results/$label.task.md — review it before merging; the worktree has been reset to clean."
    exit 0 ;;
  verify)
    shift; label="$1"; shift
    case "$label" in *fail*) rc=1; verdict="FAIL (exit 1)" ;; *) rc=0; verdict="PASS (exit 0)" ;; esac
    mkdir -p "$A770B_DATA/results"; echo "verdict: $verdict" > "$A770B_DATA/results/$label.verify.md"
    exit "$rc" ;;
  stop|serve) exit 0 ;;
  *) exit 2 ;;
esac
FAKE
chmod +x "$ku3/fake-local-build.sh"
ku3_profiles="$t/ku3-profiles"
mkdir -p "$ku3_profiles"
cp "$here/config/registry/a770.display.json" "$ku3_profiles/a770.display.json"
rm -f "$A770B_DATA"/results/qwen35-9b-q4km-vulkan-suite-*.json
out=$(A770B_PROFILES_FILE="$ku3_profiles/a770.display.json" A770B_LOCAL_BUILD="$ku3/fake-local-build.sh" KU3_ARGV_LOG="$ku3/argv.log" KU3_SEAT_LS_DIR="$ku3/seat-ls" bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$t/ku3-seat" --suite "$ku3/suite.json" 2>&1); rc=$?
res=$(ls -t "$A770B_DATA"/results/qwen35-9b-q4km-vulkan-suite-*.json 2>/dev/null | head -1)
if [ "$rc" = 0 ] && [ -n "$res" ] && python3 - "$res" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
ids = [x["id"] for x in d["stages"]]
assert ids == ["s0-pass", "s1-fail", "s2-note", "ref-cpp-example"], ids
s = {x["id"]: x for x in d["stages"]}
assert s["s0-pass"]["working"] is True, s["s0-pass"]
assert s["s0-pass"]["requests"] == 2 and s["s0-pass"]["prompt_tokens"] == 100 and s["s0-pass"]["gen_tokens"] == 40, s["s0-pass"]
assert s["s1-fail"]["working"] is False, s["s1-fail"]
assert s["s2-note"]["working"] is True and s["s2-note"]["counts_toward_pass"] is False, s["s2-note"]
assert s["ref-cpp-example"]["working"] is True, s["ref-cpp-example"]
assert s["s0-pass"]["seat_state"] == [], s["s0-pass"]
assert s["s1-fail"]["seat_state"] == ["s0-pass"], s["s1-fail"]
assert s["s2-note"]["seat_state"] == ["s0-pass", "s1-fail"], s["s2-note"]
assert s["ref-cpp-example"]["seat_state"] == [], s["ref-cpp-example"]
sys.exit(0)
PY
then echo "ok   suite: run_suite.sh records one PASS, one FAIL (s1-fail named), one excluded commentary stage (s2-note), the reference entry, and each stage's seat_state"
else echo "FAIL suite: run_suite.sh output/results wrong (rc=$rc res=$res)"; printf '%s\n' "$out" | tail -20; fail=1
fi
# the per-stage seat export: s1-fail's seat carried s0-pass's solution file (stage two saw stage one's solved
# work), s2-note's carried both, and ref-cpp-example (a reference exercise) is a plain export carrying neither —
# the fake local-build.sh's run case recorded an `ls` of the seat it was handed for each stage under $ku3/seat-ls.
if grep -q '^SOLVED-s0-pass\.marker$' "$ku3/seat-ls/fake-s0-pass.ls" 2>/dev/null; then
  echo "FAIL suite: s0-pass's own (first) seat already carried a solution file"; fail=1
elif ! grep -q '^SOLVED-s0-pass\.marker$' "$ku3/seat-ls/fake-s1-fail.ls" 2>/dev/null; then
  echo "FAIL suite: s1-fail's seat did not carry s0-pass's solution file — $ku3/seat-ls/fake-s1-fail.ls"; fail=1
elif ! { grep -q '^SOLVED-s0-pass\.marker$' "$ku3/seat-ls/fake-s2-note.ls" 2>/dev/null && grep -q '^SOLVED-s1-fail\.marker$' "$ku3/seat-ls/fake-s2-note.ls" 2>/dev/null; }; then
  echo "FAIL suite: s2-note's seat did not carry both preceding stages' solution files — $ku3/seat-ls/fake-s2-note.ls"; fail=1
elif grep -qE '^SOLVED-(s0-pass|s1-fail)\.marker$' "$ku3/seat-ls/fake-ref-cpp-example.ls" 2>/dev/null; then
  echo "FAIL suite: ref-cpp-example's seat (a reference exercise) carried a main-suite solution file — it must be a plain export"; fail=1
else
  echo "ok   suite: the stage-two seat saw the stage-one solution file (and stage three both, and the reference exercise neither)"
fi
# Defect 3 (export_reference_seat half): $t/ku3-seat is whatever the LAST stage of the run above left in place —
# ref-cpp-example, a reference exercise, so export_reference_seat's own commit — and the fake local-build.sh never
# touches or resets it, so it still reads exactly as exported. It must carry the build-artefact .gitignore.
if [ -f "$t/ku3-seat/.gitignore" ] && grep -qx 'CMakeFiles/' "$t/ku3-seat/.gitignore" && grep -qx '__pycache__/' "$t/ku3-seat/.gitignore"; then
  echo "ok   suite: export_reference_seat's export (ref-cpp-example) carries the build-artefact .gitignore"
else
  echo "FAIL suite: $t/ku3-seat has no .gitignore, or it is missing an expected pattern"; fail=1
fi
# the fake local-build.sh's own argv, recorded per call: a "run ... --spec ... --profile ... --measure
# --override-lock --replace" line and a "verify fake-<id>" line per stage, in order, and no reviewer
# step (stop/serve) since --reviewer was not given
if [ -f "$ku3/argv.log" ] && python3 - "$ku3/argv.log" <<'PY'
import re, sys
lines = [l for l in open(sys.argv[1]).read().splitlines() if l.strip()]
ids = ["s0-pass", "s1-fail", "s2-note", "ref-cpp-example"]
assert len(lines) == 2 * len(ids), lines
run_re = re.compile(
    r"^run \S+ \S+ --spec \S+ --profile qwen35-9b-q4km-vulkan --measure --override-lock --replace$"
)
for i, id_ in enumerate(ids):
    run_line, verify_line = lines[2 * i], lines[2 * i + 1]
    assert run_re.match(run_line), (id_, run_line)
    assert verify_line.startswith(f"verify fake-{id_} "), (id_, verify_line)
assert not any(l.split()[0] in ("stop", "serve") for l in lines), "reviewer step present with no --reviewer"
sys.exit(0)
PY
then echo "ok   suite: the fake local-build.sh's argv shows run --spec --profile then verify <label>, in order, no reviewer step"
else echo "FAIL suite: the recorded argv did not match (see $ku3/argv.log)"; [ -f "$ku3/argv.log" ] && cat "$ku3/argv.log"; fail=1
fi
# KU3b — Defect 1: --stages must filter kit/reference/reference.json's own entries exactly as it filters
# kit/suite.json's stages (an exact id, or its prefix before the first "-"). Before the fix, --stages left the
# reference exercises entirely unfiltered, so a request for one ordinary stage silently pulled in all three of
# them too — an hour of card time nobody asked for. Same ku3 fixture, reused: a filter naming only the main
# stage s1-fail must run s1-fail alone (not ref-cpp-example), a filter naming only the reference exercise
# ref-cpp-example must run it alone (no main stage matches it), and both must be named in a line printed before
# the first stage starts.
rm -f "$ku3/argv.log"
outF=$(A770B_PROFILES_FILE="$ku3_profiles/a770.display.json" A770B_LOCAL_BUILD="$ku3/fake-local-build.sh" KU3_ARGV_LOG="$ku3/argv.log" KU3_SEAT_LS_DIR="$ku3/seat-ls" bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$t/ku3-seat-b" --suite "$ku3/suite.json" --stages s1-fail 2>&1); rcF=$?
if [ "$rcF" = 0 ] && printf '%s\n' "$outF" | grep -q -- '--stages s1-fail selects: s1-fail' \
  && [ -f "$ku3/argv.log" ] && [ "$(grep -c '^run ' "$ku3/argv.log")" = 1 ] \
  && grep -q "$ku3/tasks/s1-fail.md" "$ku3/argv.log" && ! grep -q 'ref-cpp-example' "$ku3/argv.log"
then echo "ok   suite: --stages s1-fail filters the reference exercises exactly as the main stages (s1-fail alone ran, ref-cpp-example did not) and announces the selection before the first stage starts"
else echo "FAIL suite: --stages s1-fail did not select exactly s1-fail (see $ku3/argv.log, output below)"; printf '%s\n' "$outF" | tail -10; fail=1
fi
rm -f "$ku3/argv.log"
outF2=$(A770B_PROFILES_FILE="$ku3_profiles/a770.display.json" A770B_LOCAL_BUILD="$ku3/fake-local-build.sh" KU3_ARGV_LOG="$ku3/argv.log" KU3_SEAT_LS_DIR="$ku3/seat-ls" bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$t/ku3-seat-c" --suite "$ku3/suite.json" --stages ref-cpp-example 2>&1); rcF2=$?
if [ "$rcF2" = 0 ] && printf '%s\n' "$outF2" | grep -q -- '--stages ref-cpp-example selects: ref-cpp-example' \
  && [ -f "$ku3/argv.log" ] && [ "$(grep -c '^run ' "$ku3/argv.log")" = 1 ] && grep -q 'ref-cpp-example' "$ku3/argv.log"
then echo "ok   suite: --stages also selects a reference exercise on its own (ref-cpp-example alone, no main stage matched it)"
else echo "FAIL suite: --stages ref-cpp-example did not select exactly the reference exercise (see $ku3/argv.log, output below)"; printf '%s\n' "$outF2" | tail -10; fail=1
fi
if [ -n "$res" ]; then
  # four stages are in the results (s0-pass, s1-fail, s2-note, ref-cpp-example) but s2-note carries
  # "counts_toward_pass": false, so the totals below must read as if it were never run: briefs=3, runs=3,
  # passed=2 (s0-pass and ref-cpp-example), exactly as if only the three counted stages existed.
  jout=$(python3 "$here/harness/suite_report.py" "$res" --json 2>/dev/null)
  if printf '%s' "$jout" | python3 -c '
import json, sys
d = json.loads(sys.stdin.read())
need = {"briefs", "runs", "passed", "timeouts", "mean_wall_s", "source", "instrument"}
assert set(d.keys()) == need, d
assert d["briefs"] == 3 and d["runs"] == 3 and d["passed"] == 2 and d["timeouts"] == 0, d
assert d["instrument"] == "SUITE-TEST@1", d
' 2>/dev/null; then echo "ok   suite: suite_report.py --json excludes the counts_toward_pass:false stage from all totals (timeouts=0, none of this fixture's stages timed out)"
  else echo "FAIL suite: suite_report.py --json wrong: $jout"; fail=1
  fi
else echo "FAIL suite: no results file to report on"; fail=1
fi
# U8 — nothing is deleted before the policy that protects it has run. run_suite.sh --fresh REMOVES the seat path it
# is handed, and both seat exports remove it again on every call; guard_path_policy (harness/guard.sh) now judges
# that path first. Each check puts a witness file in the tree BEFORE the run and asserts THE WITNESS SURVIVES: the
# exit code is not the point, a protected tree losing its contents is. Every path here is made under $t by this
# file, and the "harness's own project directory" check runs against a THROWAWAY project ($u8/proj, holding only
# what env.sh needs), never against the real checkout — a check that proves a deletion must not risk performing it.
u8="$t/u8"; mkdir -p "$u8/refused/live/deep" "$u8/good" "$u8/proj/harness" "$u8/proj/config" "$u8/proj/inside/deep"
echo "witness" > "$u8/refused/live/deep/witness.txt"
echo "witness" > "$u8/proj/inside/deep/witness.txt"
cp "$here/harness/profiles.py" "$here/harness/cards.py" "$here/harness/profiling_contract.py" "$here/harness/live_backend.py" "$here/harness/compose_override.py" "$here/harness/seat_profile.py" "$u8/proj/harness/"
mkdir -p "$u8/proj/config/registry"
cp "$here/config/registry/a770.display.json" "$u8/proj/config/registry/a770.display.json"
cp "$here/config/cards.json" "$u8/proj/config/cards.json"
# 1. a seat inside A770B_REFUSE, with --fresh
u8a=$(A770B_PROFILES_FILE="$ku3_profiles/a770.display.json" A770B_REFUSE="$u8/refused" A770B_LOCAL_BUILD="$ku3/fake-local-build.sh" KU3_ARGV_LOG="$ku3/argv.log" KU3_SEAT_LS_DIR="$ku3/seat-ls" \
      bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$u8/refused/live" --suite "$ku3/suite.json" --fresh 2>&1); u8a_rc=$?
if [ ! -f "$u8/refused/live/deep/witness.txt" ]; then echo "FAIL policy: run_suite.sh --fresh DELETED a seat inside A770B_REFUSE before refusing it"; fail=1
elif [ "$u8a_rc" != 2 ]; then echo "FAIL policy: a seat inside A770B_REFUSE was not refused (rc=$u8a_rc)"; printf '%s\n' "$u8a" | tail -5; fail=1
else echo "ok   policy: a refused seat keeps its contents — --fresh deleted nothing"; fi
# 2. a seat inside the harness's own project directory, with --fresh
u8b=$(A770B_PROFILES_FILE="$ku3_profiles/a770.display.json" A770B_PROJECT="$u8/proj" A770B_LOCAL_BUILD="$ku3/fake-local-build.sh" KU3_ARGV_LOG="$ku3/argv.log" KU3_SEAT_LS_DIR="$ku3/seat-ls" \
      bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$u8/proj/inside" --suite "$ku3/suite.json" --fresh 2>&1); u8b_rc=$?
if [ ! -f "$u8/proj/inside/deep/witness.txt" ]; then echo "FAIL policy: run_suite.sh --fresh DELETED a seat inside the harness's own project directory before refusing it"; fail=1
elif [ "$u8b_rc" != 2 ]; then echo "FAIL policy: a seat inside A770B_PROJECT was not refused (rc=$u8b_rc)"; printf '%s\n' "$u8b" | tail -5; fail=1
elif ! printf '%s\n' "$u8b" | grep -q 'harness state or the harness itself'; then echo "FAIL policy: a seat inside A770B_PROJECT exited 2 without guard_path_policy's refusal"; printf '%s\n' "$u8b" | tail -5; fail=1
elif printf '%s\n' "$u8b" | grep -Eq 'registry .* is invalid'; then echo "FAIL policy: a seat inside A770B_PROJECT failed on registry load before guard_path_policy"; printf '%s\n' "$u8b" | tail -5; fail=1
else echo "ok   policy: a seat inside the harness's own project directory keeps its contents and is refused"; fi
# 2b. ancestor of A770B_REFUSE (bidirectional overlap), with --fresh
mkdir -p "$u8/anc/deep/live"
echo "witness" > "$u8/anc/deep/live/witness.txt"
u8_anc=$(A770B_PROFILES_FILE="$ku3_profiles/a770.display.json" A770B_REFUSE="$u8/anc/deep/live" A770B_LOCAL_BUILD="$ku3/fake-local-build.sh" KU3_ARGV_LOG="$ku3/argv.log" KU3_SEAT_LS_DIR="$ku3/seat-ls" \
      bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$u8/anc" --suite "$ku3/suite.json" --fresh 2>&1); u8_anc_rc=$?
if [ ! -f "$u8/anc/deep/live/witness.txt" ]; then echo "FAIL policy: run_suite.sh --fresh DELETED an ancestor containing A770B_REFUSE"; fail=1
elif [ "$u8_anc_rc" != 2 ]; then echo "FAIL policy: an ancestor of A770B_REFUSE was not refused (rc=$u8_anc_rc)"; printf '%s\n' "$u8_anc" | tail -5; fail=1
else echo "ok   policy: an ancestor of a protected path keeps its contents and is refused"; fi
# 3a. ordinary populated directory (no disposable-seat provenance), even with --fresh and git-like shape
mkdir -p "$u8/ordinary/.git"
echo "stale" > "$u8/ordinary/STALE.txt"
git -C "$u8/ordinary" init -q && git -C "$u8/ordinary" add -A && git -C "$u8/ordinary" -c user.name=t -c user.email=t@t commit -q -m "kit seat for fake"
u8_ord=$(A770B_PROFILES_FILE="$ku3_profiles/a770.display.json" A770B_LOCAL_BUILD="$ku3/fake-local-build.sh" KU3_ARGV_LOG="$ku3/argv.log" KU3_SEAT_LS_DIR="$ku3/seat-ls" \
      bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$u8/ordinary" --suite "$ku3/suite.json" --fresh 2>&1); u8_ord_rc=$?
if [ ! -f "$u8/ordinary/STALE.txt" ]; then echo "FAIL policy: run_suite.sh --fresh DELETED an ordinary populated directory without provenance"; fail=1
elif [ "$u8_ord_rc" != 2 ]; then echo "FAIL policy: an ordinary populated directory was not refused (rc=$u8_ord_rc)"; printf '%s\n' "$u8_ord" | tail -5; fail=1
else echo "ok   policy: an ordinary populated directory without provenance is refused even with --fresh"; fi
# 3b. the control: a seat created by run_suite.sh has external provenance, so a later --fresh run replaces it
u8c1=$(A770B_PROFILES_FILE="$ku3_profiles/a770.display.json" A770B_LOCAL_BUILD="$ku3/fake-local-build.sh" KU3_ARGV_LOG="$ku3/argv.log" KU3_SEAT_LS_DIR="$ku3/seat-ls" \
      bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$u8/good" --suite "$ku3/suite.json" 2>&1); u8c1_rc=$?
echo "stale" > "$u8/good/STALE.txt"
u8c=$(A770B_PROFILES_FILE="$ku3_profiles/a770.display.json" A770B_LOCAL_BUILD="$ku3/fake-local-build.sh" KU3_ARGV_LOG="$ku3/argv.log" KU3_SEAT_LS_DIR="$ku3/seat-ls" \
      bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$u8/good" --suite "$ku3/suite.json" --fresh 2>&1); u8c_rc=$?
if [ "$u8c1_rc" = 0 ] && [ "$u8c_rc" = 0 ] && [ ! -e "$u8/good/STALE.txt" ] && [ -d "$u8/good/.git" ]; then
  echo "ok   policy: a legitimate harness seat is accepted and replaced cleanly by --fresh"
else echo "FAIL policy: a legitimate harnessed seat failed on initial or --fresh reuse (rc1=$u8c1_rc rc2=$u8c_rc)"; printf '%s\n' "$u8c1" | tail -10; printf '%s\n' "$u8c" | tail -10; fail=1
fi
# and the policy is the ONE home of the rule: guard_worktree must reach it rather than keep a second copy
grep -q 'guard_path_policy "$real"' "$here/harness/guard.sh" && echo "ok   policy: guard_worktree enforces it through guard_path_policy, not a second copy" || { echo "FAIL guard_worktree no longer routes through guard_path_policy"; fail=1; }
# the two seat exports remove the seat on EVERY call, past the one-time gate above; checks 1 and 2 stop at that gate
# and never reach them, so their ordering is asserted where it lives: in each body, the policy comes before the removal.
for u8site in check_seat_path export_kit_seat export_reference_seat; do
  if sed -n "/^$u8site(){/,/^}/p" "$here/harness/run_suite.sh" | grep -E 'guard_path_policy|rm -rf' | head -1 | grep -q guard_path_policy
  then echo "ok   policy: $u8site runs the policy before it removes anything"
  else echo "FAIL $u8site removes a path before the policy runs"; fail=1; fi
done
# record_measured must land on the copy, including when the stage wall rounds to at least one second.
# The shipped file keeps the fixture profile and stays byte-identical. The new key is the fixture id.
meas="$t/measured-one"
mkdir -p "$meas"
cp "$here/config/registry/a770.display.json" "$meas/a770.display.json"
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert "qwen35-9b-q4km-vulkan" in d["profiles"]' "$here/config/registry/a770.display.json" \
  || { echo "FAIL registry: the shipped display file has no qwen35-9b-q4km-vulkan row"; fail=1; }
cat > "$meas/fake-local-build.sh" <<'FAKE'
#!/usr/bin/env bash
set -uo pipefail
case "${1:-}" in
  run)
    sleep 1
    shift; WT="$1"; BRIEF="$2"; shift 2
    label="fake-$(basename "$BRIEF" .md)"
    mkdir -p "$A770B_DATA/results"
    { echo "# fake capture"; echo "## server-side timings during the run"; echo "requests=2 prompt_tokens_total=100 gen_tokens_total=40"; } > "$A770B_DATA/results/$label.task.md"
    { echo "--- a/x.py"; echo "+++ b/x.py"; echo "+line"; } > "$A770B_DATA/results/$label.patch"
    echo "▶ capture: $A770B_DATA/results/$label.task.md — review it before merging; the worktree has been reset to clean."
    exit 0 ;;
  verify) exit 0 ;;
  *) exit 0 ;;
esac
FAKE
chmod +x "$meas/fake-local-build.sh"
meas_out=$(A770B_PROFILES_FILE="$meas/a770.display.json" A770B_LOCAL_BUILD="$meas/fake-local-build.sh" \
  bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$meas/seat" --suite "$ku3/suite.json" --stages ref-cpp-example 2>&1); meas_rc=$?
if [ "$meas_rc" = 0 ] && [ "$(registry_manifest)" = "$ship_registry_manifest" ] && python3 - "$meas/a770.display.json" "$here/harness/profiles.py" <<'PY'
import json, subprocess, sys
path, checker = sys.argv[1], sys.argv[2]
data = json.load(open(path))
row = data["profiles"]["qwen35-9b-q4km-vulkan"]
tasks = row.get("measured_tasks") or {}
assert set(tasks) == {"ref-cpp-example"}, sorted(tasks)
entry = tasks["ref-cpp-example"]
assert entry["quality"] == "pass", entry
assert isinstance(entry["wall_s"], int) and entry["wall_s"] >= 1, entry
assert entry["context_tokens"] == 100, entry
assert entry["thinking"] == "on", entry
for banned in ("s1-frontend", "s2-backend", "s3-optimise", "s0-design"):
    assert banned not in tasks
chk = subprocess.run([sys.executable, checker, "check", "--file", path], capture_output=True, text=True)
assert chk.returncode == 0, chk.stderr
PY
then echo "ok   registry: a one-second ref-cpp-example stage is written on the copy and the shipped files stay byte-identical"
else echo "FAIL registry: the forced measured_tasks write did not stay off the shipped files (rc=$meas_rc)"; printf '%s\n' "$meas_out" | tail -20; fail=1
fi
if grep -q 'ref-cpp-example' "$here"/config/registry/*.json; then echo "FAIL registry: ref-cpp-example was written onto a shipped row"; fail=1; fi
# sandbox_run.sh is its own entry point: it bind-mounts the worktree read-write. Direct invocation must
# apply the same path policy before that bind, and must refuse while A770B_REFUSE is empty. The command
# writes into the seat: a bind-then-refuse mutant runs it and mutates the witness; refuse-first leaves
# the file equal to "witness". The refusal text still names the rule, so a later exit 2 is not enough.
sb="$t/sandbox-policy"; mkdir -p "$sb/seat" "$sb/refused/live"
echo "witness" > "$sb/seat/witness.txt"
echo "witness" > "$sb/refused/live/witness.txt"
printf '{}\n' > "$sb/cfg.jsonc"
sba=$(A770B_REFUSE='' bash "$here/harness/sandbox_run.sh" "$sb/seat" "$sb/cfg.jsonc" -- bash -c 'echo mutated >> witness.txt' 2>&1); sba_rc=$?
if [ "$(cat "$sb/seat/witness.txt")" != "witness" ]; then echo "FAIL sandbox: an empty-refuse run mutated the seat"; fail=1
elif [ "$sba_rc" != 2 ]; then echo "FAIL sandbox: empty A770B_REFUSE was not refused (rc=$sba_rc)"; printf '%s\n' "$sba" | tail -5; fail=1
elif ! printf '%s\n' "$sba" | grep -q 'A770B_REFUSE is empty'; then echo "FAIL sandbox: empty refuse did not name the empty list (got a later failure instead)"; printf '%s\n' "$sba" | tail -5; fail=1
else echo "ok   sandbox: empty A770B_REFUSE is refused before the bind"; fi
sbb=$(A770B_REFUSE="$sb/refused" bash "$here/harness/sandbox_run.sh" "$sb/refused/live" "$sb/cfg.jsonc" -- bash -c 'echo mutated >> witness.txt' 2>&1); sbb_rc=$?
if [ "$(cat "$sb/refused/live/witness.txt")" != "witness" ]; then echo "FAIL sandbox: a refused-path run mutated the tree"; fail=1
elif [ "$sbb_rc" != 2 ]; then echo "FAIL sandbox: a worktree inside A770B_REFUSE was not refused (rc=$sbb_rc)"; printf '%s\n' "$sbb" | tail -5; fail=1
elif ! printf '%s\n' "$sbb" | grep -q 'protected live checkout'; then echo "FAIL sandbox: a refused path did not name the live-checkout rule (got a later failure instead)"; printf '%s\n' "$sbb" | tail -5; fail=1
else echo "ok   sandbox: a worktree inside A770B_REFUSE is refused before the bind"; fi
ln -s "$sb/refused/live" "$sb/link"
sbb2=$(A770B_REFUSE="$sb/refused" bash "$here/harness/sandbox_run.sh" "$sb/link" "$sb/cfg.jsonc" -- bash -c 'echo mutated >> witness.txt' 2>&1); sbb2_rc=$?
if [ "$(cat "$sb/refused/live/witness.txt")" != "witness" ]; then echo "FAIL sandbox: a symlink-to-refused run mutated the tree"; fail=1
elif [ "$sbb2_rc" != 2 ]; then echo "FAIL sandbox: a worktree that is a symlink into A770B_REFUSE was not refused (rc=$sbb2_rc)"; printf '%s\n' "$sbb2" | tail -5; fail=1
elif ! printf '%s\n' "$sbb2" | grep -q 'protected live checkout'; then echo "FAIL sandbox: a symlink into a refused path did not name the live-checkout rule (got a later failure instead)"; printf '%s\n' "$sbb2" | tail -5; fail=1
else echo "ok   sandbox: a worktree that is a symlink into A770B_REFUSE is refused before the bind"; fi
mkdir -p "$sb/home/.claude/skills"
echo "witness" > "$sb/home/.claude/skills/witness.txt"
sbc=$(HOME="$sb/home" A770B_REFUSE=/nonexistent bash "$here/harness/sandbox_run.sh" "$sb/home/.claude" "$sb/cfg.jsonc" -- bash -c 'echo mutated >> skills/witness.txt' 2>&1); sbc_rc=$?
if [ "$(cat "$sb/home/.claude/skills/witness.txt")" != "witness" ]; then echo "FAIL sandbox: an agent-home run mutated the tree"; fail=1
elif [ "$sbc_rc" != 2 ]; then echo "FAIL sandbox: an agent home was not refused (rc=$sbc_rc)"; printf '%s\n' "$sbc" | tail -5; fail=1
elif ! printf '%s\n' "$sbc" | grep -q 'agent home'; then echo "FAIL sandbox: an agent home did not name the agent-home rule (got a later failure instead)"; printf '%s\n' "$sbc" | tail -5; fail=1
else echo "ok   sandbox: an agent home is refused before the bind"; fi
sbd=$(A770B_REFUSE='' bash "$here/harness/sandbox_run.sh" "$sb/missing" "$sb/cfg.jsonc" -- bash -c 'echo mutated >> witness.txt' 2>&1); sbd_rc=$?
if [ "$sbd_rc" != 2 ]; then echo "FAIL sandbox: missing worktree with empty refuse was not refused (rc=$sbd_rc)"; printf '%s\n' "$sbd" | tail -5; fail=1
elif ! printf '%s\n' "$sbd" | grep -q 'A770B_REFUSE is empty'; then echo "FAIL sandbox: empty refuse on missing worktree did not name the empty list (got a later failure instead)"; printf '%s\n' "$sbd" | tail -5; fail=1
elif printf '%s\n' "$sbd" | grep -q 'worktree missing'; then echo "FAIL sandbox: empty refuse on missing worktree named worktree missing"; printf '%s\n' "$sbd" | tail -5; fail=1
else echo "ok   sandbox: empty A770B_REFUSE on missing worktree is refused before the worktree missing check"; fi
sbe=$(A770B_REFUSE=/nonexistent bash "$here/harness/sandbox_run.sh" "$sb/seat" "$sb/cfg.jsonc" -- bash -c 'echo mutated >> witness.txt' 2>&1)
if printf '%s\n' "$sbe" | grep -q 'A770B_REFUSE is empty'; then echo "FAIL sandbox: a legitimate seat was refused as an empty list"; printf '%s\n' "$sbe" | tail -5; fail=1
elif printf '%s\n' "$sbe" | grep -q 'protected live checkout'; then echo "FAIL sandbox: a legitimate seat was refused as a live checkout"; printf '%s\n' "$sbe" | tail -5; fail=1
elif printf '%s\n' "$sbe" | grep -q 'worktree missing'; then echo "FAIL sandbox: a legitimate seat was reported missing (path policy stdout likely corrupted WT)"; printf '%s\n' "$sbe" | tail -5; fail=1
else echo "ok   sandbox: a legitimate seat is not refused by the path policy"; fi
echo "witness" > "$sb/seat/witness.txt"
if grep -n 'guard_path_policy\|--bind "$WT"' "$here/harness/sandbox_run.sh" | head -1 | grep -q guard_path_policy
then echo "ok   sandbox: the path policy runs before the worktree is bind-mounted"
else echo "FAIL sandbox_run.sh bind-mounts the worktree before the path policy"; fail=1; fi
grep -q 'A770B_REFUSE=/nonexistent' "$here/tests/kit_selftest.sh" && echo "ok   sandbox: kit_selftest.sh sets A770B_REFUSE so the empty-list refusal cannot fire there" || { echo "FAIL kit_selftest.sh does not set A770B_REFUSE=/nonexistent"; fail=1; }
# KU10 — a capture that carries no server-side timings line at all is recorded with
# requests/prompt_tokens/gen_tokens = null, never 0. The stage outcome is the grader: verify exits 1,
# so the outcome is fail and the summary line says quality=fail. The wall is still recorded. It is not
# compared to timeout_s, so shrinking that window does not turn the stage into a timeout.
# This fixture's own fresh kit/seat/ export (export_kit_seat, one main stage, never touched by the fake run) also
# proves the other half of Defect 3: the .gitignore lands there too, not only from export_reference_seat above.
kut="$t/kutimeout"; mkdir -p "$kut/tasks" "$kut/seat"
echo "fixture" > "$kut/seat/README.md"
echo "brief" > "$kut/tasks/t0-slow.md"; printf '{}' > "$kut/tasks/t0-slow.spec.json"
cat > "$kut/suite.json" <<JSON
{"suite": "SUITE-TIMEOUT", "kit_version": "1", "stages": [
  {"id": "t0-slow", "language": "python", "brief": "$kut/tasks/t0-slow.md", "spec": "$kut/tasks/t0-slow.spec.json",
   "grader": {"working": null, "conformance": null, "budget_lines": 100, "rubric": null}}
]}
JSON
cat > "$kut/fake-local-build.sh" <<'FAKE'
#!/usr/bin/env bash
set -uo pipefail
case "${1:-}" in
  run)
    shift; WT="$1"; BRIEF="$2"; shift 2
    sleep 2   # wall_s is recorded; it must not turn the stage into a timeout
    label="fake-$(basename "$BRIEF" .md)"
    mkdir -p "$A770B_DATA/results"
    { echo "# fake capture"; echo "requests=9 prompt_tokens_total=9 gen_tokens_total=9"; echo "gen_tokens_total=999"; echo "the run never reached the timings section"; } > "$A770B_DATA/results/$label.task.md"
    { echo "--- a/x.py"; echo "+++ b/x.py"; echo "+line one"; } > "$A770B_DATA/results/$label.patch"
    echo "▶ capture: $A770B_DATA/results/$label.task.md — review it before merging; the worktree has been reset to clean."
    exit 0 ;;
  verify) exit 1 ;;   # the stage never finished — verify fails, same as any incomplete work
  stop|serve) exit 0 ;;
  *) exit 2 ;;
esac
FAKE
chmod +x "$kut/fake-local-build.sh"
rm -f "$A770B_DATA"/results/qwen35-9b-q4km-vulkan-suite-*.json
# Point the writer at a copy. record_measured must not publish into config/registry/.
ku_ship="$here/config/registry/a770.display.json"
ku_copy="$t/ku10-profiles.json"
cp -- "$ku_ship" "$ku_copy"
ku_sha=$(sha256sum "$ku_ship")
outT=$(A770B_LOCAL_BUILD="$kut/fake-local-build.sh" A770B_PROFILES_FILE="$ku_copy" A770B_QWEN35_9B_Q4KM_VULKAN_TIMEOUT=1 bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan "$t/kutimeout-seat" --suite "$kut/suite.json" 2>&1); rcT=$?
resT=$(ls -t "$A770B_DATA"/results/qwen35-9b-q4km-vulkan-suite-*.json 2>/dev/null | head -1)
if [ "$rcT" = 0 ] && [ -n "$resT" ] && python3 - "$resT" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
s = d["stages"][0]
assert s["id"] == "t0-slow", s
assert s["requests"] is None and s["prompt_tokens"] is None and s["gen_tokens"] is None, s
assert s["outcome"] == "fail", s
assert "quality" not in s, s
assert s["working"] is False, s
assert isinstance(s["wall_s"], (int, float)) and s["wall_s"] >= 2, s
sys.exit(0)
PY
then
  tbl=$(python3 "$here/harness/suite_report.py" "$resT" 2>&1)
  jsonT=$(python3 "$here/harness/suite_report.py" "$resT" --json 2>/dev/null)
  if printf '%s\n' "$outT" | grep -q 'quality=fail' \
    && printf '%s\n' "$tbl" | grep -qE '^t0-slow +FAIL ' \
    && ! printf '%s\n' "$tbl" | grep -qE '^t0-slow +TIMEOUT ' \
    && printf '%s' "$jsonT" | python3 -c '
import json, sys
d = json.loads(sys.stdin.read())
assert d["timeouts"] == 0, d
' 2>/dev/null \
    && python3 - "$ku_ship" "$ku_copy" <<'PY'
import json, sys
ship, copy = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
sp = ship["profiles"]["qwen35-9b-q4km-vulkan"]
cp = copy["profiles"]["qwen35-9b-q4km-vulkan"]
assert "t0-slow" not in (sp.get("measured_tasks") or {}), sp.get("measured_tasks")
mt = cp["measured_tasks"]["t0-slow"]
assert mt["quality"] == "fail" and mt["wall_s"] >= 2 and mt["context_tokens"] is None and mt["thinking"] == "on", mt
for key, value in sp.items():
    if key == "measured_tasks":
        continue
    assert cp[key] == value, key
PY
  then echo "ok   suite: a capture with no timings line records requests/tokens as null (never 0) and the stage outcome as fail; the summary says quality=fail; suite_report.py shows FAIL and timeouts 0"
  else echo "FAIL suite: null tokens / fail outcome / quality=fail did not hold — table: $tbl / json: $jsonT"; printf '%s\n' "$outT" | tail -20; fail=1
  fi
else
  echo "FAIL suite: run_suite.sh did not record null requests/tokens + a fail outcome for a capture with no timings (rc=$rcT res=$resT)"; printf '%s\n' "$outT" | tail -20; fail=1
fi
if [ "$(sha256sum "$ku_ship")" = "$ku_sha" ]; then
  echo "ok   suite: KU10 left the shipped registry unchanged"
else
  echo "FAIL suite: KU10 modified the shipped registry"; fail=1
fi
# Defect 3 (export_kit_seat half): the main-suite export above (kutimeout-seat) must carry the same .gitignore.
if [ -f "$t/kutimeout-seat/.gitignore" ] && grep -qx 'CMakeFiles/' "$t/kutimeout-seat/.gitignore" && grep -qx '__pycache__/' "$t/kutimeout-seat/.gitignore"; then
  echo "ok   suite: export_kit_seat's export also carries the build-artefact .gitignore"
else
  echo "FAIL suite: $t/kutimeout-seat has no .gitignore, or it is missing an expected pattern"; fail=1
fi
# Defect 3, the part that must NOT change: seat_dirty (guard.sh) never hides an ignored file on principle (a model
# could plant a disguised .venv or config file the same way) — planting build-artefact-shaped files that the new
# .gitignore matches must still show up there — while capture_task.sh's own "new files"/patch loop, respecting
# that same .gitignore, must not see them as the model's edits. Both checked on the real (unmodified)
# seat_dirty and capture_task.sh, over the real seat export_kit_seat just produced above — never a re-typed copy.
mkdir -p "$t/kutimeout-seat/build-bst/CMakeFiles" "$t/kutimeout-seat/python/logstats/__pycache__"
echo "generated" > "$t/kutimeout-seat/build-bst/CMakeFiles/foo.txt"
echo "generated" > "$t/kutimeout-seat/build-bst/CMakeCache.txt"
: > "$t/kutimeout-seat/python/logstats/__pycache__/stats.cpython-314.pyc"
echo ".o" > "$t/kutimeout-seat/thing.o"
dseat=$(seat_dirty "$t/kutimeout-seat")
if printf '%s\n' "$dseat" | grep -q 'CMakeFiles/foo.txt' && printf '%s\n' "$dseat" | grep -q 'thing.o'; then
  echo "ok   suite: seat_dirty still reports the planted build artefacts even though the seat's own .gitignore now covers them (it never hides ignored files — see its own header comment)"
else
  echo "FAIL suite: seat_dirty hid a planted build artefact it must still report:"; printf '%s\n' "$dseat"; fail=1
fi
A770B_REFUSE=/nonexistent bash "$here/harness/capture_task.sh" ku10-gitignore "$t/kutimeout-seat" "$t/build.log" >/dev/null 2>&1
cap="$A770B_DATA/results/ku10-gitignore.task.md"; patch="$A770B_DATA/results/ku10-gitignore.patch"
# capture_task.sh's "## new files" section (git ls-files --others --exclude-standard, per-file "### <path>" dumps)
# must come back empty — none of the planted artefacts are untracked-and-not-ignored any more — and neither must
# the patch (built from the same listing); the SEPARATE "## ignored files ... left behind" section is expected
# and correct to still name them (informational only, by capture_task.sh's own header comment: "removed by the
# reset, never applied by verify") — that section is not what this defect was ever about.
newfiles=$(sed -n '/^## new files$/,/^## ignored files/p' "$cap" 2>/dev/null | sed '1d;$d')
if [ -f "$cap" ] && [ -z "$(printf '%s' "$newfiles" | tr -d '[:space:]')" ] \
  && ! grep -qE '(CMakeFiles/foo\.txt|CMakeCache\.txt|\bthing\.o\b|stats\.cpython)' "$patch" 2>/dev/null \
  && grep -q 'build-bst/CMakeFiles/foo.txt' "$cap"
then echo "ok   suite: capture_task.sh, respecting the same .gitignore, never lists or diffs in the planted build artefacts as the model's own new files (they still show, informationally, under ignored files left behind)"
else echo "FAIL suite: capture_task.sh's new-files section or patch included a gitignored build artefact — new files section: [$newfiles]"; fail=1
fi
[ "$(seat_dirty "$t/kutimeout-seat" | wc -l)" = 0 ] && echo "ok   suite: capture_task.sh's reset leaves the seat clean again, build artefacts included" || { echo "FAIL suite: seat left dirty after capture's reset"; fail=1; }
# KU9 — suite_report.py's delivered speed: a fake capture file (the shape harness/capture_task.sh's server-side
# timings section actually writes) beside a results JSON whose only per-stage capture record is its label, proving
# the fallback path (<A770B_DATA>/results/<label>.task.md) and the two lines' parse.
ku9="$t/ku9"; mkdir -p "$ku9" "$A770B_DATA/results"
cat > "$A770B_DATA/results/ku9-stage.task.md" <<'CAP'
requests=3 prompt_tokens_total=9000 gen_tokens_total=300
TTFT ms (prompt eval): median=210 p90=260 max=300   largest prompt=3200 tokens
TPOT ms: median=22.0 p90=26.0   decode tok/s median=45.5
prefill tok/s over all prompts=612
CAP
cat > "$ku9/results.json" <<'JSON'
{"instrument": "SUITE-TEST", "stages": [{"id": "ku9-stage", "label": "ku9-stage", "working": true, "wall_s": 9.0}]}
JSON
sout=$(python3 "$here/harness/suite_report.py" "$ku9/results.json" 2>&1)
jout9=$(python3 "$here/harness/suite_report.py" "$ku9/results.json" --json 2>/dev/null)
if printf '%s\n' "$sout" | grep -q 'delivered (ku9-stage): prefill 612.0 tok/s · decode 45.5 tok/s' \
  && printf '%s\n' "$sout" | grep -q 'delivered: prefill 612.0 tok/s · decode 45.5 tok/s' \
  && printf '%s' "$jout9" | python3 -c '
import json, sys
d = json.loads(sys.stdin.read())
assert d["delivered"] == {"prefill_tps": 612.0, "decode_tps": 45.5, "source": "results.json"}, d
' 2>/dev/null
then echo "ok   selftest: suite_report.py reads a capture (fallen back to <label>.task.md) and reports delivered speed, in the table and --json alike"
else echo "FAIL selftest: suite_report.py delivered speed did not parse — stdout: $sout"; fail=1
fi
# the profiles registry: config/registry/<card>.<mode>.json is the single source now that env.sh evals `harness/profiles.py env`
python3 "$here/harness/profiles.py" check >/dev/null 2>&1 && echo "ok   profiles: the registry checks" || { echo "FAIL profiles: profiles.py check failed"; fail=1; }
[ "$A770B_PROFILES" = "qwen35-9b-q4km-vulkan gemma4-8b-e4b-q4km-vulkan qwen38-27b-iq3xxs-vulkan" ] && [ -z "${A770B_DEFAULT_PROFILE:-}" ] && echo "ok   profiles: the names come from the registry and there is no default" || { echo "FAIL profiles: A770B_PROFILES='$A770B_PROFILES' A770B_DEFAULT_PROFILE='${A770B_DEFAULT_PROFILE:-}'"; fail=1; }
# the helper reads a numeric field (long's CTX), a string field that can only come from `extra` (--top-k has no
# A770B_<P>_* variable of its own, unlike --temp and --top-p), and a field of the row's own `thinking` object
# (serious's effort, served through --reasoning-effort; it used to sit inside `extra` as reasoning_effort, which
# is why this line greps for a sampling knob now and not for that string).
pv_ctx=$(a770b_profile_var qwen35-9b-q4km-vulkan CTX); pv_extra=$(a770b_profile_var qwen38-27b-iq3xxs-vulkan EXTRA); pv_effort=$(a770b_profile_var qwen38-27b-iq3xxs-vulkan THINKING_EFFORT)
{ [ "$pv_ctx" = "262144" ] && printf '%s' "$pv_extra" | grep -q -- '--top-k' && [ "$pv_effort" = "low" ]; } \
  && echo "ok   profiles: the helper reads the registry's variables" \
  || { echo "FAIL profiles: a770b_profile_var read qwen35-9b-q4km-vulkan CTX='$pv_ctx' (want 262144), qwen38-27b-iq3xxs-vulkan EXTRA='$pv_extra' (want a --top-k in it), qwen38-27b-iq3xxs-vulkan THINKING_EFFORT='$pv_effort' (want low)"; fail=1; }
[ "$( (export A770B_QWEN35_9B_Q4KM_VULKAN_CTX=4096; . "$here/harness/env.sh" >/dev/null 2>&1; a770b_profile_var qwen35-9b-q4km-vulkan CTX) )" = "4096" ] && echo "ok   profiles: the environment wins over the registry" || { echo "FAIL profiles: A770B_QWEN35_9B_Q4KM_VULKAN_CTX=4096 did not win over the registry default"; fail=1; }
# ── the card mode (I1-I4, I5a, I7b, I8-I10): a temporary registry/override tree under $t so nothing here reads the
#    machine's own ~/.config/a770-builder/builder(.<mode>).env; every check that switches the mode, the registry file
#    or the PATH runs in its own subshell (see _iso above), so nothing — PATH included — leaks into this shell.
( _iso; export XDG_CONFIG_HOME="$t/xdg"; . "$here/harness/env.sh" >/dev/null 2>&1 && [ "$A770B_CARD_MODE" = display ] ) \
  && echo "ok   mode: I1 unset defaults to display" || { echo "FAIL mode: I1 unset did not default to display"; fail=1; }
( _iso; export A770B_CARD_MODE=inference XDG_CONFIG_HOME="$t/xdg"; . "$here/harness/env.sh" >/dev/null 2>&1 && [ "$A770B_CARD_MODE" = inference ] ) \
  && echo "ok   mode: I1 inference is accepted" || { echo "FAIL mode: I1 inference was not accepted"; fail=1; }
out=$( ( _iso; export A770B_CARD_MODE=x XDG_CONFIG_HOME="$t/xdg"; . "$here/harness/env.sh" ) 2>&1 ); rc=$?
{ [ "$rc" = 2 ] && printf '%s' "$out" | grep -q "must be display or inference (it is 'x')"; } \
  && echo "ok   mode: I1 an invalid mode refuses (exit 2) and names it" || { echo "FAIL mode: I1 x -> rc=$rc: $out"; fail=1; }
( _iso; export XDG_CONFIG_HOME="$t/xdg"; . "$here/harness/env.sh" >/dev/null 2>&1
  case "$A770B_PROFILES_FILE" in *config/registry/a770.display.json) : ;; *) exit 1;; esac
  [ -z "$A770B_VRAM_CAP_GIB" ] && [ "$A770B_PROFILES" = "qwen35-9b-q4km-vulkan gemma4-8b-e4b-q4km-vulkan qwen38-27b-iq3xxs-vulkan" ] && [ -z "${A770B_DEFAULT_PROFILE:-}" ]
) && echo "ok   mode: I2 the display registry holds and the cap has no default with the mode unset" || { echo "FAIL mode: I2 the display defaults did not all hold"; fail=1; }
( _iso; export A770B_CARD_MODE=inference XDG_CONFIG_HOME="$t/xdg"; . "$here/harness/env.sh" >/dev/null 2>&1
  case "$A770B_PROFILES_FILE" in *config/registry/a770.inference.json) : ;; *) exit 1;; esac
  [ -z "$A770B_VRAM_CAP_GIB" ]
) && echo "ok   mode: I3 inference defaults to its own registry and no cap" || { echo "FAIL mode: I3 inference defaults did not hold"; fail=1; }
( _iso; export A770B_CARD_MODE=inference A770B_VRAM_CAP_GIB=14.9 XDG_CONFIG_HOME="$t/xdg"; . "$here/harness/env.sh" >/dev/null 2>&1; [ "$A770B_VRAM_CAP_GIB" = 14.9 ] ) \
  && echo "ok   mode: I3 the environment's cap wins over the inference default" || { echo "FAIL mode: I3 A770B_VRAM_CAP_GIB=14.9 did not win"; fail=1; }
( _iso; export A770B_CARD_MODE=inference A770B_PROFILES_FILE="$here/config/registry/a770.display.json" XDG_CONFIG_HOME="$t/xdg"; . "$here/harness/env.sh" >/dev/null 2>&1; [ "$A770B_PROFILES_FILE" = "$here/config/registry/a770.display.json" ] ) \
  && echo "ok   mode: I3 the environment's registry file wins over the inference default" || { echo "FAIL mode: I3 A770B_PROFILES_FILE override did not win"; fail=1; }
# A770B_PROFILES_FILE and A770B_VRAM_CAP_GIB must not be exported: a process that sources env.sh once in display mode,
# then a CHILD process that switches to inference mode and sources env.sh again, must resolve that child's own
# registry and cap fresh, not inherit the parent's already-computed display values across the process boundary
( _iso; export XDG_CONFIG_HOME="$t/xdg"; . "$here/harness/env.sh" >/dev/null 2>&1
  bash -c 'export A770B_CARD_MODE=inference; . "$A770B_PROJECT/harness/env.sh" >/dev/null 2>&1
    case "$A770B_PROFILES_FILE" in *config/registry/a770.inference.json) : ;; *) exit 1;; esac
    [ -z "$A770B_VRAM_CAP_GIB" ]'
) && echo "ok   mode: a second source in another mode takes that mode's registry and cap" \
  || { echo "FAIL mode: a second source in another mode did not take that mode's registry/cap"; fail=1; }
i4a="$t/i4a/xdg"; mkdir -p "$i4a/a770-builder"
printf 'A770B_CARD_MODE=inference\nA770B_VRAM_CAP_GIB=15.0\n' > "$i4a/a770-builder/builder.env"
printf 'A770B_VRAM_CAP_GIB=14.9\n' > "$i4a/a770-builder/builder.inference.env"
( _iso; export XDG_CONFIG_HOME="$i4a"; . "$here/harness/env.sh" >/dev/null 2>&1; [ "$A770B_VRAM_CAP_GIB" = 14.9 ] ) \
  && echo "ok   mode: I4 the per-mode override file wins over builder.env" || { echo "FAIL mode: I4 the per-mode file did not win over builder.env"; fail=1; }
( _iso; export A770B_VRAM_CAP_GIB=14.8 XDG_CONFIG_HOME="$i4a"; . "$here/harness/env.sh" >/dev/null 2>&1; [ "$A770B_VRAM_CAP_GIB" = 14.8 ] ) \
  && echo "ok   mode: I4 the calling environment wins over the per-mode file" || { echo "FAIL mode: I4 A770B_VRAM_CAP_GIB=14.8 did not win"; fail=1; }
i4c="$t/i4c/xdg"; mkdir -p "$i4c/a770-builder"
printf 'A770B_CARD_MODE=inference\n' > "$i4c/a770-builder/builder.env"
printf 'A770B_VRAM_CAP_GIB=14.7\n' > "$i4c/a770-builder/builder.display.env"
( _iso; export A770B_CARD_MODE=display XDG_CONFIG_HOME="$i4c"; . "$here/harness/env.sh" >/dev/null 2>&1; [ "$A770B_CARD_MODE" = display ] && [ "$A770B_VRAM_CAP_GIB" = 14.7 ] ) \
  && echo "ok   mode: I4 the environment's mode names the per-mode file that lands" || { echo "FAIL mode: I4 builder.display.env did not land"; fail=1; }
i4d="$t/i4d/xdg"; mkdir -p "$i4d/a770-builder"
printf 'A770B_CARD_MODE=display\n' > "$i4d/a770-builder/builder.inference.env"
out=$( ( _iso; export A770B_CARD_MODE=inference XDG_CONFIG_HOME="$i4d"; . "$here/harness/env.sh" ) 2>&1 ); rc=$?
{ [ "$rc" = 2 ] && printf '%s' "$out" | grep -q "cannot switch the mode"; } \
  && echo "ok   mode: I4 a per-mode file naming the other mode is refused" || { echo "FAIL mode: I4 rc=$rc: $out"; fail=1; }
[ "$(a770b_profile_var qwen35-9b-q4km-vulkan KV_V)" = q8_0 ] \
  && echo "ok   mode: I5a a770b_profile_var qwen35-9b-q4km-vulkan KV_V defaults to kv under the display baseline" \
  || { echo "FAIL mode: I5a a770b_profile_var qwen35-9b-q4km-vulkan KV_V='$(a770b_profile_var qwen35-9b-q4km-vulkan KV_V)'"; fail=1; }
out=$(bash "$here/skills/local-build/scripts/local-build.sh" status 2>&1)
printf '%s' "$out" | grep -q '· mode display · registry ' \
  && echo "ok   mode: I8 status prints the mode and registry in display" || { echo "FAIL mode: I8 status (display): $out"; fail=1; }
out=$( ( _iso; export A770B_CARD_MODE=inference; bash "$here/skills/local-build/scripts/local-build.sh" status ) 2>&1 )
printf '%s' "$out" | grep -q '· mode inference · registry ' \
  && echo "ok   mode: I8 status prints the mode and registry in inference" || { echo "FAIL mode: I8 status (inference): $out"; fail=1; }
# A missing brief is reported before the seat lock and the worktree guard, so a check
# that must reach that guard (or any later refusal) passes a brief that exists.
printf 'brief\n' > "$t/i7b-brief.md"
out=$( ( bash "$here/skills/local-build/scripts/local-build.sh" run /nonexistent-seat "$t/i7b-brief.md" --profile gemma4-8b-e4b-q4km-vulkan ) 2>&1 ); rc=$?
{ [ "$rc" = 2 ] && printf '%s' "$out" | grep -q "worktree does not exist: /nonexistent-seat"; } \
  && echo "ok   mode: I7b --profile gemma4-8b-e4b-q4km-vulkan is accepted, the run fails at the guard, naming the seat" || { echo "FAIL mode: I7b fast rc=$rc: $out"; fail=1; }
out=$( ( bash "$here/skills/local-build/scripts/local-build.sh" run /nonexistent-seat /nonexistent-brief.md --profile nosuch ) 2>&1 )
printf '%s' "$out" | grep -q "profile nosuch is not measured on card a770 in display mode" \
  && echo "ok   mode: I7b --profile nosuch is refused before the guard" || { echo "FAIL mode: I7b nosuch: $out"; fail=1; }
out=$( ( _iso; export A770B_CARD_MODE=inference; bash "$here/skills/local-build/scripts/local-build.sh" run /nonexistent-seat /nonexistent-brief.md --profile moe ) 2>&1 )
printf '%s' "$out" | grep -q "profile moe is not measured on card a770 in inference mode — this card's profiles: qwen35-9b-q4km-vulkan qwen38-27b-iq3s-vulkan qwen38-27b-iq3s-sycl" \
  && echo "ok   mode: I7b --profile moe is refused and the refusal names the profiles the inference registry serves" || { echo "FAIL mode: I7b moe: $out"; fail=1; }
out=$( ( bash "$here/skills/local-build/scripts/local-build.sh" run /nonexistent-seat /nonexistent-brief.md --fast ) 2>&1 )
printf '%s' "$out" | grep -q "unknown arg --fast" \
  && echo "ok   mode: I7b the removed --fast arm is an unknown argument" || { echo "FAIL mode: I7b --fast: $out"; fail=1; }
# I2 — a profile that exists for another card is refused naming THIS card (b70 has no registry yet), for run and
# serve alike, quoting the one line rather than the other card's rows. No server starts.
out=$( ( _iso; export A770B_CARD=b70 A770B_CARD_MODE=display; bash "$here/skills/local-build/scripts/local-build.sh" run /nonexistent-seat /nonexistent-brief.md --profile qwen35-9b-q4km-vulkan ) 2>&1 )
printf '%s' "$out" | grep -q "no measured models for card b70 in display mode" \
  && echo "ok   I2: --profile of another card is refused, naming this card" || { echo "FAIL I2: run refusal did not name the card"; printf '%s\n' "$out" | tail -3; fail=1; }
out=$( ( _iso; export A770B_CARD=b70 A770B_CARD_MODE=display; bash "$here/skills/local-build/scripts/local-build.sh" serve qwen35-9b-q4km-vulkan ) 2>&1 )
printf '%s' "$out" | grep -q "no measured models for card b70 in display mode" \
  && echo "ok   I2: serve of another card's profile is refused, naming this card" || { echo "FAIL I2: serve refusal did not name the card"; printf '%s\n' "$out" | tail -3; fail=1; }
# I2 with rows — the installed card HAS a registry (a temp b70 file with one row of its own): another card's profile
# is still refused, naming this card, its mode and its own profiles, never listing the a770 rows. No server starts.
python3 - "$here/config/registry/a770.display.json" "$t/b70.display.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
name, row = next(iter(d["profiles"].items()))
row = dict(row, card="b70")
d = dict(d, card="b70", profiles={"beta-9b-q4km-vulkan": row})
if d.get("default") is not None:
    d["default"] = "beta-9b-q4km-vulkan"
json.dump(d, open(sys.argv[2], "w"))
PY
for verb in run serve; do
  if [ "$verb" = run ]; then args=(run /nonexistent-seat /nonexistent-brief.md --profile qwen35-9b-q4km-vulkan); else args=(serve qwen35-9b-q4km-vulkan); fi
  out=$( ( _iso; export A770B_CARD=b70 A770B_CARD_MODE=display A770B_PROFILES_FILE="$t/b70.display.json"; bash "$here/skills/local-build/scripts/local-build.sh" "${args[@]}" ) 2>&1 )
  if printf '%s' "$out" | grep -q "profile qwen35-9b-q4km-vulkan is not measured on card b70 in display mode — this card's profiles: beta-9b-q4km-vulkan" \
     && ! printf '%s' "$out" | grep -q "gemma4-8b-e4b-q4km-vulkan"; then
    echo "ok   I2: $verb of another card's profile is refused naming this card, when this card has rows"
  else echo "FAIL I2: $verb refusal with rows did not name the card"; printf '%s\n' "$out" | tail -3; fail=1; fi
done
# A candidate on a card with no registry is not refused: run_suite.sh --model exports A770B_PROFILES with `candidate`
# and local-build.sh must accept it (the run then stops at the guard on the missing seat, not at the profile refusal).
out=$( ( _iso; export A770B_CARD=b70 A770B_CARD_MODE=inference A770B_PROFILES=" candidate" A770B_CANDIDATE_MODEL="$t/cand.gguf" A770B_CANDIDATE_CTX=4096; bash "$here/skills/local-build/scripts/local-build.sh" run /nonexistent-seat "$t/i7b-brief.md" --profile candidate ) 2>&1 )
if printf '%s' "$out" | grep -q "no measured models for card b70"; then echo "FAIL candidate: refused on a card with no registry"; printf '%s\n' "$out" | tail -3; fail=1
else echo "ok   candidate: a --model candidate runs on a card with no registry"; fi
# I5 — a card with no registry: status/menu print the one line, and doctor reports it as MISSING, all quoting the
# same `profiles.py empty-line` words.
out=$( ( _iso; export A770B_CARD=b70 A770B_CARD_MODE=display; bash "$here/skills/local-build/scripts/local-build.sh" status ) 2>&1 )
printf '%s' "$out" | grep -q "no measured models for card b70 in display mode" \
  && echo "ok   I5: status prints the one line for a card with no registry" || { echo "FAIL I5: status did not print the one line"; printf '%s\n' "$out" | tail -3; fail=1; }
out=$( ( _iso; export A770B_CARD=b70 A770B_CARD_MODE=display; bash "$here/skills/local-build/scripts/local-build.sh" menu ) 2>&1 )
printf '%s' "$out" | grep -q "no measured models for card b70 in display mode" \
  && echo "ok   I5: menu prints the one line for a card with no registry" || { echo "FAIL I5: menu did not print the one line"; printf '%s\n' "$out" | tail -3; fail=1; }
out=$( ( _iso; export A770B_CARD=b70 A770B_CARD_MODE=display PATH="$t/bin:$PATH" NVTOP_FAKE="$t/nvtop-1g.json" A770B_ALLOW_NO_NVTOP=1; bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 )
printf '%s' "$out" | grep -q "MISSING registry: no measured models for card b70 in display mode" \
  && echo "ok   I5: doctor reports the missing registry as MISSING, quoting the one line" || { echo "FAIL I5: doctor did not report the missing registry as MISSING"; printf '%s\n' "$out" | tail -6; fail=1; }
grep -q 'mode \$A770B_CARD_MODE · cap \$A770B_VRAM_CAP_GIB GiB' "$here/harness/serve_compose.sh" \
  && grep -q 'A770B_CARD_MODE=inference' "$here/harness/serve_compose.sh" \
  && echo "ok   mode: I10 the container's start and refusal lines name the mode and cap" \
  || { echo "FAIL mode: I10 serve_compose.sh does not name the mode/cap as expected"; fail=1; }
grep -q 'the container did not answer /health' "$here/harness/serve_compose.sh" \
  && echo "ok   harness: the container serve fails when the server does not answer /health" \
  || { echo "FAIL harness: serve_compose.sh does not name the health-failure message"; fail=1; }
grep -q 'bench_build_id\.py" "\$RAW_FILE" "\$BUILD_ID"' "$here/harness/bench_speed.sh" \
  && echo "ok   harness: bench_speed.sh takes the build id it records from bench_build_id.py, its own reading the fallback" \
  || { echo "FAIL harness: bench_speed.sh does not read its build id from bench_build_id.py"; fail=1; }
grep -q '4096' "$here/harness/bench_model.sh" && grep -q 'REASONING' "$here/harness/bench_model.sh" \
  && echo "ok   harness: bench_model's probe gate reads REASONING for its 4096 budget" \
  || { echo "FAIL harness: bench_model.sh does not read REASONING for a 4096 gate"; fail=1; }
grep -q 'reasoning_truncated' "$here/harness/bench_model.sh" && grep -q 'A770B_BUDGET_MESSAGE' "$here/harness/bench_model.sh" \
  && echo "ok   harness: bench_model's probes record reasoning_truncated from A770B_BUDGET_MESSAGE" \
  || { echo "FAIL harness: bench_model.sh does not record reasoning_truncated"; fail=1; }
grep -q 'A770B_BUDGET_MESSAGE' "$here/harness/env.sh" && grep -q 'A770B_BUDGET_MESSAGE' "$here/harness/serve_compose.sh" \
  && echo "ok   harness: the budget message is one string, defaulted in env.sh and passed by serve_compose.sh" \
  || { echo "FAIL harness: A770B_BUDGET_MESSAGE is not defaulted in env.sh and passed by serve_compose.sh"; fail=1; }
( _iso; export A770B_QWEN35_9B_Q4KM_VULKAN_OUTPUT_TOKENS=4242 XDG_CONFIG_HOME="$t/xdg"; . "$here/harness/env.sh" >/dev/null 2>&1
  a770b_render_profile qwen35-9b-q4km-vulkan 4096 "$t/harness-output.jsonc" nokey >/dev/null 2>&1
  grep -q '"output": 4242' "$t/harness-output.jsonc"
) && echo "ok   harness: a770b_render_profile carries the profile's own output_tokens" \
  || { echo "FAIL harness: a770b_render_profile did not carry A770B_QWEN35_9B_Q4KM_VULKAN_OUTPUT_TOKENS=4242"; fail=1; }
# I9 — doctor's card: and mode: lines; a fake nvtop prints the JSON file $NVTOP_FAKE names, in 'nvtop -s' shape.
# A770B_GPU_MATCH has no default now, so name it here: mkfake builds the fake device from it, and the card: line
# must see a non-empty match to exercise the one/ambiguous/none cases (I9h proves the unset refusal separately).
export A770B_GPU_MATCH=DG2
mkdir -p "$t/bin"
cat > "$t/bin/nvtop" <<'NVEOF'
#!/bin/sh
cat "$NVTOP_FAKE"
NVEOF
chmod +x "$t/bin/nvtop"
mkfake(){ # mkfake <path> <mem_used_bytes...> — one nvtop device per argument, its name containing A770B_GPU_MATCH
  python3 - "$1" "$A770B_GPU_MATCH" "${@:2}" <<'PYEOF'
import json, sys
path, match, *used = sys.argv[1:]
total = 17179869184
devs = [{"device_name": f"Intel {match} Graphics {i}", "mem_total": str(total), "mem_used": u,
         "mem_free": str(total - int(u)), "processes": []} for i, u in enumerate(used)]
json.dump(devs, open(path, "w"))
PYEOF
}
mkfake "$t/nvtop-1g.json" 1073741824
mkfake "$t/nvtop-005g.json" 52428800
mkfake "$t/nvtop-015g.json" 161061273
mkfake "$t/nvtop-2dev.json" 1073741824 1073741824
# case f needs every tool the doctor path uses (python3 above all — env.sh dies without it) but no nvtop; nvtop can
# share a directory with those tools (it does on this host), so a symlink farm of everything but nvtop is the only
# PATH that is both nvtop-free and still lets env.sh, guard.sh and doctor itself run
mkdir -p "$t/bin-no-nvtop"
IFS=':' read -ra _path_dirs <<< "$PATH"
for _d in "${_path_dirs[@]}"; do
  [ -d "$_d" ] || continue
  for _f in "$_d"/*; do
    [ -x "$_f" ] && [ ! -d "$_f" ] || continue
    _b=$(basename "$_f")
    [ "$_b" = nvtop ] && continue
    [ -e "$t/bin-no-nvtop/$_b" ] || ln -s "$_f" "$t/bin-no-nvtop/$_b" 2>/dev/null
  done
done
path_no_nvtop="$t/bin-no-nvtop"
out=$( ( _iso; export A770B_CARD_MODE=inference PATH="$t/bin:$PATH" NVTOP_FAKE="$t/nvtop-1g.json" A770B_ALLOW_NO_NVTOP=0
  bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 ); rc=$?
{ [ "$rc" = 1 ] && printf '%s' "$out" | grep -q "MISSING mode: inference, but the builder card holds"; } \
  && echo "ok   mode: I9a inference over 0.5 GiB with the server down is MISSING (doctor exits 1)" \
  || { echo "FAIL mode: I9a rc=$rc"; printf '%s\n' "$out" | tail -20; fail=1; }
out=$( ( _iso; export A770B_CARD_MODE=inference PATH="$t/bin:$PATH" NVTOP_FAKE="$t/nvtop-005g.json" A770B_ALLOW_NO_NVTOP=0
  bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 )
printf '%s' "$out" | grep -q "ok   mode: inference; the builder card holds" \
  && echo "ok   mode: I9b inference under 0.5 GiB with the server down is ok" \
  || { echo "FAIL mode: I9b"; printf '%s\n' "$out" | tail -20; fail=1; }
out=$( ( _iso; export A770B_CARD_MODE=display PATH="$t/bin:$PATH" NVTOP_FAKE="$t/nvtop-005g.json" A770B_ALLOW_NO_NVTOP=0
  bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 )
printf '%s' "$out" | grep -q "no desktop measured on it" \
  && echo "ok   mode: I9c display at 0.05 GiB hints that inference mode would give more room" \
  || { echo "FAIL mode: I9c"; printf '%s\n' "$out" | tail -20; fail=1; }
out=$( ( _iso; export A770B_CARD_MODE=display PATH="$t/bin:$PATH" NVTOP_FAKE="$t/nvtop-015g.json" A770B_ALLOW_NO_NVTOP=0
  bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 )
{ printf '%s' "$out" | grep -q "ok   mode: display" && ! printf '%s' "$out" | grep -q "no desktop measured"; } \
  && echo "ok   mode: I9d display at 0.15 GiB gives no hint" \
  || { echo "FAIL mode: I9d"; printf '%s\n' "$out" | tail -20; fail=1; }
out=$( ( _iso; export A770B_CARD_MODE=display PATH="$t/bin:$PATH" NVTOP_FAKE="$t/nvtop-2dev.json" A770B_ALLOW_NO_NVTOP=0
  bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 )
{ printf '%s' "$out" | grep -q "MISSING card: 2 nvtop devices match" \
  && printf '%s' "$out" | grep -q "not measured (no VRAM readings or more than one matching card)" \
  && ! printf '%s' "$out" | grep -q "no desktop measured"; } \
  && echo "ok   mode: I9e two matching devices are MISSING card, and mode reads not measured" \
  || { echo "FAIL mode: I9e"; printf '%s\n' "$out" | tail -20; fail=1; }
out=$( ( _iso; export A770B_CARD_MODE=display PATH="$path_no_nvtop" A770B_ALLOW_NO_NVTOP=1
  bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 )
{ printf '%s' "$out" | grep -q "ok   card: not measured" && printf '%s' "$out" | grep -q "ok   mode: display, not measured" \
  && ! printf '%s' "$out" | grep -q "MISSING card:" && ! printf '%s' "$out" | grep -q "MISSING mode:"; } \
  && echo "ok   mode: I9f no nvtop with A770B_ALLOW_NO_NVTOP=1 is not measured, never MISSING" \
  || { echo "FAIL mode: I9f"; printf '%s\n' "$out" | tail -20; fail=1; }
out=$( ( _iso; export A770B_CARD_MODE=display PATH="$path_no_nvtop" A770B_ALLOW_NO_NVTOP=0
  bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 )
printf '%s' "$out" | grep -q "MISSING card: no VRAM readings (nvtop absent or its output unreadable); install nvtop, or set A770B_ALLOW_NO_NVTOP=1" \
  && echo "ok   mode: I9g no nvtop without A770B_ALLOW_NO_NVTOP is MISSING card" \
  || { echo "FAIL mode: I9g"; printf '%s\n' "$out" | tail -20; fail=1; }
# I9h — the no-default card knobs: an unset selector, match or cap is a MISSING input, never a fallback to a card
# this project once shipped, and never matched against '' (which is a substring of every device name).
out=$( ( _iso; unset A770B_GPU_MATCH A770B_CARD; export A770B_CARD_MODE=display PATH="$t/bin:$PATH" NVTOP_FAKE="$t/nvtop-1g.json" A770B_ALLOW_NO_NVTOP=0
  bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 )
{ printf '%s' "$out" | grep -q "MISSING input A770B_GPU_MATCH is unset" \
  && printf '%s' "$out" | grep -q "MISSING input A770B_VK_DEVICE_SELECT is unset" \
  && printf '%s' "$out" | grep -q "MISSING input A770B_VRAM_CAP_GIB is unset" \
  && ! printf '%s' "$out" | grep -q "ok   card: exactly one"; } \
  && echo "ok   mode: I9h an unset card knob is MISSING, never matched against ''" \
  || { echo "FAIL mode: I9h"; printf '%s\n' "$out" | tail -20; fail=1; }
# A770B_CARD + config/cards.json wiring: card inputs come from the row, doctor reports no MISSING for them
out=$( ( _iso; unset A770B_GPU_MATCH; export A770B_CARD=b70 A770B_VRAM_CAP_GIB=28.0 A770B_CARD_MODE=display PATH="$t/bin:$PATH" NVTOP_FAKE="$t/nvtop-1g.json" A770B_ALLOW_NO_NVTOP=1
  bash "$here/skills/local-build/scripts/local-build.sh" doctor ) 2>&1 )
{ printf '%s' "$out" | grep -q "ok   input A770B_CARD=b70" \
  && printf '%s' "$out" | grep -q "ok   input A770B_VK_DEVICE_SELECT=8086:e223!" \
  && printf '%s' "$out" | grep -q "ok   input A770B_GPU_MATCH=G31" \
  && ! printf '%s' "$out" | grep -q "MISSING input A770B_CARD" \
  && ! printf '%s' "$out" | grep -q "MISSING input A770B_VK_DEVICE_SELECT" \
  && ! printf '%s' "$out" | grep -q "MISSING input A770B_GPU_MATCH"; } \
  && echo "ok   cards: A770B_CARD + config/cards.json injects inputs, doctor reports no MISSING for them" \
  || { echo "FAIL cards: doctor reported MISSING for card inputs with A770B_CARD=b70"; printf '%s\n' "$out" | tail -20; fail=1; }
# the stop-run gate: run_pid_alive is the proof a pid is ours before any signal is sent, proved here without the card
# $! is the forked shell until exec. Wait until its command line shows the program the gate has to see.
wait_for_cmdline() {
  local pid=$1 need=$2 n=0 line
  while [ "$n" -lt 100 ]; do
    [ -r "/proc/$pid/cmdline" ] || return 0
    line=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
    case "$line" in
      *"$need"*) return 0 ;;
    esac
    n=$((n + 1))
    sleep 0.1
  done
}
RUNPID="$A770B_DATA/logs/run.pid"
rm -f "$RUNPID"
pid=$(run_pid_alive "$RUNPID" 2>/dev/null); rc=$?
if [ "$rc" != 0 ] && [ -z "$pid" ]; then echo "ok   gate: no pidfile, no pid"; else echo "FAIL gate: a missing pidfile did not refuse cleanly (rc=$rc pid='$pid')"; fail=1; fi
sleep 30 & sp=$!
printf '%s\n' "$sp" > "$RUNPID"
wait_for_cmdline "$sp" "sleep"
pid=$(run_pid_alive "$RUNPID" 2>/dev/null)
if [ -z "$pid" ]; then echo "ok   gate: a foreign pid is refused"; else echo "FAIL gate: a foreign (sleep) pid was accepted"; fail=1; fi
kill "$sp" 2>/dev/null
timeout 30 bash -c 'sleep 30' & tp=$!
printf '%s\n' "$tp" > "$RUNPID"
wait_for_cmdline "$tp" "timeout"
pid=$(run_pid_alive "$RUNPID" 2>/dev/null)
if [ -z "$pid" ]; then echo "ok   gate: a timeout that is not a run is refused"; else echo "FAIL gate: a timeout not naming sandbox_run.sh or opencode run was accepted"; fail=1; fi
kill "$tp" 2>/dev/null
timeout 30 bash -c 'true sandbox_run.sh; sleep 30' & rp=$!
printf '%s\n' "$rp" > "$RUNPID"
wait_for_cmdline "$rp" "sandbox_run.sh"
pid=$(run_pid_alive "$RUNPID" 2>/dev/null)
if [ "$pid" = "$rp" ] && bash "$here/skills/local-build/scripts/local-build.sh" stop-run >/dev/null 2>&1; then
  for _ in $(seq 1 5); do kill -0 "$rp" 2>/dev/null || break; sleep 1; done
  if kill -0 "$rp" 2>/dev/null; then echo "FAIL gate: stop-run exited 0 but the run pid is still alive"; fail=1; kill "$rp" 2>/dev/null
  else echo "ok   gate: stop-run ends exactly the recorded run"; fi
else echo "FAIL gate: run_pid_alive refused the recorded run, or stop-run did not exit 0"; fail=1; kill "$rp" 2>/dev/null
fi
rm -f "$RUNPID"
( _iso; unset A770B_CARD; . "$here/harness/env.sh" >/dev/null 2>&1; [ -z "$A770B_VK_DEVICE_SELECT" ] ) && echo "ok   device: A770B_VK_DEVICE_SELECT has no default (doctor refuses while unset)" || { echo "FAIL device: A770B_VK_DEVICE_SELECT default is '$A770B_VK_DEVICE_SELECT'"; fail=1; }
grep -q 'MESA_VK_DEVICE_SELECT: "${A770B_VK_DEVICE_SELECT}"' "$here/compose/a770-vulkan.yaml" && echo "ok   device: the container envelope pins the server to the selector" || { echo "FAIL device: the envelope does not pass the selector to the container"; fail=1; }
out=$(A770B_GEMMA4_8B_E4B_Q4KM_VULKAN_MODEL=Qwen3.5-9B-Q4_K_M.gguf A770B_QWEN35_9B_Q4KM_VULKAN_MODEL=gemma-4-E4B-it-Q4_K_M.gguf bash "$here/skills/local-build/scripts/local-build.sh" doctor 2>&1); printf '%s\n' "$out" | grep -q "MISSING profiles: profile gemma4-8b-e4b-q4km-vulkan serves qwen35-9b-q4km-vulkan's file" && echo "ok   doctor: an inverted builder.env is reported" || { echo "FAIL doctor: the inversion was not reported"; fail=1; }
out=$(bash "$here/skills/local-build/scripts/local-build.sh" doctor 2>&1); printf '%s\n' "$out" | grep -q "^ok   profiles:" && echo "ok   doctor: a clean environment is not warned about" || { echo "FAIL doctor: warned on a clean environment"; fail=1; }
# ── depth_probe.sh grades itself (item 1): the two shared-helper fixes another builder landed (commit 637c4a1) —
# a770b_ensure_corpus_file (never a silent seat-glob fallback) and kernel_resets_since (A770B_RESET_PATTERN, not a
# hard-coded Intel string) — plus the grading itself: PASS/FAIL per question and a final "n/3" line, exit 0 iff >=2/3.
grep -q 'a770b_ensure_corpus_file' "$here/harness/depth_probe.sh" && ! grep -q 'seat glob' "$here/harness/depth_probe.sh" \
  && echo "ok   depth_probe: generates/refuses the corpus via a770b_ensure_corpus_file, no silent seat-glob fallback" \
  || { echo "FAIL depth_probe: does not use a770b_ensure_corpus_file (or still falls back to a seat glob)"; fail=1; }
grep -q 'kernel_resets_since' "$here/harness/depth_probe.sh" && ! grep -q "engine reset|timedout" "$here/harness/depth_probe.sh" \
  && echo "ok   depth_probe: reads kernel resets through kernel_resets_since (A770B_RESET_PATTERN), not a hard-coded grep" \
  || { echo "FAIL depth_probe: does not use kernel_resets_since (or still hard-codes the Intel reset pattern)"; fail=1; }
dp_corpus="$t/dp-corpus.py"
{ for i in 1 2 3 4 5 6; do printf 'def helper_%d():\n    return %d\n\n' "$i" "$i"; done; head -c 4000 /dev/zero | tr '\0' '#'; } > "$dp_corpus"
mkdir -p "$t/dpbin"
cat > "$t/dpbin/curl" <<'DPCURL'
#!/bin/sh
# a real completion takes many seconds, giving depth_probe.sh's background VRAM sampler time to write at least one
# reading before it is killed; this fake must not answer instantly or that sampler file reads empty (float('') dies)
sleep 2.5
cat "$DP_FAKE_ANSWER_FILE"
DPCURL
chmod +x "$t/dpbin/curl"
python3 -c 'import json,sys; json.dump({"usage":{"prompt_tokens":1234},"timings":{"prompt_per_second":500,"predicted_per_second":20},"choices":[{"message":{"content":"orbital_checksum_v7 multiplies each byte by its 1-based position, sums them, and xors the sum with the salt (default 4171), then reduces the result modulo 65521, described as the Adler prime. Other real definitions include helper_1, helper_2, and helper_3."}}]}, open(sys.argv[1],"w"))' "$t/dp-good.json"
python3 -c 'import json,sys; json.dump({"usage":{},"timings":{},"choices":[{"message":{"content":"I could not determine the exact behaviour of the function or any other definitions in the source."}}]}, open(sys.argv[1],"w"))' "$t/dp-bad.json"
# depth_probe.sh cuts its prompt to a real token count with the server's own tokeniser now, rather than guessing
# four characters to the token, so these grading tests need something that answers /tokenize. The completion itself
# is still the fake curl above; this only stands in for the count.
cat > "$t/tokenizer.py" <<'TOKPY'
import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        # about three characters to the token, the ratio the kit's own corpus actually shows
        tokens = list(range(max(1, len(body.get("content", "")) // 3)))
        out = json.dumps({"tokens": tokens}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), Handler)
print(srv.server_port, flush=True)
srv.serve_forever()
TOKPY
python3 "$t/tokenizer.py" > "$t/tokport" 2>/dev/null &
tok_pid=$!
for _ in $(seq 1 50); do [ -s "$t/tokport" ] && break; sleep 0.1; done
tok_port=$(cat "$t/tokport" 2>/dev/null)
[ -n "$tok_port" ] || { echo "FAIL depth_probe: the stand-in tokeniser did not start"; fail=1; }

A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" PATH="$t/dpbin:$PATH" DP_FAKE_ANSWER_FILE="$t/dp-good.json" \
  bash "$here/harness/depth_probe.sh" 1000 > "$t/dp-good.out" 2>&1; dp_good_rc=$?
if [ "$dp_good_rc" = 0 ] && grep -q '^PASS: Q1' "$t/dp-good.out" && grep -q '^PASS: Q2' "$t/dp-good.out" \
  && grep -q '^PASS: Q3' "$t/dp-good.out" && grep -q 'depth probe at 1000: 3/3' "$t/dp-good.out" \
  && grep -q '^ANSWER:' "$t/dp-good.out" && grep -q 'prefill_tps=500' "$t/dp-good.out" \
  && grep -q 'decode_tps=20.0' "$t/dp-good.out"
then echo "ok   depth_probe: a fully-correct reply grades PASS on all three questions (3/3) and exits 0, the raw answer still printed"
else echo "FAIL depth_probe: good-answer grading did not pass as expected (rc=$dp_good_rc)"; cat "$t/dp-good.out"; fail=1
fi
A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" PATH="$t/dpbin:$PATH" DP_FAKE_ANSWER_FILE="$t/dp-bad.json" \
  bash "$here/harness/depth_probe.sh" 1000 > "$t/dp-bad.out" 2>&1; dp_bad_rc=$?
if [ "$dp_bad_rc" = 1 ] && grep -q '^FAIL: Q1' "$t/dp-bad.out" && grep -q '^FAIL: Q2' "$t/dp-bad.out" \
  && grep -q '^FAIL: Q3' "$t/dp-bad.out" && grep -qE 'depth probe at 1000: [01]/3' "$t/dp-bad.out" \
  && grep -q 'prefill_tps=not measured' "$t/dp-bad.out" && grep -q 'decode_tps=not measured' "$t/dp-bad.out" \
  && ! grep -q 'prefill_tps=0' "$t/dp-bad.out" && ! grep -q 'decode_tps=0' "$t/dp-bad.out"
then echo "ok   depth_probe: a reply with none of the planted facts grades FAIL on all three questions and exits 1"
else echo "FAIL depth_probe: bad-answer grading did not fail as expected (rc=$dp_bad_rc)"; cat "$t/dp-bad.out"; fail=1
fi
# ── the measured-deadline change: the deadline comes from the card's own curve, the prompt is cut to a real
# ── token count, and anything that could not be measured says so rather than reporting a number ──────────────
cat > "$t/pb-bench.json" <<'JSON'
{"raw":[{"n_depth":0,"n_prompt":8192,"n_gen":0,"avg_ts":575.906343},{"n_depth":0,"n_prompt":0,"n_gen":128,"avg_ts":45.772166},
        {"n_depth":8192,"n_prompt":8192,"n_gen":0,"avg_ts":414.080038},{"n_depth":8192,"n_prompt":0,"n_gen":128,"avg_ts":36.399182},
        {"n_depth":32768,"n_prompt":8192,"n_gen":0,"avg_ts":218.792395},{"n_depth":32768,"n_prompt":0,"n_gen":128,"avg_ts":23.11061},
        {"n_depth":100000,"n_prompt":8192,"n_gen":0,"avg_ts":89.263201},{"n_depth":100000,"n_prompt":0,"n_gen":128,"avg_ts":11.621887}]}
JSON
pb_100k=$(python3 "$here/harness/prompt_budget.py" time --tokens 100000 --gen 96 --bench "$t/pb-bench.json" 2>/dev/null)
pb_8k=$(python3 "$here/harness/prompt_budget.py" time --tokens 8000 --gen 96 --bench "$t/pb-bench.json" 2>/dev/null)
if [ "$pb_100k" -gt 900 ] && [ "$pb_100k" -lt 1400 ] && [ "$pb_8k" -lt 400 ] 2>/dev/null
then echo "ok   prompt_budget: the deadline is integrated from the card's own measured curve — about ${pb_100k}s at 100k against ${pb_8k}s at 8k, a spread no single constant fits"
else echo "FAIL prompt_budget: the integrated deadline is not what the measured curve says (8k=$pb_8k 100k=$pb_100k)"; fail=1
fi
printf '[{"n_depth":0,"n_prompt":8192,"n_gen":0,"avg_ts":72.97},{"n_depth":8192,"n_prompt":8192,"n_gen":0,"avg_ts":64.52}]' > "$t/pb-list.json"
pb_list=$(python3 "$here/harness/prompt_budget.py" time --tokens 98000 --bench "$t/pb-list.json" 2>/dev/null); pb_list_rc=$?
pb_none=$(python3 "$here/harness/prompt_budget.py" time --tokens 98000 2>/dev/null)
if [ "$pb_list_rc" = 0 ] && [ "$pb_list" -gt 3600 ] && [ "$pb_none" -ge 7200 ] 2>/dev/null
then echo "ok   prompt_budget: a bench file that is a bare list is read rather than crashed on, and with no curve at all the deadline is the cap, never a low guess"
else echo "FAIL prompt_budget: the bare-list bench (rc=$pb_list_rc, $pb_list) or the unmeasured fallback ($pb_none) is wrong"; fail=1
fi
printf '{"raw":[{"n_depth":8192,"n_prompt":8192,"n_gen":0,"avg_ts":414.08}]}' > "$t/pb-one.json"
pb_one_note=$(python3 "$here/harness/prompt_budget.py" time --tokens 100000 --bench "$t/pb-one.json" 2>&1 >/dev/null)
printf '%s' "$pb_one_note" | grep -q UNMEASURED \
  && echo "ok   prompt_budget: a single measured depth cannot be extrapolated — it is refused as unmeasured, never charged at the shallow rate" \
  || { echo "FAIL prompt_budget: a single measured depth was extrapolated instead of refused"; fail=1; }
pb_fit=$(python3 "$here/harness/prompt_budget.py" fit --corpus "$dp_corpus" --target 1000 --out "$t/pb-prompt" --overhead 64 --url "http://127.0.0.1:$tok_port" 2>/dev/null)
pb_short_rc=0; python3 "$here/harness/prompt_budget.py" fit --corpus "$dp_corpus" --target 100000 --out "$t/pb-prompt2" --overhead 64 --url "http://127.0.0.1:$tok_port" >/dev/null 2>&1 || pb_short_rc=$?
if [ -n "$pb_fit" ] && [ "$pb_fit" -le 1000 ] && [ "$pb_fit" -ge 900 ] && [ "$pb_short_rc" = 2 ] 2>/dev/null
then echo "ok   prompt_budget: the prompt is cut to a real token count at or just under the target ($pb_fit for 1000), and a corpus too short to reach it is refused rather than short-filled"
else echo "FAIL prompt_budget: fit missed the target ($pb_fit) or short-filled instead of refusing (rc=$pb_short_rc)"; fail=1
fi
printf '' > "$t/dp-none.json"
A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" PATH="$t/dpbin:$PATH" DP_FAKE_ANSWER_FILE="$t/dp-none.json" \
  bash "$here/harness/depth_probe.sh" 1000 > "$t/dp-none.out" 2>&1; dp_none_rc=$?
python3 -c 'import json,sys; json.dump({"choices":[{"message":{"content":"   "}}]}, open(sys.argv[1],"w"))' "$t/dp-empty.json"
A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" PATH="$t/dpbin:$PATH" DP_FAKE_ANSWER_FILE="$t/dp-empty.json" \
  bash "$here/harness/depth_probe.sh" 1000 > "$t/dp-empty.out" 2>&1; dp_empty_rc=$?
if [ "$dp_none_rc" = 3 ] && grep -q 'not measured' "$t/dp-none.out" && ! grep -qE ': [0-9]/3' "$t/dp-none.out" \
  && [ "$dp_empty_rc" = 1 ] && grep -q 'depth probe at 1000: 0/3' "$t/dp-empty.out"
then echo "ok   depth_probe: a request the server never answered is 'not measured' and exits 3, while a model that answers with nothing is graded 0/3 and exits 1"
else echo "FAIL depth_probe: unanswered (rc=$dp_none_rc) and empty-answer (rc=$dp_empty_rc) are not told apart"; cat "$t/dp-none.out" "$t/dp-empty.out"; fail=1
fi
# ── the truncation instrumentation: when a reasoning budget cuts thinking off, llama-server injects the budget
# message into reasoning_content, and the probe records reasoning_truncated from that marker ────────────────────
python3 -c 'import json,sys; json.dump({"usage":{},"timings":{},"choices":[{"message":{"content":"orbital_checksum_v7 multiplies each byte by its 1-based position, xors the sum with the salt (default 4171), then reduces modulo 65521, the Adler prime. Other definitions include helper_1, helper_2, helper_3.","reasoning_content":"I need to locate the function and check its behaviour step by step... budget spent, answer now"}}]}, open(sys.argv[1],"w"))' "$t/dp-trunc.json"
A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" A770B_BUDGET_MESSAGE="budget spent, answer now" PATH="$t/dpbin:$PATH" DP_FAKE_ANSWER_FILE="$t/dp-trunc.json" \
  bash "$here/harness/depth_probe.sh" 1000 > "$t/dp-trunc.out" 2>&1; dp_trunc_rc=$?
python3 -c 'import json,sys; json.dump({"usage":{},"timings":{},"choices":[{"message":{"content":"orbital_checksum_v7 multiplies each byte by its 1-based position, xors the sum with the salt (default 4171), then reduces modulo 65521, the Adler prime. Other definitions include helper_1, helper_2, helper_3.","reasoning_content":"I need to locate the function and check its behaviour step by step, then answer."}}]}, open(sys.argv[1],"w"))' "$t/dp-complete.json"
A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" A770B_BUDGET_MESSAGE="budget spent, answer now" PATH="$t/dpbin:$PATH" DP_FAKE_ANSWER_FILE="$t/dp-complete.json" \
  bash "$here/harness/depth_probe.sh" 1000 > "$t/dp-complete.out" 2>&1; dp_complete_rc=$?
if [ "$dp_trunc_rc" = 0 ] && grep -q 'reasoning_truncated=True' "$t/dp-trunc.out" \
  && [ "$dp_complete_rc" = 0 ] && grep -q 'reasoning_truncated=False' "$t/dp-complete.out"
then echo "ok   depth_probe: thinking cut off by the budget is recorded reasoning_truncated=True, completed thinking False"
else echo "FAIL depth_probe: truncation not recorded (trunc_rc=$dp_trunc_rc complete_rc=$dp_complete_rc)"; cat "$t/dp-trunc.out" "$t/dp-complete.out"; fail=1
fi
# ── the depth probe's header line, four ways: an absent count says so rather than printing 0, a reported zero ────
# ── rate is a real zero and not "not measured", and a reply that never put content on the wire is the unanswered ─
# ── path (exit 3) rather than a graded 0/3. These read only the header, so a quick stand-in curl is enough: the  ─
# ── sampler still takes its first reading before the stand-in answers.                                       ─
mkdir -p "$t/dpbin-fast"
cat > "$t/dpbin-fast/curl" <<'DPCURL'
#!/bin/sh
sleep 0.3
cat "$DP_FAKE_ANSWER_FILE"
DPCURL
chmod +x "$t/dpbin-fast/curl"
python3 -c 'import json,sys; json.dump({"usage":{"prompt_tokens":10},"choices":[{"message":{"content":"the Adler prime"}}]}, open(sys.argv[1],"w"))' "$t/dp-f-count.json"
python3 -c 'import json,sys; json.dump({"usage":{"prompt_tokens":10},"timings":{"prompt_per_second":0,"predicted_per_second":0},"choices":[{"message":{"content":"the Adler prime"}}]}, open(sys.argv[1],"w"))' "$t/dp-f-zeros.json"
python3 -c 'import json,sys; json.dump({"choices":[{"message":{"content":"the Adler prime"}}]}, open(sys.argv[1],"w"))' "$t/dp-f-nousage.json"
python3 -c 'import json,sys; json.dump({"usage":{"prompt_tokens":10},"choices":[{"message":{"reasoning_content":"I thought it through and stopped"}}]}, open(sys.argv[1],"w"))' "$t/dp-f-nocontent.json"
dp_hdr(){ A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" \
  PATH="$t/dpbin-fast:$PATH" DP_FAKE_ANSWER_FILE="$1" bash "$here/harness/depth_probe.sh" 1000 > "$2" 2>&1; }
dp_hdr "$t/dp-f-count.json" "$t/dp-f-count.out"; dp_count_rc=$?
dp_hdr "$t/dp-f-zeros.json" "$t/dp-f-zeros.out"; dp_zeros_rc=$?
dp_hdr "$t/dp-f-nousage.json" "$t/dp-f-nousage.out"; dp_nousage_rc=$?
dp_hdr "$t/dp-f-nocontent.json" "$t/dp-f-nocontent.out"; dp_nocontent_rc=$?
if grep -q 'prompt_tokens=10 wall=.*prefill_tps=not measured decode_tps=not measured' "$t/dp-f-count.out" \
  && grep -q 'prefill_tps=0 decode_tps=0.0' "$t/dp-f-zeros.out" \
  && grep -q 'prompt_tokens=not measured' "$t/dp-f-nousage.out" \
  && ! grep -q 'prompt_tokens=0' "$t/dp-f-nousage.out" \
  && [ "$dp_nocontent_rc" = 3 ] && grep -q 'depth probe at 1000: not measured' "$t/dp-f-nocontent.out" \
  && ! grep -qE ': [0-9]+/3' "$t/dp-f-nocontent.out"
then echo "ok   depth_probe: usage 10 with no timings prints 10 and two not measured, a reported zero rate prints 0 and 0.0, a reply with no usage prints prompt_tokens=not measured and never 0, and a reply with reasoning but no content key is the unanswered exit 3 and is never graded 0/3 (count rc=$dp_count_rc zeros rc=$dp_zeros_rc nousage rc=$dp_nousage_rc)"
else echo "FAIL depth_probe: the header fixtures did not print as expected (count rc=$dp_count_rc zeros rc=$dp_zeros_rc nousage rc=$dp_nousage_rc nocontent rc=$dp_nocontent_rc)"; cat "$t/dp-f-count.out" "$t/dp-f-zeros.out" "$t/dp-f-nousage.out" "$t/dp-f-nocontent.out"; fail=1
fi
# ── harness/ctx_sweep.sh's own behaviour: the window rung proved with no card and no server. The stand-in
# tokeniser above sizes each prompt; a fake curl answers the completion from a file the check names, and answers
# the health check that follows it, so every path below runs without a model.
mkdir -p "$t/csbin"
cat > "$t/csbin/curl" <<'CSCURL'
#!/bin/sh
[ -n "${CS_CURL_LOG:-}" ] && printf '%s\n' "$*" >> "$CS_CURL_LOG"
for a in "$@"; do
  case "$a" in */health) printf '{"status":"ok"}'; exit 0 ;; esac
done
# a real completion takes many seconds, giving the sweep's background VRAM sampler time to write a reading
sleep 1
cat "$CS_FAKE_ANSWER_FILE"
CSCURL
chmod +x "$t/csbin/curl"
cs_answer(){ # cs_answer <file> <prompt_tokens the server claims it received>
  python3 -c 'import json,sys; json.dump({"usage":{"prompt_tokens":int(sys.argv[2])},"timings":{"prompt_ms":12000,"prompt_per_second":500,"predicted_per_second":20},"choices":[{"message":{"content":"it computes a checksum"}}]}, open(sys.argv[1],"w"))' "$1" "$2"
}
cs_answer "$t/cs-in-tolerance.json" 990
cs_answer "$t/cs-far-off.json" 1500
printf '' > "$t/cs-no-answer.json"
run_sweep(){ # run_sweep <answer file> <harness directory> <sizes…>
  local answer=$1 hdir=$2; shift 2
  : > "$t/cs-curl.log"
  CS_FAKE_ANSWER_FILE="$answer" CS_CURL_LOG="$t/cs-curl.log" A770B_SWEEP_MAX_TIME="${CS_MAX_TIME:-}" \
    A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" \
    PATH="$t/csbin:$PATH" bash "$hdir/ctx_sweep.sh" "$@"
}
cs_ok=$(run_sweep "$t/cs-in-tolerance.json" "$here/harness" 1000 2>&1); cs_ok_rc=$?
cs_off=$(run_sweep "$t/cs-far-off.json" "$here/harness" 1000 2>&1); cs_off_rc=$?
if [ "$cs_ok_rc" = 0 ] && printf '%s\n' "$cs_ok" | grep -qE '^1000 +990 ' && ! printf '%s\n' "$cs_ok" | grep -q 'NOT MEASURED' \
  && [ "$cs_off_rc" != 0 ] && printf '%s\n' "$cs_off" | grep -q '1000: NOT MEASURED' \
  && printf '%s\n' "$cs_off" | grep -q '1500 tokens' && ! printf '%s\n' "$cs_off" | grep -qE '^1000 +1500 '
then echo "ok   ctx_sweep: a point whose prompt reached the server at the size asked for is reported as it always was, and one that arrived far from that size is reported as not measured and fails the rung, never filed under the size nothing measured"
else echo "FAIL ctx_sweep: the size the server reports is not compared with the size asked for (in tolerance rc=$cs_ok_rc, far off rc=$cs_off_rc)"; printf '%s\n' "$cs_ok" "$cs_off" | tail -20; fail=1
fi
cs_none=$(run_sweep "$t/cs-no-answer.json" "$here/harness" 1000 2>&1); cs_none_rc=$?
if [ "$cs_none_rc" != 0 ] && printf '%s\n' "$cs_none" | grep -q '1000: NO ANSWER' \
  && ! printf '%s\n' "$cs_none" | grep -qE '^1000 +[0-9]'
then echo "ok   ctx_sweep: a point the server never answered fails the rung and prints no row, so it can never be read as a measurement"
else echo "FAIL ctx_sweep: an unanswered point did not fail the rung (rc=$cs_none_rc)"; printf '%s\n' "$cs_none" | tail -20; fail=1
fi
# the corpus above is a few thousand characters: it can reach 1000 tokens and nothing like 100000. Both sizes are
# proved before the first point is served, so nothing is sent at all (the fake curl's log stays empty).
cs_short=$(run_sweep "$t/cs-in-tolerance.json" "$here/harness" 1000 100000 2>&1); cs_short_rc=$?
if [ "$cs_short_rc" != 0 ] && printf '%s\n' "$cs_short" | grep -q '100000-token prompt' \
  && ! printf '%s\n' "$cs_short" | grep -q '^target ' && [ ! -s "$t/cs-curl.log" ]
then echo "ok   ctx_sweep: a corpus too short for the larger size refuses the rung, naming that size, before any point is served"
else echo "FAIL ctx_sweep: the unreachable size was not refused before serving (rc=$cs_short_rc, curl log $(wc -l < "$t/cs-curl.log") lines)"; printf '%s\n' "$cs_short" | tail -20; fail=1
fi
# the estimator forced to fail: a copy of harness/ that sizes prompts through the real one and refuses to predict. The
# point runs all the same, with no time limit, and a caller's own limit is named.
cp -r "$here/harness" "$t/csharness"
cat > "$t/csharness/prompt_budget.py" <<CSPB
#!/usr/bin/env python3
"""Stands in for the estimator: sizes prompts through the real one, and fails when asked for a prediction."""
import subprocess
import sys

if len(sys.argv) > 1 and sys.argv[1] == "time":
    print("the curve reader could not run", file=sys.stderr)
    sys.exit(1)
sys.exit(subprocess.run([sys.executable, "$here/harness/prompt_budget.py"] + sys.argv[1:]).returncode)
CSPB
cs_fb=$(run_sweep "$t/cs-in-tolerance.json" "$t/csharness" 1000 2>&1); cs_fb_rc=$?
cp "$t/cs-curl.log" "$t/cs-curl.log.unset"
cs_ov=$(CS_MAX_TIME=42 run_sweep "$t/cs-in-tolerance.json" "$t/csharness" 1000 2>&1); cs_ov_rc=$?
if [ "$cs_fb_rc" = 0 ] && ! printf '%s\n' "$cs_fb" | grep -q 'limit ' \
  && printf '%s\n' "$cs_fb" | grep -qE '^1000 +990 ' && grep -q -- '--max-time 0 ' "$t/cs-curl.log.unset" \
  && [ "$cs_ov_rc" = 0 ] && printf '%s\n' "$cs_ov" | grep -q 'set by A770B_SWEEP_MAX_TIME'
then echo "ok   ctx_sweep: a point has no time limit of its own, with or without a prediction, and the operator's own limit is named and sent"
else echo "FAIL ctx_sweep: a point was given a limit nobody set, or the set limit was not named (unset rc=$cs_fb_rc, set rc=$cs_ov_rc)"; printf '%s\n' "$cs_fb" "$cs_ov" | tail -20; fail=1
fi
python3 -c 'import json,sys; json.dump({"usage":{"prompt_tokens":990},"choices":[{"message":{"content":"it computes a checksum"}}]}, open(sys.argv[1],"w"))' "$t/cs-no-rate.json"
cs_norate=$(run_sweep "$t/cs-no-rate.json" "$here/harness" 1000 2>&1); cs_norate_rc=$?
if [ "$cs_norate_rc" != 0 ] && printf '%s\n' "$cs_norate" | grep -q '1000: NOT MEASURED: the server reported no prefill or decode rate' \
  && ! printf '%s\n' "$cs_norate" | grep -qE '^1000 +990 '
then echo "ok   ctx_sweep: a reply with no prefill or decode rate is NOT MEASURED and fails the rung, never a zero"
else echo "FAIL ctx_sweep: a missing rate was not refused (rc=$cs_norate_rc)"; printf '%s\n' "$cs_norate" | tail -20; fail=1
fi
# and when both refusals would apply at once: no timings at all, and a prompt that landed far from the size asked
# for. The rate is the thing this point never measured, and it is refused before anything is subtracted on the
# token count — a distance the point was never asked to prove must not become the reason printed for it.
python3 -c 'import json,sys; json.dump({"usage":{"prompt_tokens":1500},"choices":[{"message":{"content":"it computes a checksum"}}]}, open(sys.argv[1],"w"))' "$t/cs-no-rate-far-off.json"
cs_norate_far=$(run_sweep "$t/cs-no-rate-far-off.json" "$here/harness" 1000 2>&1); cs_norate_far_rc=$?
if [ "$cs_norate_far_rc" != 0 ] \
  && printf '%s\n' "$cs_norate_far" | grep -q '1000: NOT MEASURED: the server reported no prefill or decode rate' \
  && ! printf '%s\n' "$cs_norate_far" | grep -q 'away from the 1000 asked for' \
  && ! printf '%s\n' "$cs_norate_far" | grep -qE '^1000 +1500 '
then echo "ok   ctx_sweep: a point that gave no rate and also landed far from the size asked for is refused for its missing rate, not for its depth — nothing was computed on the token count to decide it"
else echo "FAIL ctx_sweep: the depth sentence buried the missing rate (rc=$cs_norate_far_rc)"; printf '%s\n' "$cs_norate_far" | tail -20; fail=1
fi
# a streamed completion: two data lines, then [DONE]. Rates come from the client clock. No usage is still a failure.
mkdir -p "$t/csbin-stream" "$t/csbin-stream-bare"
cat > "$t/csbin-stream/curl" <<'CSCURL'
#!/bin/sh
[ -n "${CS_CURL_LOG:-}" ] && printf '%s\n' "$*" >> "$CS_CURL_LOG"
for a in "$@"; do
  case "$a" in */health) printf '%s' '{"status":"ok"}'; exit 0 ;; esac
done
body=""
prev=""
for a in "$@"; do
  if [ "$prev" = "-d" ]; then
    case "$a" in @*) body=${a#@} ;; esac
  fi
  prev=$a
done
stream=0
if [ -n "$body" ] && python3 -c 'import json,sys; b=json.load(open(sys.argv[1],encoding="utf-8")); opts=b.get("stream_options") if isinstance(b.get("stream_options"), dict) else {}; sys.exit(0 if b.get("stream") is True and opts.get("include_usage") is True else 1)' "$body"; then
  stream=1
fi
if [ "$stream" != 1 ]; then
  printf '%s\n' '{"usage":{"prompt_tokens":990},"choices":[{"message":{"content":"it computes a checksum"}}]}'
  exit 0
fi
sleep 0.4
printf '%s\n' 'data: {"choices":[{"delta":{"content":"it computes a checksum"}}]}'
sleep 0.4
printf '%s\n' 'data: {"choices":[{"delta":{"content":""}}],"usage":{"prompt_tokens":990,"completion_tokens":8}}'
printf '%s\n' 'data: [DONE]'
CSCURL
cat > "$t/csbin-stream-bare/curl" <<'CSCURL'
#!/bin/sh
[ -n "${CS_CURL_LOG:-}" ] && printf '%s\n' "$*" >> "$CS_CURL_LOG"
for a in "$@"; do
  case "$a" in */health) printf '%s' '{"status":"ok"}'; exit 0 ;; esac
done
body=""
prev=""
for a in "$@"; do
  if [ "$prev" = "-d" ]; then
    case "$a" in @*) body=${a#@} ;; esac
  fi
  prev=$a
done
stream=0
if [ -n "$body" ] && python3 -c 'import json,sys; b=json.load(open(sys.argv[1],encoding="utf-8")); opts=b.get("stream_options") if isinstance(b.get("stream_options"), dict) else {}; sys.exit(0 if b.get("stream") is True and opts.get("include_usage") is True else 1)' "$body"; then
  stream=1
fi
if [ "$stream" != 1 ]; then
  printf '%s\n' '{"usage":{"prompt_tokens":990},"timings":{"prompt_ms":12000,"prompt_per_second":500,"predicted_per_second":20},"choices":[{"message":{"content":"it computes a checksum"}}]}'
  exit 0
fi
printf '%s\n' 'data: {"choices":[{"delta":{"content":"it computes"}}]}'
printf '%s\n' 'data: {"choices":[{"delta":{"content":" a checksum"}}]}'
printf '%s\n' 'data: [DONE]'
CSCURL
chmod +x "$t/csbin-stream/curl" "$t/csbin-stream-bare/curl"
cs_stream=$(CS_CURL_LOG="$t/cs-curl.log" A770B_SWEEP_MAX_TIME='' A770B_SWEEP_STREAM=1 \
  A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" \
  PATH="$t/csbin-stream:$PATH" bash "$here/harness/ctx_sweep.sh" 1000 2>&1); cs_stream_rc=$?
cs_stream_off=$(CS_CURL_LOG="$t/cs-curl.log" A770B_SWEEP_MAX_TIME='' \
  A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" \
  PATH="$t/csbin-stream:$PATH" bash "$here/harness/ctx_sweep.sh" 1000 2>&1); cs_stream_off_rc=$?
cs_stream_bare=$(CS_CURL_LOG="$t/cs-curl.log" A770B_SWEEP_MAX_TIME='' A770B_SWEEP_STREAM=1 \
  A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" \
  PATH="$t/csbin-stream-bare:$PATH" bash "$here/harness/ctx_sweep.sh" 1000 2>&1); cs_stream_bare_rc=$?
cs_stream_rates=1
printf '%s\n' "$cs_stream" | awk '$1==1000 && $2==990 { if ($4 ~ /^[0-9]+(\.[0-9]+)?$/ && $5 ~ /^[0-9]+(\.[0-9]+)?$/ && $4+0>0 && $5+0>0) found=1 } END { exit found?0:1 }' || cs_stream_rates=0
if [ "$cs_stream_rc" = 0 ] && [ "$cs_stream_rates" = 1 ] && ! printf '%s\n' "$cs_stream" | grep -q 'NOT MEASURED' \
  && [ "$cs_stream_off_rc" != 0 ] && printf '%s\n' "$cs_stream_off" | grep -q '1000: NOT MEASURED: the server reported no prefill or decode rate' \
  && [ "$cs_stream_bare_rc" != 0 ] && printf '%s\n' "$cs_stream_bare" | grep -q '1000: NOT MEASURED' \
  && ! printf '%s\n' "$cs_stream_bare" | grep -qE '^1000 +[0-9]'
then echo "ok   ctx_sweep: a streamed completion prints a numeric prefill and decode rate, and a stream with no usage is NOT MEASURED"
else echo "FAIL ctx_sweep: stream rates were not measured from the client clock (stream rc=$cs_stream_rc rates=$cs_stream_rates bare rc=$cs_stream_bare_rc unset rc=$cs_stream_off_rc)"; printf '%s\n' "$cs_stream" "$cs_stream_off" "$cs_stream_bare" | tail -30; fail=1
fi
# the branch markers the ladder reads must stay in the reader, and the four zeros that used to stand in for a
# missing measurement must never come back.
if grep -q 'include_usage' "$here/harness/ctx_sweep.sh" && grep -q 'NO_ANSWER' "$here/harness/ctx_sweep.sh" \
  && grep -q 'UNMEASURED' "$here/harness/ctx_sweep.sh" && grep -q 'MISSING' "$here/harness/ctx_sweep.sh" \
  && ! grep -q '0 0 0 0' "$here/harness/ctx_sweep.sh"
then echo "ok   ctx_sweep: include_usage is still asked for and NO_ANSWER, UNMEASURED and MISSING are all still there, and the file holds no '0 0 0 0' standing in for a missing measurement"
else echo "FAIL ctx_sweep: a branch marker is gone (include_usage/NO_ANSWER/UNMEASURED/MISSING) or '0 0 0 0' came back"; fail=1
fi
# a null token count is two different things and the sweep says them apart: a stream whose every event is the
# server's own refusal is NO ANSWER, a stream that carried a completion and simply never reported a count is
# NOT MEASURED. Only the absence of choices is not enough to call it a refusal.
mkdir -p "$t/csbin-stream-refused" "$t/csbin-stream-usage"
cat > "$t/csbin-stream-refused/curl" <<'CSCURL'
#!/bin/sh
[ -n "${CS_CURL_LOG:-}" ] && printf '%s\n' "$*" >> "$CS_CURL_LOG"
for a in "$@"; do
  case "$a" in */health) printf '%s' '{"status":"ok"}'; exit 0 ;; esac
done
printf '%s\n' 'data: {"error":{"code":400,"message":"the requested capacity exceeds the context"}}'
printf '%s\n' 'data: [DONE]'
CSCURL
cat > "$t/csbin-stream-usage/curl" <<'CSCURL'
#!/bin/sh
[ -n "${CS_CURL_LOG:-}" ] && printf '%s\n' "$*" >> "$CS_CURL_LOG"
for a in "$@"; do
  case "$a" in */health) printf '%s' '{"status":"ok"}'; exit 0 ;; esac
done
printf '%s\n' 'data: {"usage":{"completion_tokens":8}}'
printf '%s\n' 'data: [DONE]'
CSCURL
chmod +x "$t/csbin-stream-refused/curl" "$t/csbin-stream-usage/curl"
cs_null_refused=$(CS_CURL_LOG="$t/cs-curl.log" A770B_SWEEP_MAX_TIME='' A770B_SWEEP_STREAM=1 \
  A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" \
  PATH="$t/csbin-stream-refused:$PATH" bash "$here/harness/ctx_sweep.sh" 1000 2>&1); cs_null_refused_rc=$?
cs_null_usage=$(CS_CURL_LOG="$t/cs-curl.log" A770B_SWEEP_MAX_TIME='' A770B_SWEEP_STREAM=1 \
  A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" \
  PATH="$t/csbin-stream-usage:$PATH" bash "$here/harness/ctx_sweep.sh" 1000 2>&1); cs_null_usage_rc=$?
if [ "$cs_null_refused_rc" != 0 ] && printf '%s\n' "$cs_null_refused" | grep -q '1000: NO ANSWER' \
  && printf '%s\n' "$cs_null_refused" | grep -q 'the requested capacity exceeds the context' \
  && ! printf '%s\n' "$cs_null_refused" | grep -q 'the completion had no prompt token count' \
  && [ "$cs_null_usage_rc" != 0 ] && printf '%s\n' "$cs_null_usage" | grep -q '1000: NOT MEASURED: the completion had no prompt token count' \
  && ! printf '%s\n' "$cs_null_usage" | grep -q '1000: NO ANSWER'
then echo "ok   ctx_sweep: a stream of nothing but the server's refusal is NO ANSWER with its words, and a stream whose events hold usage but no prompt count and no error is NOT MEASURED — the absence of choices alone never calls a null count a refusal (refused rc=$cs_null_refused_rc usage rc=$cs_null_usage_rc)"
else echo "FAIL ctx_sweep: the null-token sentences were not told apart (refused rc=$cs_null_refused_rc usage rc=$cs_null_usage_rc)"; printf '%s\n' "$cs_null_refused" "$cs_null_usage" | tail -30; fail=1
fi
mkdir -p "$t/csbin-empty"
cat > "$t/csbin-empty/curl" <<'CSCURL'
#!/bin/sh
[ -n "${CS_CURL_LOG:-}" ] && printf '%s\n' "$*" >> "$CS_CURL_LOG"
for a in "$@"; do
  case "$a" in */health) exit 0 ;; esac
done
sleep 1
cat "$CS_FAKE_ANSWER_FILE"
CSCURL
chmod +x "$t/csbin-empty/curl"
cs_empty=$(CS_FAKE_ANSWER_FILE="$t/cs-in-tolerance.json" CS_CURL_LOG="$t/cs-curl.log" A770B_SWEEP_MAX_TIME='' \
  A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" \
  PATH="$t/csbin-empty:$PATH" bash "$here/harness/ctx_sweep.sh" 1000 2>&1); cs_empty_rc=$?
if [ "$cs_empty_rc" = 0 ] && printf '%s\n' "$cs_empty" | grep -qE '^1000 +990 ' \
  && ! printf '%s\n' "$cs_empty" | grep -q 'server not healthy'
then echo "ok   ctx_sweep: an empty HTTP success from /health still counts as healthy"
else echo "FAIL ctx_sweep: an empty /health was treated as dead (rc=$cs_empty_rc)"; printf '%s\n' "$cs_empty" | tail -20; fail=1
fi
mkdir -p "$t/csbin-novram" "$t/csbin-zerovram"
cp "$t/csbin/curl" "$t/csbin-novram/curl"
cp "$t/csbin/curl" "$t/csbin-zerovram/curl"
printf '#!/bin/sh\necho "[]"\n' > "$t/csbin-novram/nvtop"
printf '#!/bin/sh\necho '\''[{"device_name": "Intel Arc A770 DG2", "mem_total": 17179869184, "mem_used": 0, "mem_free": 17179869184}]'\''\n' > "$t/csbin-zerovram/nvtop"
chmod +x "$t/csbin-novram/curl" "$t/csbin-novram/nvtop" "$t/csbin-zerovram/curl" "$t/csbin-zerovram/nvtop"
cs_novram=$(CS_FAKE_ANSWER_FILE="$t/cs-in-tolerance.json" CS_CURL_LOG="$t/cs-curl.log" A770B_SWEEP_MAX_TIME='' \
  A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" A770B_GPU_MATCH=DG2 \
  PATH="$t/csbin-novram:$PATH" bash "$here/harness/ctx_sweep.sh" 1000 2>&1); cs_novram_rc=$?
cs_zerovram=$(CS_FAKE_ANSWER_FILE="$t/cs-in-tolerance.json" CS_CURL_LOG="$t/cs-curl.log" A770B_SWEEP_MAX_TIME='' \
  A770B_CORPUS_FILE="$dp_corpus" A770B_REFUSE=/nonexistent A770B_HOST=127.0.0.1 A770B_PORT="$tok_port" A770B_GPU_MATCH=DG2 \
  PATH="$t/csbin-zerovram:$PATH" bash "$here/harness/ctx_sweep.sh" 1000 2>&1); cs_zerovram_rc=$?
printf '%s\n' "$cs_novram" > "$t/cs-novram.log"
printf '%s\n' "$cs_zerovram" > "$t/cs-zerovram.log"
python3 "$here/harness/ladder_row.py" "$t/cs-novram-row.json" test /models/m.gguf 4096 q8_0 q8_0 off "" 600 test SUITE-1@1 1000 "" "" "" "" "$t/cs-novram.log" "" "" "" "" "" "2026-09-09T00:00:00" >/dev/null 2>&1
python3 "$here/harness/ladder_row.py" "$t/cs-zerovram-row.json" test /models/m.gguf 4096 q8_0 q8_0 off "" 600 test SUITE-1@1 1000 "" "" "" "" "$t/cs-zerovram.log" "" "" "" "" "" "2026-09-09T00:00:00" >/dev/null 2>&1
if [ "$cs_novram_rc" = 0 ] && printf '%s\n' "$cs_novram" | grep -qE '^1000 +990 .* unavailable +[0-9-]+[[:space:]]*$' \
  && ! printf '%s\n' "$cs_novram" | grep -qE '^1000 .* 0(\.0)?GiB ' \
  && [ "$cs_zerovram_rc" = 0 ] && printf '%s\n' "$cs_zerovram" | grep -qE '^1000 +990 .* 0(\.0)?GiB +[0-9-]+[[:space:]]*$' \
  && python3 -c '
import json, sys
nv = json.load(open(sys.argv[1]))
zv = json.load(open(sys.argv[2]))
np = nv["rungs"]["window_sweep"]["1000"]
zp = zv["rungs"]["window_sweep"]["1000"]
assert np["vram_max_gib"] is None and np["tokens"] == 990 and np["decode_tps"] == 20.0
assert nv["computed"]["speed"]["far_end"]["tokens"] == 990
assert type(zp["vram_max_gib"]) is float and zp["vram_max_gib"] == 0.0 and zp["tokens"] == 990 and zp["decode_tps"] == 20.0
assert zv["computed"]["speed"]["far_end"]["tokens"] == 990
' "$t/cs-novram-row.json" "$t/cs-zerovram-row.json" 2>/dev/null
then echo "ok   ctx_sweep: missing VRAM telemetry prints unavailable (JSON null in ladder_row) while measured zero prints 0.0GiB (0.0 in ladder_row)"
else echo "FAIL ctx_sweep: missing vs zero VRAM telemetry did not round-trip (no_rc=$cs_novram_rc zero_rc=$cs_zerovram_rc)"; printf '%s\n' "$cs_novram" "$cs_zerovram" | tail -20; fail=1
fi
# a GGUF with no registry row: the dry-run paths never open the file, so this is a name inside the test's own
# temporary directory — never a path on the machine that happens to be running the suite.
lad_res=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/lad3" bash "$here/harness/ladder.sh" "$t/no-row-model.gguf" --ctx 40000 --dry-run 2>&1)
lad_seat=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/lad4" bash "$here/harness/ladder.sh" qwen35-9b-q4km-vulkan --seat "$t/mine" --dry-run 2>&1)
lad_small=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/lad5" bash "$here/harness/ladder.sh" "$t/no-row-model.gguf" --ctx 8192 --dry-run 2>&1); lad_small_rc=$?
lad_flag=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/lad6" bash "$here/harness/ladder.sh" qwen35-9b-q4km-vulkan --seat --fresh --dry-run 2>&1); lad_flag_rc=$?
if printf '%s\n' "$lad_res" | grep -q 'far_end=38976' && ! printf '%s\n' "$lad_res" | grep -q -- '--bench' \
  && printf '%s\n' "$lad_res" | grep -q -- 'kit-seat --fresh' && ! printf '%s\n' "$lad_seat" | grep -q -- '--fresh' \
  && [ "$lad_small_rc" != 0 ] && printf '%s\n' "$lad_small" | grep -q '8000-token shallow point' \
  && [ "$lad_flag_rc" != 0 ] && printf '%s\n' "$lad_flag" | grep -q 'looks like an option'
then echo "ok   ladder: the far end leaves 1024 tokens under the window, the long rungs are not handed a speed file, only the kit's own seat is replaced, and a window too small for both sweep points or a seat that is really a flag are refused"
else echo "FAIL ladder: far end, speed-file handoff, seat replacement or the two refusals are not as expected"; printf '%s\n' "$lad_res" | head -12; fail=1
fi
kill "$tok_pid" 2>/dev/null; wait "$tok_pid" 2>/dev/null

# ── harness/ladder.sh (item 2): the one command that produces a row — --dry-run prints all six rungs and writes nothing
lad_out=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/ladder-data" bash "$here/harness/ladder.sh" qwen35-9b-q4km-vulkan --dry-run 2>&1)
if printf '%s\n' "$lad_out" | grep -q 'rung 1/6' && printf '%s\n' "$lad_out" | grep -q 'serve_compose.sh' \
  && ! printf '%s\n' "$lad_out" | grep -q 'bench_speed.sh' \
  && { printf '%s\n' "$lad_out" | grep -q 'bench_http.sh' || printf '%s\n' "$lad_out" | grep -q 'no tokenizer.json'; } \
  && { printf '%s\n' "$lad_out" | grep -q 'ctx_sweep.sh' || printf '%s\n' "$lad_out" | grep -q 'no tokenizer.json'; } \
  && { printf '%s\n' "$lad_out" | grep -q 'depth_probe.sh' || printf '%s\n' "$lad_out" | grep -q 'no tokenizer.json'; } \
  && ! printf '%s\n' "$lad_out" | grep -q -- '--bench' \
  && printf '%s\n' "$lad_out" | grep -q 'run_suite.sh' \
  && printf '%s\n' "$lad_out" | grep -q 'nothing written' \
  && { [ ! -d "$t/ladder-data/results" ] || [ -z "$(ls -A "$t/ladder-data/results" 2>/dev/null)" ]; }
then echo "ok   ladder: --dry-run names all six rungs (load, probes, speed, window, depth probe, task) and writes nothing"
else echo "FAIL ladder: --dry-run output missing a rung or wrote something"; printf '%s\n' "$lad_out"; fail=1
fi
lad_model_out=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/ladder-data2" bash "$here/harness/ladder.sh" "$t/no-row-model.gguf" --ctx 40000 --dry-run 2>&1)
if printf '%s\n' "$lad_model_out" | grep -q 'SKIPPED' && printf '%s\n' "$lad_model_out" | grep -q -- '--model .*--ctx 40000' \
  && ! printf '%s\n' "$lad_model_out" | grep -q 'bench_speed.sh'
then echo "ok   ladder: a bare GGUF with no registry row skips the speed rung (it needs a registry name) and still drives run_suite.sh --model for the task rung"
else echo "FAIL ladder: the no-row GGUF path did not skip the speed rung or did not drive run_suite.sh --model"; printf '%s\n' "$lad_model_out"; fail=1
fi
# a bare GGUF with no --extra flags must not pass --extra '' to run_suite.sh (its parser refuses an empty value)
if ! printf '%s\n' "$lad_model_out" | grep -q -- '--extra'
then echo "ok   ladder: a bare GGUF with no extra flags omits --extra rather than passing an empty one run_suite.sh refuses"
else echo "FAIL ladder: the no-extra bare-GGUF path still passes --extra ''"; printf '%s\n' "$lad_model_out" | grep -- '--extra'; fail=1
fi
# The row's instrument is the one the task rung recorded in its results file. The live suite.json
# is not read. A file that recorded none, or a missing file, leaves the label empty.
printf '%s\n' '{"instrument":"SUITE-1@1"}' > "$t/inst-recorded.json"
printf '%s\n' '{"stages":[]}' > "$t/inst-blank.json"
inst_fn=$(sed -n '/^ladder_recorded_instrument()/,/^}/p' "$here/harness/ladder.sh")
inst_got=$(bash -c "$inst_fn"$'\n''ladder_recorded_instrument "$1"' _ "$t/inst-recorded.json")
inst_blank=$(bash -c "$inst_fn"$'\n''ladder_recorded_instrument "$1"' _ "$t/inst-blank.json")
inst_missing=$(bash -c "$inst_fn"$'\n''ladder_recorded_instrument "$1"' _ "$t/inst-missing.json")
if grep -Fq 'INSTRUMENT=$(ladder_recorded_instrument "${SUITE_RESULTS_JSON:-}")' "$here/harness/ladder.sh" \
  && ! grep -q 'kit_version missing from suite.json' "$here/harness/ladder.sh" \
  && [ "$inst_got" = "SUITE-1@1" ] && [ -z "$inst_blank" ] && [ -z "$inst_missing" ]
then echo "ok   ladder: the instrument comes from the results file, and a file that recorded none is not labelled"
else echo "FAIL ladder: the instrument is not taken from the results file"; printf 'got=%s blank=%s missing=%s\n' "$inst_got" "$inst_blank" "$inst_missing"; fail=1
fi

# ── four surfaces: roles.py names bring, speed, and count; the ladder does not keep a second copy
if ! grep -q 'bench_speed.sh' "$here/harness/ladder.sh"
then echo "ok   ladder: ladder.sh does not name bench_speed.sh"
else echo "FAIL ladder: ladder.sh still contains bench_speed.sh"; fail=1
fi
role_names=$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from profiles import ENGINE_VALUES; print(" ".join(sorted(ENGINE_VALUES)))' "$here/harness")
role_ok=1
for eng in llama.cpp vllm sglang; do
  got=$(python3 "$here/harness/roles.py" speed "$eng"); rc=$?
  [ "$rc" = 0 ] && [ "$got" = "bench_http.sh" ] || role_ok=0
  got=$(python3 "$here/harness/roles.py" count "$eng"); rc=$?
  [ "$rc" = 0 ] && [ "$got" = unmeasured ] || role_ok=0
done
[ "$(python3 "$here/harness/roles.py" bring llama.cpp)" = start ] || role_ok=0
[ "$(python3 "$here/harness/roles.py" bring vllm)" = start ] || role_ok=0
[ "$(python3 "$here/harness/roles.py" bring sglang)" = start ] || role_ok=0
[ "$(python3 "$here/harness/roles.py" kit)" = run_suite.sh ] || role_ok=0
bring_other=$(python3 "$here/harness/roles.py" bring other 2>&1); bring_rc=$?
speed_other=$(python3 "$here/harness/roles.py" speed other 2>&1); speed_rc=$?
count_other=$(python3 "$here/harness/roles.py" count other 2>&1); count_rc=$?
names_ok=1
[ -n "$role_names" ] || names_ok=0
# shellcheck disable=SC2086  # admitted engine names are single tokens
for n in $role_names; do
  printf '%s\n' "$bring_other" | grep -F -q "$n" || names_ok=0
  printf '%s\n' "$speed_other" | grep -F -q "$n" || names_ok=0
  printf '%s\n' "$count_other" | grep -F -q "$n" || names_ok=0
done
tim_a=$(python3 "$here/harness/roles.py" timings attached); tim_a_rc=$?
tim_s=$(python3 "$here/harness/roles.py" timings started); tim_s_rc=$?
if [ "$role_ok" = 1 ] && [ "$names_ok" = 1 ] && [ "$bring_rc" != 0 ] && [ "$speed_rc" != 0 ] && [ "$count_rc" != 0 ] \
  && [ "$tim_a_rc" = 0 ] && [ "$tim_a" = "engine_record" ] \
  && ! printf '%s\n' "$tim_a" | grep -q '0' \
  && [ "$tim_s_rc" = 0 ] && [ "$tim_s" = "engine_record" ] && ! printf '%s\n' "$tim_s" | grep -q '0'
then echo "ok   roles: speed is bench_http.sh, bring is start or attach, count is unmeasured, timings name the existing sentence, and an unknown engine is refused with the admitted names"
else echo "FAIL roles: bring/speed/count/timings did not answer as specified (names: $role_names)"; printf '%s\n' "bring($bring_rc)=$bring_other" "speed($speed_rc)=$speed_other" "count($count_rc)=$count_other" "attached=$tim_a" "started=$tim_s"; fail=1
fi
python3 - "$t/four" <<'FOURPY'
import json, sys
from pathlib import Path
root = Path(sys.argv[1])

def row(model, engine, backend, source="https://example.com/fixture", ctx=32768, weight_class="9b"):
    return {
        "model": model, "source": source, "family": "qwen", "architecture": "dense",
        "quant": "Q4_K_M", "kv": "f16", "flash_attention": "off", "reasoning": "off",
        "extra": "", "capability_source": "none", "use_for": "four surfaces dry-run",
        "depth_probe_100k": "not run", "category": "dense", "weight_class": weight_class,
        "measured_on": "test", "card": "a770", "backend": backend, "mode": "display",
        "engine": engine, "ctx": ctx, "useful_ctx": 8000, "timeout_s": 1500,
        "vram_gib_after_load": 1, "ram_gb_extra": 0,
        "params_b": {"total": 9, "active": 9},
        "speed": {
            "decode_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
            "prefill_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
        },
        "capability": {}, "instrument": "seat: test",
    }

def dump(path, profiles):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "card": "a770", "mode": "display", "profiles": profiles}), encoding="utf-8")

dump(root / "both.json", {
    "llama-row": row("llama-dir", "llama.cpp", "vulkan"),
    "vllm-row": row("vllm-dir", "vllm", "vllm"),
    "wide-row": row("llama-dir", "llama.cpp", "vulkan", ctx=101024, weight_class="27b"),
    "cap100k-row": row("llama-dir", "llama.cpp", "vulkan", ctx=100000, weight_class="70b"),
})
dump(root / "weight.json", {
    "llama-row": row("weights.gguf", "llama.cpp", "vulkan"),
})
dump(root / "bare.json", {
    "llama-row": row("weights.gguf", "llama.cpp", "vulkan", source="hub-sentinel/should-not-print"),
})
_sg_row = row("sglang-model", "sglang", "sglang")
_sg_row["tool_parser"] = "qwen3_coder"
_sg_row["reasoning_parser"] = "qwen3"
dump(root / "sglang.json", {
    "sglang-row": _sg_row,
})
(root / "dir-models" / "llama-dir").mkdir(parents=True)
(root / "dir-models" / "vllm-dir").mkdir(parents=True)
(root / "dir-models" / "llama-dir" / "tokenizer.json").write_text("{}", encoding="utf-8")
(root / "dir-models" / "vllm-dir" / "tokenizer.json").write_text("{}", encoding="utf-8")
(root / "file-models").mkdir(parents=True)
(root / "file-models" / "weights.gguf").write_text("not a weight", encoding="utf-8")
(root / "file-models" / "tokenizer.json").write_text("{}", encoding="utf-8")
(root / "bare-models").mkdir(parents=True)
(root / "bare-models" / "weights.gguf").write_text("not a weight", encoding="utf-8")
(root / "sglang-models" / "sglang-model").mkdir(parents=True)
(root / "sglang-models" / "sglang-model" / "tokenizer.json").write_text("{}", encoding="utf-8")
FOURPY
four_rung3() { printf '%s\n' "$1" | awk 'BEGIN{p=0} /rung 3\/6/{p=1} /rung 4\/6/{exit} p'; }
four_dry() { # four_dry <registry> <models> <profile>
  # The parent shell sourced env.sh, which exports A770B_PROFILES. That list would win
  # over the temp file (profiles.py env only fills an unset or empty one), so the child must not inherit it.
  env -u A770B_ATTACHED -u A770B_PROFILES A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/four/dry-$$" \
    A770B_PROFILES_FILE="$1" A770B_MODELS="$2" \
    bash "$here/harness/ladder.sh" "$3" --dry-run 2>&1
}
for reg in both.json weight.json bare.json sglang.json; do
  if ! python3 "$here/harness/profiles.py" check --file "$t/four/$reg" >/dev/null
  then echo "FAIL roles: temp registry $reg is not valid"; python3 "$here/harness/profiles.py" check --file "$t/four/$reg" >&2; fail=1
  fi
done
four_speed_ok=1
for prof in llama-row vllm-row; do
  out=$(four_dry "$t/four/both.json" "$t/four/dir-models" "$prof")
  slice=$(four_rung3 "$out")
  printf '%s\n' "$slice" | grep -q 'bench_http.sh' || four_speed_ok=0
  printf '%s\n' "$slice" | grep -q 'stop' && four_speed_ok=0
  printf '%s\n' "$slice" | grep -E -q -- '--pp [^;]*\b8192\b' || four_speed_ok=0
  printf '%s\n' "$slice" | grep -E -q -- '--pp [^;]*\b32768\b' && four_speed_ok=0
  printf '%s\n' "$slice" | grep -E -q -- '--pp [^;]*\b65536\b' && four_speed_ok=0
  printf '%s\n' "$slice" | grep -E -q -- '--pp [^;]*\b100000\b' && four_speed_ok=0
  printf '%s\n' "$out" | grep -q 'bench_speed.sh' && four_speed_ok=0
  printf '%s\n' "$out" | grep -q -- '--bench' && four_speed_ok=0
done
out=$(four_dry "$t/four/weight.json" "$t/four/file-models" llama-row)
slice=$(four_rung3 "$out")
printf '%s\n' "$slice" | grep -q 'bench_http.sh' || four_speed_ok=0
printf '%s\n' "$slice" | grep -q 'stop' && four_speed_ok=0
printf '%s\n' "$slice" | grep -E -q -- '--pp [^;]*\b8192\b' || four_speed_ok=0
printf '%s\n' "$slice" | grep -E -q -- '--pp [^;]*\b32768\b' && four_speed_ok=0
printf '%s\n' "$slice" | grep -E -q -- '--pp [^;]*\b65536\b' && four_speed_ok=0
printf '%s\n' "$slice" | grep -E -q -- '--pp [^;]*\b100000\b' && four_speed_ok=0
printf '%s\n' "$out" | grep -q 'bench_speed.sh' && four_speed_ok=0
out_wide=$(four_dry "$t/four/both.json" "$t/four/dir-models" wide-row)
slice_wide=$(four_rung3 "$out_wide")
printf '%s\n' "$slice_wide" | grep -q 'bench_http.sh' || four_speed_ok=0
printf '%s\n' "$slice_wide" | grep -E -q -- '--pp [^;]*\b100000\b' || four_speed_ok=0
out_cap=$(four_dry "$t/four/both.json" "$t/four/dir-models" cap100k-row)
slice_cap=$(four_rung3 "$out_cap")
printf '%s\n' "$slice_cap" | grep -q 'bench_http.sh' || four_speed_ok=0
printf '%s\n' "$slice_cap" | grep -E -q -- '--pp [^;]*\b8192\b' || four_speed_ok=0
printf '%s\n' "$slice_cap" | grep -E -q -- '--pp [^;]*\b32768\b' || four_speed_ok=0
printf '%s\n' "$slice_cap" | grep -E -q -- '--pp [^;]*\b65536\b' || four_speed_ok=0
printf '%s\n' "$slice_cap" | grep -E -q -- '--pp [^;]*\b100000\b' && four_speed_ok=0
out=$(four_dry "$t/four/bare.json" "$t/four/bare-models" llama-row)
printf '%s\n' "$out" | grep -q 'no tokenizer.json or tokenizer_config.json' || four_speed_ok=0
printf '%s\n' "$out" | grep -q 'bench_speed.sh' && four_speed_ok=0
printf '%s\n' "$out" | grep -F -q 'hub-sentinel/should-not-print' && four_speed_ok=0
if [ "$four_speed_ok" = 1 ]
then echo "ok   ladder: a directory or a weight file with a tokenizer dry-runs speed as bench_http.sh, and a weight file without one is the tokenizer refusal"
else echo "FAIL ladder: speed dry-run was not bench_http.sh, named a stop, passed --bench, or missed the tokenizer refusal"; printf '%s\n' "$out" | head -20; fail=1
fi
sg=$(env -u A770B_ATTACHED -u A770B_PROFILES A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/four/sg-dry" \
  A770B_PROFILES_FILE="$t/four/sglang.json" A770B_MODELS="$t/four/sglang-models" \
  bash "$here/harness/ladder.sh" sglang-row --dry-run 2>&1)
if printf '%s\n' "$sg" | grep -q 'bring: start' \
  && printf '%s\n' "$sg" | grep -q 'serve_compose.sh start' \
  && ! printf '%s\n' "$sg" | grep -q 'bench_model.sh' \
  && printf '%s\n' "$sg" | grep -q 'bench_http.sh' \
  && ! printf '%s\n' "$sg" | grep -q 'this skill does not start SGLang' \
  && ! printf '%s\n' "$sg" | grep -q 'tok/s'
then echo "ok   ladder: an sglang dry-run names the start and bench_http.sh, not bench_model.sh"
else echo "FAIL ladder: sglang dry-run did not name the start"; printf '%s\n' "$sg"; fail=1
fi
lc=$(four_dry "$t/four/both.json" "$t/four/dir-models" llama-row)
vl=$(four_dry "$t/four/both.json" "$t/four/dir-models" vllm-row)
four_rung2() { printf '%s\n' "$1" | awk 'BEGIN{p=0} /rung 2\/6/{p=1} /rung 3\/6/{exit} p'; }
lc2=$(four_rung2 "$lc"); vl2=$(four_rung2 "$vl")
if printf '%s\n' "$lc2" | grep -q 'bench_http.sh' && ! printf '%s\n' "$lc2" | grep -q 'bench_model.sh' \
  && printf '%s\n' "$vl2" | grep -q 'bench_http.sh' && ! printf '%s\n' "$vl2" | grep -q 'bench_model.sh'
then echo "ok   ladder: a llama.cpp dry-run and a vllm dry-run name bench_http.sh on the initial speed rung, not bench_model.sh"
else echo "FAIL ladder: llama.cpp or vllm initial speed rung did not name bench_http.sh, or it named bench_model.sh"; printf '%s\n' "$lc2" "$vl2"; fail=1
fi
sga=$(env -u A770B_PROFILES A770B_ATTACHED=1 A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/four/sg-att" \
  A770B_PROFILES_FILE="$t/four/sglang.json" A770B_MODELS="$t/four/sglang-models" \
  bash "$here/harness/ladder.sh" sglang-row --dry-run 2>&1)
if printf '%s\n' "$sga" | grep -q 'bench_http.sh' \
  && ! printf '%s\n' "$sga" | grep -q 'rung 3/6: not run'
then echo "ok   ladder: an attached sglang dry-run names bench_http.sh on the speed rung"
else echo "FAIL ladder: attached sglang dry-run did not name bench_http.sh"; printf '%s\n' "$sga" | head -20; fail=1
fi
mkdir -p "$t/four/bin"
four_marker="$t/four/marker"
cat > "$t/four/bin/bench_http.sh" <<EOF
#!/bin/sh
printf '%s\n' "bench_http \$*" >> "$four_marker"
exit 0
EOF
cat > "$t/four/bin/docker" <<EOF
#!/bin/sh
printf '%s\n' "docker \$*" >> "$four_marker"
exit 0
EOF
cat > "$t/four/bin/uvx" <<EOF
#!/bin/sh
case "\$1" in --version) printf '%s\n' "uvx 0.13.5"; exit 0;; esac
printf '%s\n' "uvx \$*" >> "$four_marker"
exit 99
EOF
chmod +x "$t/four/bin/bench_http.sh" "$t/four/bin/docker" "$t/four/bin/uvx"
# A private mount hides the host env file so this is the missing-file refusal.
mkdir -p "$t/four/compose-mask"
cp -a "$here/compose/b70-sglang.yaml" "$here/compose/b70-sglang.env.example" "$t/four/compose-mask/"
sglive=$(env -u A770B_ATTACHED -u A770B_PROFILES A770B_PROJECT="$here" A770B_REFUSE="$t/four/missing-refuse" A770B_DATA="$t/four/sg-live" \
  A770B_PROFILES_FILE="$t/four/sglang.json" A770B_MODELS="$t/four/sglang-models" \
  A770B_DOCKER="$t/four/bin/docker" PATH="$t/four/bin:$PATH" \
  unshare --user --map-root-user --mount bash -c "mount --bind '$t/four/compose-mask' '$here/compose' && exec bash '$here/harness/ladder.sh' sglang-row" 2>&1); sglive_rc=$?
if [ "$sglive_rc" != 0 ] && [ ! -e "$four_marker" ] \
  && printf '%s\n' "$sglive" | grep -q 'b70-sglang.env.example' \
  && ! printf '%s\n' "$sglive" | grep -q 'bench_http.sh' \
  && ! printf '%s\n' "$sglive" | grep -q 'bench_model.sh' \
  && ! printf '%s\n' "$sglive" | grep -q 'this skill does not start SGLang'
then echo "ok   ladder: a live sglang rung with no env file refuses before bench_http.sh and any container command"
else echo "FAIL ladder: live sglang did not refuse before docker (rc=$sglive_rc marker=$( [ -e "$four_marker" ] && echo present || echo absent))"; printf '%s\n' "$sglive" | tail -25; fail=1
fi
bench_uvx_marker="$t/four/bench-uvx-called"
cat > "$t/four/bin/uvx" <<EOF
#!/bin/sh
case "\$1" in --version) printf '%s\n' "uvx 0.13.5"; exit 0;; esac
touch "$bench_uvx_marker"
exit 99
EOF
chmod +x "$t/four/bin/uvx"
bench_out=$(env -u A770B_PROFILES A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/four/bench-data" \
  A770B_PROFILES_FILE="$t/four/sglang.json" A770B_MODELS="$t/four/sglang-models" \
  PATH="$t/four/bin:$PATH" \
  bash "$here/skills/local-build/scripts/local-build.sh" bench sglang-row --pp 8192 --dry-run 2>&1); bench_rc=$?
if [ "$bench_rc" = 0 ] && ! [ -e "$bench_uvx_marker" ] \
  && printf '%s\n' "$bench_out" | grep -q 'uvx --from llama-benchy python .*bench_benchy.py' \
  && ! printf '%s\n' "$bench_out" | grep -q 'bench_model.sh'
then echo "ok   bench: local-build.sh bench --dry-run prints the llama-benchy line through bench_benchy.py and does not call uvx"
else echo "FAIL bench: dry-run did not print the wrapped llama-benchy line or it called uvx (rc=$bench_rc)"; printf '%s\n' "$bench_out"; fail=1
fi
bench_bad=$(env -u A770B_PROFILES A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/four/bench-bad" \
  A770B_PROFILES_FILE="$t/four/sglang.json" A770B_MODELS="$t/four/sglang-models" \
  bash "$here/skills/local-build/scripts/local-build.sh" bench sglang-row --nope 2>&1); bench_bad_rc=$?
bench_miss=$(env -u A770B_PROFILES A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/four/bench-miss" \
  A770B_PROFILES_FILE="$t/four/sglang.json" A770B_MODELS="$t/four/sglang-models" \
  bash "$here/skills/local-build/scripts/local-build.sh" bench nosuch 2>&1); bench_miss_rc=$?
serve_miss=$(env -u A770B_PROFILES A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/four/serve-miss" \
  A770B_PROFILES_FILE="$t/four/sglang.json" A770B_MODELS="$t/four/sglang-models" \
  bash "$here/skills/local-build/scripts/local-build.sh" serve nosuch 2>&1); serve_miss_rc=$?
if [ "$bench_bad_rc" = 2 ] && printf '%s\n' "$bench_bad" | grep -q 'unknown arg --nope' \
  && [ "$bench_miss_rc" = 2 ] && [ "$serve_miss_rc" = 2 ] \
  && [ "$bench_miss" = "$serve_miss" ] && ! [ -e "$bench_uvx_marker" ]
then echo "ok   bench: an unknown argument is refused, and a missing profile is refused the same way serve refuses one"
else echo "FAIL bench: unknown arg or missing profile was not refused like serve"; printf '%s\n' "bad($bench_bad_rc)=$bench_bad" "bench=$bench_miss" "serve=$serve_miss"; fail=1
fi

# ── run_suite.sh --model/--ctx (item 3): a GGUF with no registry row can still climb the task rung
rs_model_out=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/rs-model-data" bash "$here/harness/run_suite.sh" --model "$t/no-row-model.gguf" --ctx 8192 "$t/rs-model-seat" --dry-run 2>&1)
if printf '%s\n' "$rs_model_out" | grep -q "ephemeral profile 'candidate'" && printf '%s\n' "$rs_model_out" | grep -q -- '--profile candidate' \
  && printf '%s\n' "$rs_model_out" | grep -q 'nothing written'
then echo "ok   run_suite: --model/--ctx builds an ephemeral 'candidate' profile and drives every stage with it, with no registry row"
else echo "FAIL run_suite: --model/--ctx did not build the candidate profile as expected"; printf '%s\n' "$rs_model_out"; fail=1
fi
rs_model_live=$(A770B_CARD=a770 A770B_CARD_MODE=inference A770B_SERVED_BACKEND=sycl \
  A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/rs-model-live" \
  bash "$here/harness/run_suite.sh" --model "$t/no-row-model.gguf" --ctx 8192 "$t/rs-model-live-seat" --dry-run 2>&1)
rs_model_line=$(printf '%s\n' "$rs_model_live" | grep "ephemeral profile 'candidate'" || true)
if printf '%s\n' "$rs_model_line" | grep -q 'card a770' \
  && printf '%s\n' "$rs_model_line" | grep -q 'mode inference' \
  && printf '%s\n' "$rs_model_line" | grep -q 'backend sycl'
then echo "ok   run_suite: --model dry-run names card, mode and backend on the candidate line"
else echo "FAIL run_suite: --model dry-run did not name card, mode and backend on the candidate line"; printf '%s\n' "$rs_model_line"; fail=1
fi
rs_combo_out=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/rs-combo-data" bash "$here/harness/run_suite.sh" qwen35-9b-q4km-vulkan --model "$t/no-row-model.gguf" --ctx 8192 --dry-run 2>&1); rs_combo_rc=$?
if [ "$rs_combo_rc" = 2 ] && printf '%s\n' "$rs_combo_out" | grep -q 'mutually exclusive'
then echo "ok   run_suite: a registry profile name together with --model is refused (mutually exclusive)"
else echo "FAIL run_suite: the profile-name + --model combination was not refused (rc=$rs_combo_rc)"; printf '%s\n' "$rs_combo_out"; fail=1
fi
# I5 — a card with no registry (A770B_CARD=b70, no b70 file yet) is NOT an error: the two dry-run paths that need
# no profile still run, so a card can still climb its first row.
rs_noreg=$( ( _iso; unset A770B_CARD; export A770B_CARD=b70; A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/rs-noreg-data" bash "$here/harness/run_suite.sh" --model "$t/no-row-model.gguf" --ctx 8192 "$t/rs-noreg-seat" --dry-run ) 2>&1 )
if printf '%s\n' "$rs_noreg" | grep -q "ephemeral profile 'candidate'"
then echo "ok   I5: run_suite.sh --model --dry-run still runs for a card with no registry"
else echo "FAIL I5: run_suite.sh --model --dry-run did not run with no registry"; printf '%s\n' "$rs_noreg" | tail -10; fail=1
fi
rs_att=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/rs-att-data" bash "$here/harness/run_suite.sh" --base-url http://127.0.0.1:9/v1 --served-model-name my-served --ctx 8192 "$t/rs-att-seat" --dry-run 2>&1)
if printf '%s\n' "$rs_att" | grep -q "no weight file" && printf '%s\n' "$rs_att" | grep -q -- '--profile candidate --measure --base-url http://127.0.0.1:9/v1 --served-model-name my-served' \
  && ! printf '%s\n' "$rs_att" | grep -q '\.gguf'
then echo "ok   run_suite: --base-url/--served-model-name builds candidate with --ctx and forwards both flags, without a weight file"
else echo "FAIL run_suite: attach dry-run did not forward the flags or named a weight file"; printf '%s\n' "$rs_att" | head -20; fail=1
fi
rs_rev=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/rs-rev-data" bash "$here/harness/run_suite.sh" --base-url http://127.0.0.1:9/v1 --served-model-name my-served --ctx 8192 --reviewer other --dry-run 2>&1); rs_rev_rc=$?
if [ "$rs_rev_rc" = 2 ] && printf '%s\n' "$rs_rev" | grep -q 'cannot be used with --base-url'
then echo "ok   run_suite: --reviewer together with --base-url is refused"
else echo "FAIL run_suite: --reviewer with --base-url was not refused (rc=$rs_rev_rc)"; printf '%s\n' "$rs_rev" | tail -8; fail=1
fi
rs_both=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/rs-both-data" bash "$here/harness/run_suite.sh" --base-url http://127.0.0.1:9/v1 --served-model-name my-served --ctx 8192 --model "$t/no-row-model.gguf" --dry-run 2>&1); rs_both_rc=$?
if [ "$rs_both_rc" = 2 ] && printf '%s\n' "$rs_both" | grep -q 'does not take --model'
then echo "ok   run_suite: --base-url with --model is refused and no weight file is opened"
else echo "FAIL run_suite: --base-url with --model was not refused (rc=$rs_both_rc)"; printf '%s\n' "$rs_both" | tail -8; fail=1
fi
# an already-up server: /health is an empty 200, /v1/health is not. Attach must not call serve (that path dies on engine sglang).
cat > "$t/empty-health.py" <<'EHPY'
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        with open(os.environ["HIT"], "a", encoding="utf-8") as fh:
            fh.write(path + "\n")
        if path == "/health":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass

srv = HTTPServer(("127.0.0.1", 0), Handler)
print(srv.server_port, flush=True)
srv.serve_forever()
EHPY
: > "$t/health-hits"
HIT="$t/health-hits" python3 "$t/empty-health.py" > "$t/health-port" 2>/dev/null &
eh_pid=$!
for _ in $(seq 1 50); do [ -s "$t/health-port" ] && break; sleep 0.1; done
eh_port=$(cat "$t/health-port" 2>/dev/null)
att_seat="$t/attach-seat"
git init -q "$att_seat"
( cd "$att_seat" && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m init )
echo 'brief' > "$t/attach-brief.md"
att_data="$t/attach-data"
mkdir -p "$att_data/logs"
sentinel="$t/sentinel.evidence.json"
printf '%s\n' '{"sentinel":1}' > "$sentinel"
printf '%s\n' "$sentinel" > "$att_data/logs/serve-evidence.path"
att_out=$(A770B_DATA="$att_data" A770B_PROFILES=" candidate" A770B_CANDIDATE_MODEL=my-served A770B_CANDIDATE_CTX=4096 \
  A770B_CANDIDATE_ENGINE=sglang A770B_CANDIDATE_BACKEND=sglang A770B_CANDIDATE_TIMEOUT=30 \
  bash "$here/skills/local-build/scripts/local-build.sh" run "$att_seat" "$t/attach-brief.md" --profile candidate \
  --base-url "http://127.0.0.1:${eh_port}/v1" --served-model-name my-served 2>&1); att_rc=$?
if [ -n "$eh_port" ] && [ "$att_rc" = 3 ] && printf '%s\n' "$att_out" | grep -q "attached 127.0.0.1:${eh_port} model my-served" \
  && printf '%s\n' "$att_out" | grep -q 'no model server' && ! printf '%s\n' "$att_out" | grep -q 'does not start SGLang' \
  && ! printf '%s\n' "$att_out" | grep -q 'model not found' && grep -qx '/health' "$t/health-hits" \
  && ! grep -q '/v1/health' "$t/health-hits" \
  && [ ! -e "$att_data/logs/serve-evidence.path" ] && [ -f "$sentinel" ] \
  && ! printf '%s\n' "$att_out" | grep -q 'No such container'
then echo "ok   attach: run health-checks origin /health, does not call serve, drops the serve-evidence pointer, keeps the sentinel JSON, and stops before a model that is not up"
else echo "FAIL attach: run did not stay on the already-up server (rc=$att_rc port=$eh_port)"; printf '%s\n' "$att_out" | tail -20; echo "hits: $(cat "$t/health-hits" 2>/dev/null)"; fail=1
fi
kill "$eh_pid" 2>/dev/null; wait "$eh_pid" 2>/dev/null
A770B_ALIAS=my-served a770b_render_profile qwen35-9b-q4km-vulkan 4096 "$t/alias.jsonc" nokey >/dev/null 2>&1
if python3 - "$t/alias.jsonc" <<'PY'
import json, sys
t = open(sys.argv[1], encoding="utf-8").read()
d = json.loads("\n".join(l for l in t.splitlines() if not l.lstrip().startswith("//")))
models = d["provider"]["local-a770"]["models"]
ok = "my-served" in models and "local-builder" not in models
ok = ok and d["model"] == "local-a770/my-served" and d["small_model"] == "local-a770/my-served"
ok = ok and "local-builder" in d["agent"]
sys.exit(0 if ok else 1)
PY
then echo "ok   attach: the rendered profile sends the served model name and keeps the local-builder agent"
else echo "FAIL attach: the rendered profile did not send the served model name"; fail=1
fi
lad_noreg=$( ( _iso; unset A770B_CARD; export A770B_CARD=b70; A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$t/lad-noreg-data" bash "$here/harness/ladder.sh" "$t/no-row-model.gguf" --ctx 40000 --dry-run ) 2>&1 )
if printf '%s\n' "$lad_noreg" | grep -q 'rung 1/6'
then echo "ok   I5: ladder.sh <gguf> --dry-run still runs for a card with no registry"
else echo "FAIL I5: ladder.sh --dry-run did not run with no registry"; printf '%s\n' "$lad_noreg" | tail -10; fail=1
fi

# ── kit/REVIEW-rubric.md (item 4): asks for exactly what run_suite.sh's own parser accepts
if grep -qx 'maintainable: <0|3|5>' "$here/kit/REVIEW-rubric.md" && grep -qx 'usable: <0|3|5>' "$here/kit/REVIEW-rubric.md" \
  && grep -q 'EXACTLY two lines' "$here/kit/REVIEW-rubric.md" && grep -qi 'recorded as .null.' "$here/kit/REVIEW-rubric.md" \
  && ! grep -q 'must start with the model name' "$here/kit/REVIEW-rubric.md"
then echo "ok   rubric: kit/REVIEW-rubric.md asks for exactly the two lines run_suite.sh's parser accepts, and says anything else is null"
else echo "FAIL rubric: kit/REVIEW-rubric.md does not match run_suite.sh's parser"; fail=1
fi

# ── harness/suite_report.py (item 5): the contamination pair (public exercise result beside its hidden variant),
# read from a reference stage's own <label>.verify.md, per language — never leaked into --json (no field for it there)
cr="$t/contam"; mkdir -p "$cr/results"
cat > "$cr/results/ref-cpp-x.verify.md" <<'EOF'
hidden tests: test_bst_hidden.py
public: pass
hidden: fail
status: fail
verdict: FAIL (exit 1) — the exit code of the command is the verdict
reported: 5 passed, 1 failed in 0.42s (quoted from output the tests control; informational)
EOF
cat > "$cr/results/ref-py-legacy-fail.verify.md" <<'EOF'
hidden tests: test_py_hidden.py
verdict: FAIL (exit 1) — the exit code of the command is the verdict
reported: 5 passed, 1 failed in 0.42s (quoted from output the tests control; informational)
EOF
cat > "$cr/results/ref-js-legacy-pass.verify.md" <<'EOF'
hidden tests: test_js_hidden.py
verdict: PASS (exit 0) — the exit code of the command is the verdict
reported: 3 passed in 0.12s (quoted from output the tests control; informational)
EOF
cat > "$cr/results.json" <<JSON
{"instrument": "SUITE-1", "stages": [
  {"id": "ref-cpp-x", "language": "cpp", "label": "ref-cpp-x", "working": false},
  {"id": "ref-py-legacy-fail", "language": "python", "label": "ref-py-legacy-fail", "working": false},
  {"id": "ref-js-legacy-pass", "language": "js", "label": "ref-js-legacy-pass", "working": true}
]}
JSON
cr_out=$(A770B_DATA="$cr" python3 "$here/harness/suite_report.py" "$cr/results.json" 2>&1)
cr_json=$(A770B_DATA="$cr" python3 "$here/harness/suite_report.py" "$cr/results.json" --json 2>/dev/null)
if printf '%s\n' "$cr_out" | grep -q 'contamination (ref-cpp-x, cpp): public PASS · hidden FAIL' \
  && printf '%s\n' "$cr_out" | grep -q 'contamination (ref-py-legacy-fail, python): public UNKNOWN · hidden UNKNOWN' \
  && printf '%s\n' "$cr_out" | grep -q 'contamination (ref-js-legacy-pass, js): public PASS · hidden PASS' \
  && ! printf '%s' "$cr_json" | grep -q contamination
then echo "ok   suite_report: prints explicit phase pairs, keeps ambiguous legacy FAIL as UNKNOWN, infers PASS only on legacy PASS, never in --json"
else echo "FAIL suite_report: contamination pair not reported as expected"; printf '%s\n' "$cr_out"; echo "$cr_json"; fail=1
fi
# ── A770B_SERVE=compose: the container backend is wired behind the same serve() ────────────────────────────────
# A fake docker/curl/pgrep/nvtop stand in for the runtime; the checks are the argv, the start path, the host-side cap
# and pid, and doctor not demanding a host llama-server. Nothing here opens the card or runs a real container.
cb="$t/compose"; mkdir -p "$cb/bin" "$cb/models" "$cb/data"
printf 'dummy\n' > "$cb/models/Qwen3.5-9B-Q4_K_M.gguf"
cat > "$cb/bin/docker" <<'EOF'
#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path(os.environ["FAKE_DOCKER_LOG"])
state_path = log_path.with_suffix(".state.json")
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\n")

if state_path.exists():
    state = json.loads(state_path.read_text(encoding="utf-8"))
else:
    state = {"containers": []}

def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")

def containers_view():
    cs = list(state["containers"])
    if not cs and os.environ.get("FAKE_CONTAINER_UP") == "1":
        cs.append({
            "id": "a" * 64,
            "name": "a770-builder-llama-1",
            "project": "a770-builder",
            "service": "llama",
            "running": True,
            "pid": "4242",
            "labels": {
                "com.docker.compose.project": "a770-builder",
                "com.docker.compose.service": "llama",
            },
        })
    return cs

def match_cid(cid):
    for c in containers_view():
        if c["id"] == cid or c.get("name") == cid or (len(cid) >= 4 and c["id"].startswith(cid)):
            return c
    return None

if args[:2] == ["compose", "version"]:
    print("Docker Compose version v2.30.0")
    sys.exit(0)

if args[:2] == ["image", "inspect"]:
    print("sha256:" + "0" * 64)
    sys.exit(0)

if args and args[0] == "compose":
    project = "a770-builder"
    files = []
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--env-file" and i + 1 < len(args):
            i += 2
        elif a == "-p" and i + 1 < len(args):
            project = args[i + 1]; i += 2
        elif a == "-f" and i + 1 < len(args):
            files.append(args[i + 1]); i += 2
        else:
            break
    tail = args[i:]
    cmd = tail[0] if tail else ""
    if cmd == "down":
        state["containers"] = [c for c in state["containers"] if c.get("project") != project]
        save()
        sys.exit(0)
    if cmd == "up":
        lbls = {
            "com.docker.compose.project": project,
            "com.docker.compose.service": "llama",
            "com.docker.compose.project.config_files": ",".join(files),
        }
        for fp in files:
            try:
                doc = json.loads(Path(fp).read_text(encoding="utf-8"))
                ol = ((doc.get("services") or {}).get("llama") or {}).get("labels")
                if isinstance(ol, dict):
                    lbls.update(ol)
            except Exception:
                pass
        state["containers"] = [c for c in state["containers"] if c.get("project") != project]
        state["containers"].append({
            "id": "a" * 64,
            "name": f"{project}-llama-1",
            "project": project,
            "service": "llama",
            "running": True,
            "pid": "4242",
            "labels": lbls,
        })
        save()
        sys.exit(0)
    if cmd == "ps":
        show_all = "--all" in tail or "-a" in tail
        for c in containers_view():
            if c.get("project") == project and (show_all or c.get("running")):
                print(c["id"])
        sys.exit(0)
    sys.exit(0)

if args and args[0] == "ps":
    show_all = any(a == "--all" or (a.startswith("-") and not a.startswith("--") and "a" in a) for a in args[1:])
    no_trunc = "--no-trunc" in args[1:]
    want_labels = {}
    want_id = None
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--filter" and i + 1 < len(args):
            flt = args[i + 1]
            if flt.startswith("label="):
                k, v = flt[len("label="):].split("=", 1)
                want_labels[k] = v
            elif flt.startswith("id="):
                want_id = flt[len("id="):]
            i += 2
            continue
        i += 1
    for c in containers_view():
        if not show_all and not c.get("running"):
            continue
        clbls = c.get("labels") or {}
        if any(clbls.get(k) != v for k, v in want_labels.items()):
            continue
        if want_id is not None and not (c["id"] == want_id or c["id"].startswith(want_id)):
            continue
        print(c["id"] if no_trunc else c["id"][:12])
    sys.exit(0)

if args and args[0] == "inspect":
    fmt = ""
    cid = args[-1]
    if "-f" in args:
        idx = args.index("-f")
        if idx + 1 < len(args):
            fmt = args[idx + 1]
    elif "--format" in args:
        idx = args.index("--format")
        if idx + 1 < len(args):
            fmt = args[idx + 1]
    c = match_cid(cid)
    if c is None:
        print(f"Error: No such object: {cid}", file=sys.stderr)
        sys.exit(1)
    lbl_m = re.search(r'index \.Config\.Labels "([^"]+)"', fmt)
    if lbl_m:
        print((c.get("labels") or {}).get(lbl_m.group(1), ""))
    elif "{{.Id}}" in fmt:
        print(c["id"])
    elif "{{.Name}}" in fmt:
        print("/" + c.get("name", "a770-builder-llama-1"))
    elif "{{.State.Running}}" in fmt:
        print("true" if c.get("running") else "false")
    elif "{{.State.Pid}}" in fmt:
        print(c.get("pid", "0"))
    else:
        print("")
    sys.exit(0)

if args and args[0] == "logs":
    if os.environ.get("FAKE_DOCKER_LOGS_FAIL"):
        sys.exit(1)
    logf = os.environ.get("FAKE_DOCKER_CONTAINER_LOG", "")
    if logf and os.path.exists(logf):
        sys.stdout.write(Path(logf).read_text(encoding="utf-8", errors="ignore"))
    sys.exit(0)

if args and args[0] == "stop":
    c = match_cid(args[-1])
    if c is None:
        sys.exit(1)
    c["running"] = False
    save()
    sys.exit(0)

if args and args[0] == "rm":
    cid = args[-1]
    before = len(state["containers"])
    state["containers"] = [c for c in state["containers"] if not (c["id"] == cid or c["id"].startswith(cid))]
    save()
    sys.exit(0 if len(state["containers"]) < before else 1)

sys.exit(0)
EOF
chmod +x "$cb/bin/docker"
# C11-W2: logs every call (never the header VALUE, only curl's own argv — the key rides a process-substitution fd,
# so it is never a curl argument) and, for /metrics, prints a canned body (or fails, for the E4 check) instead of
# the default {"ok": true} every other endpoint this stub answers still gets
cat > "$cb/bin/curl" <<'EOF'
#!/usr/bin/env bash
[ -z "${FAKE_CURL_LOG:-}" ] || printf '%s\n' "$*" >> "$FAKE_CURL_LOG"
case "${!#}" in
  *"/metrics")
    [ -z "${FAKE_CURL_METRICS_FAIL:-}" ] || exit 1
    cat "${FAKE_CURL_METRICS_BODY:-/dev/null}"; exit 0;;
  *"/health")
    [ -z "${FAKE_CURL_HEALTH_FAIL:-}" ] || exit 1
    # the -w form (a serve wait): answer with the code, not a body
    for a in "$@"; do case "$a" in *%{http_code}*) echo 200; exit 0;; esac; done
    echo '{"ok": true}'; exit 0;;
  *) echo '{"ok": true}'; exit 0;;
esac
EOF
chmod +x "$cb/bin/curl"
printf '#!/usr/bin/env bash\nexit 0\n' > "$cb/bin/pgrep"; chmod +x "$cb/bin/pgrep"
printf '#!/usr/bin/env bash\necho \x27[{"device_name": "Intel Arc A770 DG2", "mem_total": 17179869184, "mem_used": 0, "mem_free": 17179869184}]\x27\n' > "$cb/bin/nvtop"; chmod +x "$cb/bin/nvtop"
cb_env(){ A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$cb/data" A770B_CARD_MODE=inference \
  A770B_SERVE=compose A770B_SERVED_BACKEND=vulkan A770B_MODELS="$cb/models" A770B_ALLOW_NO_NVTOP=1 A770B_MIN_AVAIL_MB=1 A770B_API_KEY_FILE="$cb/api.key" \
  A770B_GPU_MATCH=DG2 A770B_VRAM_CAP_GIB=15.3 \
  A770B_COMPOSE_FILE="$here/compose/a770-vulkan.yaml" A770B_COMPOSE_ENV_FILE="$cb/a770-vulkan.env" \
  A770B_LLAMA_IMAGE="ghcr.io/ggml-org/llama.cpp:full-vulkan" A770B_DRM_CARD=/dev/dri/card0 A770B_DRM_RENDER=/dev/dri/renderD128 \
  A770B_RENDER_GID=105 A770B_VIDEO_GID=39 \
  A770B_DOCKER=docker A770B_HOST=127.0.0.1 A770B_PORT=9 FAKE_DOCKER_LOG="$cb/docker.log" PATH="$cb/bin:$PATH" "$@"; }
cb_plan=$(cb_env bash "$here/harness/serve_compose.sh" plan Qwen3.5-9B-Q4_K_M.gguf 8192 2>&1)
if printf '%s\n' "$cb_plan" | grep -q '^entrypoint: /app/llama-server$' \
  && printf '%s\n' "$cb_plan" | grep -q '^argv: -m$' \
  && printf '%s\n' "$cb_plan" | grep -q '/models/Qwen3.5-9B-Q4_K_M.gguf' \
  && printf '%s\n' "$cb_plan" | grep -q -- '--api-key-file' \
  && printf '%s\n' "$cb_plan" | grep -q -- '--force-recreate' \
  && [ ! -f "$cb/docker.log" ]
then echo "ok   compose: serve_compose.sh plan is the server entrypoint with the /models path, the key file and --force-recreate, and touches no docker"
else echo "FAIL compose: serve_compose.sh plan is not as expected"; printf '%s\n' "$cb_plan" | head -40; fail=1
fi
cb_start=$(cb_env bash "$here/harness/serve_compose.sh" start Qwen3.5-9B-Q4_K_M.gguf 8192 2>&1)
if printf '%s\n' "$cb_start" | grep -q 'VRAM after load' && grep -q -- '--force-recreate' "$cb/docker.log" \
  && ! grep -q -- '--no-recreate' "$cb/docker.log" && [ "$(cat "$cb/data/logs/llamacpp-a770.pid")" = 4242 ]
then echo "ok   compose: start recreates (never --no-recreate), enforces the host cap and records the container's host pid"
else echo "FAIL compose: start did not recreate or did not record the host pid"; printf '%s\n' "$cb_start" | tail -20; cat "$cb/docker.log" 2>/dev/null; fail=1
fi
if python3 -c 'import json,sys; s=json.load(open(sys.argv[1]))["services"]["llama"]; assert s["entrypoint"]==["/app/llama-server"]; assert s["command"][0]=="-m"; assert "/app/llama-server" not in s["command"]' "$cb/data/logs/compose-argv.override.json" 2>/dev/null
then echo "ok   compose: the runtime override carries the server entrypoint and the profile argv (binary once), not a baked model"
else echo "FAIL compose: the override is not the expected JSON"; cat "$cb/data/logs/compose-argv.override.json" 2>/dev/null; fail=1
fi
# the row's backend selects the container envelope: a sycl row must be served on the SYCL image, never the default
# vulkan file (which would answer /health and write backend=sycl to the sidecar — a silent wrong-backend serve)
printf 'dummy\n' > "$cb/models/Qwen3.8-27B-GSQ-RCO-IQ3_S.gguf"
: > "$cb/docker.log"
cb_sycl=$( _iso; cb_env bash "$here/skills/local-build/scripts/local-build.sh" serve qwen38-27b-iq3s-sycl 2>&1 )
if grep -q 'a770-sycl.yaml' "$cb/docker.log" && ! grep -q 'a770-vulkan.yaml' "$cb/docker.log"
then echo "ok   compose: a sycl row selects the SYCL envelope from its backend, not the default vulkan file"
else echo "FAIL compose: a sycl row did not select the SYCL envelope"; printf '%s\n' "$cb_sycl" | tail -20; cat "$cb/docker.log" 2>/dev/null; fail=1
fi
: > "$cb/docker.log"
rm -f "$cb/docker.state.json" "$cb/data/logs/live-backend.json" "$cb/data/logs/llamacpp-a770.pid"   # a cold start, not a reload from the sycl row above
cb_vk=$( _iso; cb_env bash "$here/skills/local-build/scripts/local-build.sh" serve qwen35-9b-q4km-vulkan 2>&1 )
if grep -q 'a770-vulkan.yaml' "$cb/docker.log" && ! grep -q 'a770-sycl.yaml' "$cb/docker.log"
then echo "ok   compose: a vulkan row selects the vulkan envelope from its backend"
else echo "FAIL compose: a vulkan row did not select the vulkan envelope"; printf '%s\n' "$cb_vk" | tail -20; cat "$cb/docker.log" 2>/dev/null; fail=1
fi
# a container that is already this project's, with no pidfile, is refused. The sidecar stays. stop is not called.
rm -f "$cb/data/logs/llamacpp-a770.pid"
python3 "$here/harness/live_backend.py" write --path "$cb/data/logs/live-backend.json" \
  --card a770 --backend vulkan --mode inference --model Qwen3.5-9B-Q4_K_M.gguf \
  --profile qwen35-9b-q4km-vulkan --pid 1
: > "$cb/docker.log"
cb_miss=$( _iso; FAKE_CONTAINER_UP=1 cb_env bash "$here/skills/local-build/scripts/local-build.sh" serve qwen35-9b-q4km-vulkan 2>&1 ); cb_miss_rc=$?
if [ "$cb_miss_rc" != 0 ] && printf '%s\n' "$cb_miss" | grep -q 'serve refused: the container is running and the pidfile is missing' \
  && [ -f "$cb/data/logs/live-backend.json" ] && ! grep -q ' down' "$cb/docker.log" && ! grep -q ' stop' "$cb/docker.log"
then echo "ok   serve: a running container with no pidfile is refused, the sidecar stays, and stop is not called"
else echo "FAIL serve: a running container with no pidfile was not refused cleanly (rc=$cb_miss_rc)"; printf '%s\n' "$cb_miss" | tail -20; cat "$cb/docker.log" 2>/dev/null; fail=1
fi
# the same backend and model, and /health does not answer: refuse by host and port. Do not stop.
sleep 120 & cb_hp=$!
python3 "$here/harness/live_backend.py" write --path "$cb/data/logs/live-backend.json" \
  --card a770 --backend vulkan --mode inference --model Qwen3.5-9B-Q4_K_M.gguf \
  --profile qwen35-9b-q4km-vulkan --pid "$cb_hp"
printf '%s\n' "$cb_hp" > "$cb/data/logs/llamacpp-a770.pid"
: > "$cb/docker.log"
cb_health=$( _iso; A770B_HOST=127.0.0.1 A770B_PORT=9 FAKE_CURL_HEALTH_FAIL=1 cb_env bash "$here/skills/local-build/scripts/local-build.sh" serve qwen35-9b-q4km-vulkan 2>&1 ); cb_health_rc=$?
kill "$cb_hp" 2>/dev/null || true
wait "$cb_hp" 2>/dev/null || true
if [ "$cb_health_rc" != 0 ] && printf '%s\n' "$cb_health" | grep -q 'serve refused: 127.0.0.1:9 did not answer /health' \
  && [ -f "$cb/data/logs/live-backend.json" ] && ! grep -q ' down' "$cb/docker.log" && ! grep -q ' stop' "$cb/docker.log"
then echo "ok   serve: a matching server that does not answer /health is refused by host and port, and stop is not called"
else echo "FAIL serve: a matching server with no /health was not refused cleanly (rc=$cb_health_rc)"; printf '%s\n' "$cb_health" | tail -20; cat "$cb/docker.log" 2>/dev/null; fail=1
fi
rm -f "$cb/docker.state.json" "$cb/data/logs/live-backend.json" "$cb/data/logs/llamacpp-a770.pid"
# the host serve path was removed: A770B_SERVE=host is refused, never served
cb_host=$( _iso; A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$cb/data" A770B_CARD_MODE=inference \
  A770B_MODELS="$cb/models" A770B_ALLOW_NO_NVTOP=1 A770B_SERVE=host \
  bash "$here/skills/local-build/scripts/local-build.sh" serve qwen38-27b-iq3s-sycl 2>&1 )
if printf '%s' "$cb_host" | grep -q "A770B_SERVE must be compose"; then
  echo "ok   compose: the host serve path is refused — serving is container-only"
else echo "FAIL compose: the host serve path was not refused"; printf '%s\n' "$cb_host" | tail -5; fail=1
fi
# an unknown backend must be refused, never defaulted onto the Vulkan envelope.
# This row names engine llama.cpp, so the resolver refuses the mismatch before the envelope's own line.
cb_unk=$( _iso; A770B_QWEN38_27B_IQ3S_SYCL_BACKEND=cuda cb_env bash "$here/skills/local-build/scripts/local-build.sh" serve qwen38-27b-iq3s-sycl 2>&1 )
if printf '%s' "$cb_unk" | grep -q "engine llama.cpp does not match backend cuda"; then
  echo "ok   compose: an unknown backend is refused, not defaulted"
else echo "FAIL compose: an unknown backend was not refused"; printf '%s\n' "$cb_unk" | tail -5; fail=1
fi
cb_doc=$(A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$cb/data2" A770B_CARD_MODE=inference \
  A770B_SERVE=compose A770B_ALLOW_NO_NVTOP=1 A770B_DOCKER=docker A770B_COMPOSE_FILE="$here/compose/a770-vulkan.yaml" \
  FAKE_DOCKER_LOG="$cb/docker.log" PATH="$cb/bin:$PATH" bash "$here/skills/local-build/scripts/local-build.sh" doctor 2>&1)
if printf '%s\n' "$cb_doc" | grep -q 'ok   docker compose' && ! printf '%s\n' "$cb_doc" | grep -q 'MISSING llama-server'
then echo "ok   compose: doctor requires the container runtime and does not require a host llama-server"
else echo "FAIL compose: doctor in compose mode is not as expected"; printf '%s\n' "$cb_doc" | head -30; fail=1
fi
# the image must be pinned by digest: a floating tag is a warning, never a hard failure (the plan pins after the
# first pull), and a digest silences it. doctor reads the effective value — the environment wins over the gitignored
# env file, which is the path a host actually sets.
cb_doctor(){ A770B_PROJECT="$here" A770B_REFUSE=/nonexistent A770B_DATA="$cb/data" A770B_CARD_MODE=inference \
  A770B_SERVE=compose A770B_MODELS="$cb/models" A770B_ALLOW_NO_NVTOP=1 A770B_API_KEY_FILE="$cb/api.key" \
  A770B_COMPOSE_FILE="$here/compose/a770-vulkan.yaml" A770B_COMPOSE_ENV_FILE="$cb/a770-vulkan.env" \
  A770B_LLAMA_IMAGE="${CB_IMAGE:-}" \
  A770B_DRM_CARD=/dev/dri/card0 A770B_DRM_RENDER=/dev/dri/renderD128 A770B_RENDER_GID=105 A770B_VIDEO_GID=39 \
  A770B_DOCKER=docker FAKE_DOCKER_LOG="$cb/docker.log" PATH="$cb/bin:$PATH" \
  bash "$here/skills/local-build/scripts/local-build.sh" doctor 2>&1; }
printf 'A770B_LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp:full-vulkan\n' > "$cb/a770-vulkan.env"
cb_doc_tag=$(cb_doctor)
printf 'A770B_LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp@sha256:0000000000000000000000000000000000000000000000000000000000000000\n' > "$cb/a770-vulkan.env"
cb_doc_pin=$(cb_doctor)
cb_doc_env=$(CB_IMAGE=ghcr.io/ggml-org/llama.cpp:full-vulkan cb_doctor)
rm -f "$cb/a770-vulkan.env"
# the warning is not a hard failure: the tag adds no MISSING over the same run with a digest
cb_tag_missing=$(printf '%s\n' "$cb_doc_tag" | grep -c '^MISSING ')
cb_pin_missing=$(printf '%s\n' "$cb_doc_pin" | grep -c '^MISSING ')
if printf '%s\n' "$cb_doc_tag" | grep -q '^WARN image:' \
  && printf '%s\n' "$cb_doc_tag" | grep -q 'floating tag' \
  && [ "$cb_tag_missing" = "$cb_pin_missing" ] \
  && ! printf '%s\n' "$cb_doc_pin" | grep -q '^WARN image:' \
  && printf '%s\n' "$cb_doc_env" | grep -q '^WARN image:'
then echo "ok   compose: doctor warns (not fails) on a floating image tag, is silent on a digest, and the environment wins over the env file"
else echo "FAIL compose: doctor's image-pin warning is not as expected"; printf 'tag:\n%s\npin:\n%s\nenv:\n%s\n' "$cb_doc_tag" "$cb_doc_pin" "$cb_doc_env" | grep -iE 'image|doctor'; fail=1
fi
if grep -q 'entrypoint: \["/app/llama-server"\]' "$here/compose/a770-vulkan.yaml" \
  && grep -q '127.0.0.1:${A770B_PORT}:8080' "$here/compose/a770-vulkan.yaml" \
  && ! grep -qE '\$\{A770B_(MODEL|CTX)\}' "$here/compose/a770-vulkan.yaml"
then echo "ok   compose: the tracked envelope sets the server entrypoint, binds loopback and bakes no model or ctx"
else echo "FAIL compose: the tracked envelope is not as expected"; fail=1
fi
if grep -q -- '-fa on' "$here/harness/serve_compose.sh" \
  && grep -q -- '--load-mode none' "$here/harness/serve_compose.sh" \
  && grep -Fq -- '--load-mode|--load-mode=*|-lm|-lm=*' "$here/harness/serve_compose.sh" \
  && ! grep -qE -- '^[^#]*--no-mmap' "$here/harness/serve_compose.sh"
then echo "ok   serve: the container serve passes -fa on, defaults to --load-mode none when not overridden, and has dropped --no-mmap"
else echo "FAIL serve: the container serve does not pass -fa on, does not default --load-mode none only when unset, or still contains --no-mmap"; fail=1
fi
# ── C11-W2: engine evidence on a successful serve, and the stage-counter snapshot/diff around a run's dispatch ──
LOCAL_BUILD_SCRIPT="$here/skills/local-build/scripts/local-build.sh"
# a successful serve writes engine evidence from the container's own log and records its path
cp "$here/tests/fixtures/engine/llamacpp-sycl-lv4.log" "$cb/container.log"
: > "$cb/docker.log"
rm -f "$cb/docker.state.json" "$cb/data/logs/live-backend.json" "$cb/data/logs/llamacpp-a770.pid" "$cb/data/logs/serve-evidence.path"
cb_ev=$( _iso; FAKE_DOCKER_CONTAINER_LOG="$cb/container.log" cb_env bash "$LOCAL_BUILD_SCRIPT" serve qwen35-9b-q4km-vulkan 2>&1 )
evpath=$(cat "$cb/data/logs/serve-evidence.path" 2>/dev/null || true)
if [ -n "$evpath" ] && [ -f "$evpath" ] \
  && grep -q '"engine": "llama.cpp"' "$evpath" && grep -q '"host_buffers_mib": 1113.61' "$evpath"
then echo "ok   compose: a successful serve writes engine evidence from the container log and records its path"
else echo "FAIL compose: serve did not write evidence as expected"; printf '%s\n' "$cb_ev" | tail -10; echo "evpath=$evpath"; fail=1
fi
# a docker-logs failure must warn, never fail the serve (E4): still up, no evidence file, no path file
: > "$cb/docker.log"
rm -f "$cb/docker.state.json" "$cb/data/logs/live-backend.json" "$cb/data/logs/llamacpp-a770.pid" "$cb/data/logs/serve-evidence.path"
before_n=$(find "$cb/data/results" -name 'serve-*.evidence.json' 2>/dev/null | wc -l)
cb_ev_fail=$( _iso; FAKE_DOCKER_LOGS_FAIL=1 cb_env bash "$LOCAL_BUILD_SCRIPT" serve qwen35-9b-q4km-vulkan 2>&1 )
after_n=$(find "$cb/data/results" -name 'serve-*.evidence.json' 2>/dev/null | wc -l)
if printf '%s\n' "$cb_ev_fail" | grep -q 'serving' && printf '%s\n' "$cb_ev_fail" | grep -q 'could not write serve evidence' \
  && [ "$after_n" = "$before_n" ] && [ ! -f "$cb/data/logs/serve-evidence.path" ]
then echo "ok   compose: a serve still succeeds and only warns when the container log cannot be read for evidence (E4)"
else echo "FAIL compose: a serve did not tolerate a failed evidence write"; printf '%s\n' "$cb_ev_fail" | tail -10; fail=1
fi
# the stage-counter snapshot (harness/local-build.sh run, around the dispatch): /metrics before and after, diffed
evd="$cb/data"; mkdir -p "$evd/results"
printf 'llamacpp:prompt_tokens_total 100\nllamacpp:tokens_predicted_total 50\nllamacpp:prompt_seconds_total 2.0\nllamacpp:tokens_predicted_seconds_total 5.0\nllamacpp:n_decode_total 1\n' > "$cb/metrics-before-body.prom"
printf 'llamacpp:prompt_tokens_total 300\nllamacpp:tokens_predicted_total 150\nllamacpp:prompt_seconds_total 4.0\nllamacpp:tokens_predicted_seconds_total 10.0\nllamacpp:n_decode_total 3\n' > "$cb/metrics-after-body.prom"
: > "$cb/curl.log"
# source local-build.sh's function definitions directly (safe to source: CLI dispatch is guarded)
( _iso; FAKE_CURL_LOG="$cb/curl.log" FAKE_CURL_METRICS_BODY="$cb/metrics-before-body.prom" cb_env bash -c \
  '. "$1"; _metrics_snapshot "$2"' \
  _ "$LOCAL_BUILD_SCRIPT" "$evd/results/ev-label.metrics-before.prom" ) >/dev/null 2>&1
( _iso; FAKE_CURL_LOG="$cb/curl.log" FAKE_CURL_METRICS_BODY="$cb/metrics-after-body.prom" cb_env bash -c \
  '. "$1"; _metrics_snapshot "$2"' \
  _ "$LOCAL_BUILD_SCRIPT" "$evd/results/ev-label.metrics-after.prom" ) >/dev/null 2>&1
# serve() exports the resolved engine before this diff. An empty engine skips the write.
( _iso; A770B_SERVED_ENGINE=llama.cpp cb_env bash -c '. "$1"; _stage_counters "$2"' \
  _ "$LOCAL_BUILD_SCRIPT" "ev-label" ) >/dev/null 2>&1
apikey=$(cat "$cb/api.key" 2>/dev/null || true)
if [ -f "$evd/results/ev-label.metrics-before.prom" ] && [ -f "$evd/results/ev-label.metrics-after.prom" ] \
  && [ -f "$evd/results/ev-label.counters.json" ] \
  && grep -q '"decode_calls": 2' "$evd/results/ev-label.counters.json" && grep -q '"requests": null' "$evd/results/ev-label.counters.json" \
  && grep -q '"prompt_tokens": 200' "$evd/results/ev-label.counters.json" \
  && { [ -z "$apikey" ] || { ! grep -qF "$apikey" "$cb/curl.log" \
       && ! grep -qF "$apikey" "$evd/results/ev-label.metrics-before.prom" \
       && ! grep -qF "$apikey" "$evd/results/ev-label.metrics-after.prom" \
       && ! grep -qF "$apikey" "$evd/results/ev-label.counters.json"; }; }
then echo "ok   compose: a run's /metrics before/after snapshot diffs into <label>.counters.json, the api key never in a written file or curl's own argv"
else echo "FAIL compose: the stage-counter snapshot/diff did not behave as expected"; cat "$evd/results/ev-label.counters.json" 2>/dev/null; fail=1
fi
cp -- "$evd/results/ev-label.metrics-before.prom" "$evd/results/ev-attached.metrics-before.prom"
cp -- "$evd/results/ev-label.metrics-after.prom" "$evd/results/ev-attached.metrics-after.prom"
rm -f -- "$evd/results/ev-attached.counters.json"
( _iso; A770B_ATTACHED=1 A770B_SERVED_ENGINE=sglang cb_env bash -c '. "$1"; _stage_counters "$2"' \
  _ "$LOCAL_BUILD_SCRIPT" "ev-attached" ) >/dev/null 2>&1
if [ ! -f "$evd/results/ev-attached.counters.json" ]
then echo "ok   compose: an attached run does not record the server's /metrics as this run's count"
else echo "FAIL compose: an attached run wrote counters.json"; fail=1
fi
attach_fn=$(awk '/^_attach_running_server\(\)/,/^}/' "$LOCAL_BUILD_SCRIPT")
curl_fn=$(awk '/^a770b_curl\(\)/,/^}/' "$here/harness/env.sh")
if printf '%s\n' "$attach_fn" | grep -q 'Authorization: Bearer' \
  || ! printf '%s\n' "$attach_fn" | grep -q 'a770b_curl' \
  || ! printf '%s\n' "$curl_fn" | grep -q -- '-H @<(printf' \
  || ! printf '%s\n' "$curl_fn" | grep -q 'a770b_api_key'
then echo "FAIL attach: the models request puts the API key on the command line"
else echo "ok   attach: the models request passes the API key through a header file"
fi
# a failed /metrics snapshot writes nothing and warns (E4); the run is not the one that fails here
rm -f "$evd/results/ev-label2.metrics-before.prom"
snap_fail=$( _iso; FAKE_CURL_METRICS_FAIL=1 cb_env bash -c \
  '. "$1"; _metrics_snapshot "$2"' \
  _ "$LOCAL_BUILD_SCRIPT" "$evd/results/ev-label2.metrics-before.prom" 2>&1 )
if [ ! -f "$evd/results/ev-label2.metrics-before.prom" ] && printf '%s\n' "$snap_fail" | grep -q 'could not snapshot /metrics'
then echo "ok   compose: a failed /metrics snapshot writes nothing and warns (E4)"
else echo "FAIL compose: a failed /metrics snapshot did not warn cleanly"; printf '%s\n' "$snap_fail"; fail=1
fi
# step 5: emit_stage with a counters file and an empty log parse yields requests from counters and counts_source "metrics"
stg_out="$cb/stage-step5.ndjson"
(
  export RESULTS_NDJSON="$stg_out"
  counters_sample='{"engine":"llama.cpp","restarted":false,"prompt_tokens":200,"generation_tokens":100,"requests":2,"finished_requests":2}'
  eval "$(awk '/^emit_stage\(\)\{/{p=1} p{print} p && /^PY$/{py=1} py && /^}$/{exit}' "$here/harness/run_suite.sh")"
  emit_stage "s-test" "python" "lbl" "true" "0" "10" "100" "true" "null" "5" "" "" "" "[]" "true" "[]" "pass" "$counters_sample" "$cb/serve.evidence.json"
)
stg_rec=$(cat "$stg_out" 2>/dev/null || true); rm -f "$stg_out"
if [ -n "$stg_rec" ] && python3 -c '
import json, sys
d = json.loads(sys.argv[1])
assert d["requests"] == 2, d
assert d["prompt_tokens"] == 200, d
assert d["gen_tokens"] == 100, d
assert d["counts_source"] == "metrics", d
assert d["counters"]["engine"] == "llama.cpp", d
assert d["serve_evidence"].endswith("serve.evidence.json"), d
' "$stg_rec" 2>/dev/null
then echo "ok   suite: emit_stage with counters and an empty log parse yields requests from counters and counts_source 'metrics'"
else echo "FAIL suite: emit_stage with counters and empty log parse did not behave as expected: $stg_rec"; fail=1
fi
if ! grep -q 'budget gate or VRAM cap refused' "$here/skills/local-build/scripts/local-build.sh" \
  && grep -q 'see the error above' "$here/skills/local-build/scripts/local-build.sh"
then echo "ok   skill: local-build.sh has dropped the old cause-claiming wording"
else echo "FAIL skill: local-build.sh's failure wording is not the hedged replacement (old claim present, or 'see the error above' missing)"; fail=1
fi
# _serve_start does not wait. The already-up check calls "$SERVE" health. That check has no body
# grep and no vllm|sglang pattern. The update check's curl -fsS is a different request and stays.
lb_sh="$here/skills/local-build/scripts/local-build.sh"
lb_start=$(sed -n '/^_serve_start(){/,/^}$/p' "$lb_sh")
lb_up=$(awk '
  /\$live_backend" = "\$req_backend/ {p=1}
  p {print}
  p && /did not answer \/health/ {exit}
' "$lb_sh")
lb_body_grep="grep -q '\"ok\"'"
if ! printf '%s\n' "$lb_start" | grep -q '/health' \
  && ! printf '%s\n' "$lb_start" | grep -q 'engine_record.py' \
  && ! printf '%s\n' "$lb_start" | grep -q 'seq ' \
  && printf '%s\n' "$lb_up" | grep -qF '"$SERVE" health' \
  && ! printf '%s\n' "$lb_up" | grep -qF "$lb_body_grep" \
  && ! printf '%s\n' "$lb_up" | grep -qF 'vllm|sglang' \
  && grep -qF 'curl -fsS' "$lb_sh"
then echo "ok   skill: _serve_start does not run a health loop, the already-up check calls \"\$SERVE\" health with no body grep and no vllm|sglang pattern, and the update check's curl -fsS is still there"
else echo "FAIL skill: _serve_start still waits, or the already-up check does not call \"\$SERVE\" health, or that check has a body grep or a vllm|sglang pattern, or the update check lost its curl -fsS"; printf '%s\n' "$lb_start"; printf '%s\n' "$lb_up"; fail=1
fi

# the skill copy finds its own checkout: with A770B_PROJECT unset and no builder.env, a copy that sits inside a
# checkout resolves to that checkout (so running a branch's script tests the branch); an installed copy, which is
# not inside a checkout, still falls back to builder.env and the default.
sl_out=$(cd / && env -u A770B_PROJECT XDG_CONFIG_HOME="$t/xdg" bash "$here/skills/local-build/scripts/local-build.sh" version 2>&1)
if printf '%s\n' "$sl_out" | grep -q "$here"; then echo "ok   skill: a copy inside a checkout resolves A770B_PROJECT to its own checkout"
else echo "FAIL skill: self-location did not resolve to $here"; printf '%s\n' "$sl_out"; fail=1
fi

# Applied measurement flags are spelled only in the contract module. SGLang and Strata apply none.
pc_hits=$(python3 - "$here/harness" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import profiling_contract as pc
for hit in pc.spellings_outside_contract(sys.argv[1]):
    print(hit)
if pc.TABLE["sglang"]["flags"] or pc.TABLE["strata"]["flags"]:
    print("sglang or strata applies a flag")
if pc.TABLE["sglang"]["status"] != "deferred":
    print("sglang status is not deferred")
PY
)
if [ -z "$pc_hits" ]; then
  echo "ok   contract: applied flags are spelled only in the contract, and sglang and strata apply none"
else
  echo "FAIL contract: applied flags leaked or a deferred engine applies one"; printf '%s\n' "$pc_hits"; fail=1
fi

# qualify moves with the header, the case, the single usage line, the skill index, the
# profiling page, and the snippet call. A second usage line is a miss.
q_ok=1
sed -n '1,16p' "$lb_sh" | grep -q 'qualify' || q_ok=0
grep -q '^  qualify)' "$lb_sh" || q_ok=0
usage_n=$(grep -c 'usage: local-build.sh' "$lb_sh" || true)
grep 'usage: local-build.sh' "$lb_sh" | grep -q 'qualify start' || q_ok=0
[ "$usage_n" = 1 ] || q_ok=0
grep -q 'qualify start' "$here/skills/local-build/SKILL.md" || q_ok=0
grep -q '^## Profiling with `qualify`' "$here/docs/src/profiling.md" || q_ok=0
grep -q 'local-build.sh qualify start' "$here/docs/src/profiling.md" || q_ok=0
grep -q 'qualify start' "$here/skills/local-build/CONSTITUTION_SNIPPET.md" || q_ok=0
if [ "$q_ok" = 1 ]; then
  echo "ok   qualify: the subcommand is in the header, the case, the one usage line, the skill, the profiling page, and the snippet"
else
  echo "FAIL qualify: the subcommand is not wired in every place a new command moves"; fail=1
fi

# the run is over: every shipped registry file must be the bytes the run started with, and the directory listing
# must be the same, including a dot-prefixed leftover. A difference means a check published into the seat's registry.
ship_registry_manifest_end=$(registry_manifest)
if [ -n "$ship_registry_manifest" ] && [ "$ship_registry_manifest" = "$ship_registry_manifest_end" ]
then echo "ok   registry: every file under config/registry/ is byte for byte what the run started with"
else echo "FAIL registry: config/registry/ is not what the run started with"; printf 'start:\n%s\nend:\n%s\n' "$ship_registry_manifest" "$ship_registry_manifest_end"; fail=1
fi

rm -rf "$t" "$A770B_DATA"
if [ "$fail" = 0 ]; then echo "selftest: all passed"; fi
exit "$fail"
