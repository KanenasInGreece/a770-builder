#!/usr/bin/env bash
# measure_overhead.sh — how many prompt tokens does opencode's FIRST request cost on this repo, per configuration?
# Reads the llama-server log's prompt eval line for the request. Server must be up (local-build.sh serve <card>).
# A770B_OVERHEAD_TIMEOUT (seconds) bounds each request only when set.
# TESTING ONLY: opencode runs unconfined here with the rendered profile, on the seat, to measure the request — not to build.
. "$(dirname "$0")/env.sh"; . "$(dirname "$0")/guard.sh"
set -uo pipefail
check_limit_vars A770B_OVERHEAD_TIMEOUT || exit 2
# A run does not download OpenCode. Refuse before the seat is touched.
a770b_require_opencode_v1 || exit 2
WT=$(guard_worktree "$A770B_SEAT") || exit 2
guard_seat_config "$WT"
unset OPENCODE_PERMISSION OPENCODE_CONFIG_CONTENT OPENCODE_CONFIG_DIR   # unconfined: these would override the profile
LOG=$A770B_DATA/logs/llamacpp-a770.log
CFG=$A770B_DATA/logs/opencode.overhead.jsonc; a770b_render_profile gemma4-8b-e4b-q4km-vulkan "$A770B_GEMMA4_8B_E4B_Q4KM_VULKAN_CTX" "$CFG" || exit 2
export OPENCODE_CONFIG=$CFG
export OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1
OC_RUN="$(a770b_opencode_bin)/opencode"
run(){ label="$1"; shift; n0=$(grep -c 'prompt eval time' "$LOG"); t0=$(date +%s)
  ( cd "$WT" && timeout "${A770B_OVERHEAD_TIMEOUT:-0}" "$OC_RUN" run --dir "$WT" -m local-a770/local-builder "$@" "Reply with the single word OK and nothing else." < /dev/null >/dev/null 2>&1 )
  t1=$(date +%s); tot=$(grep 'prompt eval time' "$LOG" | tail -n +$((n0+1)) | grep -oE '/ +[0-9]+ tokens' | grep -oE '[0-9]+' | paste -sd+ | bc)
  printf '%-34s first-request prompt tokens=%-6s wall=%ss\n' "$label" "${tot:-?}" "$((t1-t0))"; }
run "V1 as-is (MCP+skills off)"
mv "$WT/AGENTS.md" "$WT/AGENTS.md.local-off"; run "V2 + AGENTS.md set aside"; mv "$WT/AGENTS.md.local-off" "$WT/AGENTS.md"
run "V3 as-is + lean agent" --agent local-builder
mv "$WT/AGENTS.md" "$WT/AGENTS.md.local-off"; run "V4 AGENTS.md aside + lean agent" --agent local-builder; mv "$WT/AGENTS.md.local-off" "$WT/AGENTS.md"
safe_git "$WT" status --porcelain | wc -l
