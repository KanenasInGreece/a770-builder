#!/usr/bin/env bash
# env.sh — the ONE place every path and knob comes from (sourced by every harness script and the skill script).
# Precedence, later wins:  defaults below  →  <project>/config/builder.env  →  ${XDG_CONFIG_HOME:-~/.config}/a770-builder/builder.env
#                          →  <project>/config/builder.<mode>.env  →  ${XDG_CONFIG_HOME:-~/.config}/a770-builder/builder.<mode>.env
#                          →  variables already in the environment. The mode naming the per-mode files is the mode
#                          after the two builder.env files and the environment have been read.
# A relative XDG_CONFIG_HOME is unset, as the XDG base dir spec requires an absolute path. Same rule as cards.py.
# Copy config/builder.env.example to one of those two places and edit. Nothing else needs touching.
# uv older than 0.13.4 still trusts the compromised emSign ECC Root CA - G3 root from the bundle it ships.
_uv_bin=$(command -v uv || true)
if [ -z "$_uv_bin" ]; then
  echo "⛔ uv is not on PATH (need 0.13.4 or newer; that release drops the compromised emSign ECC Root CA - G3 root)" >&2
  return 2 2>/dev/null || exit 2
fi
_uv_ver=$("$_uv_bin" --version 2>/dev/null | awk '{print $2}')
if [ "$(printf '%s\n%s\n' "0.13.4" "$_uv_ver" | sort -V | head -1)" != "0.13.4" ]; then
  echo "⛔ uv $_uv_ver at $_uv_bin is older than 0.13.4 and still trusts the compromised emSign ECC Root CA - G3 root" >&2
  return 2 2>/dev/null || exit 2
fi
# uvx fetches packages on its own. An old uvx beside a new uv still trusts the root.
_uvx_bin=$(command -v uvx || true)
if [ -n "$_uvx_bin" ]; then
  _uvx_ver=$("$_uvx_bin" --version 2>/dev/null | awk '{print $2}')
  if [ "$(printf '%s\n%s\n' "0.13.4" "$_uvx_ver" | sort -V | head -1)" != "0.13.4" ]; then
    echo "⛔ uvx $_uvx_ver at $_uvx_bin is older than 0.13.4 and still trusts the compromised emSign ECC Root CA - G3 root" >&2
    return 2 2>/dev/null || exit 2
  fi
fi
unset _uv_bin _uv_ver _uvx_bin _uvx_ver
A770B_PROJECT="${A770B_PROJECT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
# shellcheck disable=SC1090 # builder.env is named at run time; the linter cannot follow it and need not
# A file that assigns A770B_SEAT_PROFILE is remembered, unless the caller already exported it.
# A later file that does not change the value does not take the source.
_load_builder_file() {
  [ -f "$1" ] || return 0
  local _seat_was=0 _seat_prev=""
  if [ "${A770B_SEAT_PROFILE+x}" = x ]; then
    _seat_was=1
    _seat_prev=$A770B_SEAT_PROFILE
  fi
  set -a
  # shellcheck disable=SC1090
  . "$1"
  set +a
  if [ "${_seat_from_caller:-0}" = 0 ] && [ "${A770B_SEAT_PROFILE+x}" = x ]; then
    if [ "$_seat_was" = 0 ] || [ "$A770B_SEAT_PROFILE" != "$_seat_prev" ]; then
      _seat_file_source=$1
    fi
  fi
  return 0
}
# Names the fence and the live sidecar use. A builder.env file must not supply them.
# A value the caller exported is restored with the snapshot and kept for a harness script
# run directly. local-build.sh drops the ones it owns after this file returns.
_strip_internal() {
  local name
  for name in A770B_REPLACE A770B_SWITCH_ROLLBACK A770B_SEAT_LOCK_ERROR A770B_SEAT_PROFILE_SOURCE \
      A770B_LIVE_PROFILE A770B_LIVE_CARD A770B_LIVE_BACKEND A770B_LIVE_MODE; do
    case "${_caller_internal:-}" in
      *" $name "*) ;;
      *) unset "$name" ;;
    esac
  done
}
# A relative XDG_CONFIG_HOME is unset. An absolute value is used as given. Same rule as cards.py.
_xdg_config_home() {
  local dir="${XDG_CONFIG_HOME:-$HOME/.config}"
  case "$dir" in
    /*) printf '%s\n' "$dir" ;;
    *) printf '%s\n' "$HOME/.config" ;;
  esac
}
# Values set by the caller win over files. Each exported A770B_ variable is saved whole by name, so a value that holds a
# newline is quoted as one word and no line inside it is ever evaluated on its own.
# Exported A770B_IMAGE_SOURCE and A770B_IMAGE_SOURCE_VAR stay intact across env.sh so child processes skip duplicate notices.
_user_set_vars_present=0
[ "${A770B_USER_SET_VARS+set}" = set ] && _user_set_vars_present=1
# Same nested-source rule as A770B_USER_SET_VARS. Recorded before builder.env, so a
# file that assigns A770B_COMPOSE_EXPLICIT cannot pose as the caller. The value is
# recomputed after the files load.
_compose_explicit_present=0
[ "${A770B_COMPOSE_EXPLICIT+set}" = set ] && [ "${A770B_COMPOSE_EXPLICIT@a}" = x ] && _compose_explicit_present=1
_caller_exported=()
_caller_internal=" "
_seat_from_caller=0
_seat_file_source=""
for _caller_name in "${!A770B_@}"; do
  [ "${!_caller_name@a}" != x ] || _caller_exported+=("$_caller_name")
done
for _caller_name in A770B_REPLACE A770B_SWITCH_ROLLBACK A770B_SEAT_LOCK_ERROR A770B_SEAT_PROFILE_SOURCE \
    A770B_LIVE_PROFILE A770B_LIVE_CARD A770B_LIVE_BACKEND A770B_LIVE_MODE; do
  [ "${!_caller_name+x}" = x ] || continue
  [ "${!_caller_name@a}" = x ] || continue
  _caller_internal+="$_caller_name "
done
if [ "${A770B_SEAT_PROFILE+x}" = x ] && [ "${A770B_SEAT_PROFILE@a}" = x ]; then
  _seat_from_caller=1
fi
# Keep in sync with IMAGE_OPTION_ENV_ALLOWLIST in harness/compose_override.py.
if [ "${GGML_VK_DISABLE_COOPMAT+set}" = set ]; then
  case "${GGML_VK_DISABLE_COOPMAT@a}" in
    *x*) _caller_exported+=(GGML_VK_DISABLE_COOPMAT) ;;
  esac
fi
_a770b_snapshot=""
[ "${#_caller_exported[@]}" -eq 0 ] || _a770b_snapshot=$(declare -p "${_caller_exported[@]}")
unset _caller_exported _caller_name
_load_builder_file "$A770B_PROJECT/config/builder.env"
_load_builder_file "$(_xdg_config_home)/a770-builder/builder.env"
eval "$_a770b_snapshot"                                  # a mode from the calling environment names the per-mode files
: "${A770B_CARD_MODE:=display}"
case "$A770B_CARD_MODE" in display|inference) ;; *) echo "⛔ A770B_CARD_MODE must be display or inference (it is '$A770B_CARD_MODE')" >&2; return 2 2>/dev/null || exit 2;; esac
_a770b_selected_mode=$A770B_CARD_MODE
_load_builder_file "$A770B_PROJECT/config/builder.$A770B_CARD_MODE.env"
_load_builder_file "$(_xdg_config_home)/a770-builder/builder.$A770B_CARD_MODE.env"
[ "$A770B_CARD_MODE" = "$_a770b_selected_mode" ] || { echo "⛔ a builder.$_a770b_selected_mode.env (in config/ or ~/.config/a770-builder/) sets A770B_CARD_MODE=$A770B_CARD_MODE: a per-mode file cannot switch the mode that selected it" >&2; return 2 2>/dev/null || exit 2; }
eval "$_a770b_snapshot"; unset _a770b_snapshot _a770b_selected_mode
_strip_internal

: "${A770B_SERVE_SCRIPT:=$A770B_PROJECT/harness/serve_compose.sh}"
export A770B_SERVE_SCRIPT

# ── the builder card: config/cards.json is the source of device selectors and identity ──────────
# A770B_CARD_ROLE overrides the card's own role in config/cards.json: a community B580 builder sets
# A770B_CARD_ROLE=builder to use a card this project filed as an encoder. Without it the file's role
# is the authority.
: "${A770B_CARD:=}"
: "${A770B_CARD_ROLE:=}"
# The card id becomes part of a path below, so it must look like a card id before anything is resolved from it:
# lower-case letters, digits, hyphens and underscores, not starting with a hyphen. Doctor reports and carries on, but no registry
# path is built from a value that failed this or the cards.json lookup.
_builder_card_ok=1
case "$A770B_CARD" in
  "") ;;
  -*|*[!a-z0-9_-]*)
    _builder_card_ok=0
    echo "⛔ A770B_CARD '$A770B_CARD' is not a card id (lower-case letters, digits, hyphens and underscores)" >&2
    [ "${1:-}" = "doctor" ] || { unset _builder_card_ok; return 2 2>/dev/null || exit 2; } ;;
esac
: "${A770B_CARD_VRAM_TOTAL:=}"
if [ -n "$A770B_CARD" ] && [ "$_builder_card_ok" = 1 ]; then
  # The helper is the cards.py beside this script, so a sourced copy is not
  # the project tree's missing file, and --command= keeps a flag such as
  # --dry-run from being read as a missing option.
  _cards_py="$(dirname "${BASH_SOURCE[0]}")/cards.py"
  if [ -n "${A770B_CARDS_FILE:-}" ]; then
    _a770b_card_lines=$(python3 "$_cards_py" shell-row \
      --project "$A770B_PROJECT" --card "$A770B_CARD" --command="${1:-}" \
      --role="${A770B_CARD_ROLE}" --cards-file="$A770B_CARDS_FILE") \
      || { _builder_card_ok=0; unset _cards_py; [ "${1:-}" = "doctor" ] || { return 2 2>/dev/null || exit 2; }; }
  else
    _a770b_card_lines=$(python3 "$_cards_py" shell-row \
      --project "$A770B_PROJECT" --card "$A770B_CARD" --command="${1:-}" \
      --role="${A770B_CARD_ROLE}") \
      || { _builder_card_ok=0; unset _cards_py; [ "${1:-}" = "doctor" ] || { return 2 2>/dev/null || exit 2; }; }
  fi
  if [ -n "$_a770b_card_lines" ]; then
    eval "$_a770b_card_lines"
    [ -n "$_a770b_row_vk" ] && : "${A770B_VK_DEVICE_SELECT:=$_a770b_row_vk}"
    [ -n "$_a770b_row_gpu" ] && : "${A770B_GPU_MATCH:=$_a770b_row_gpu}"
    [ -n "$_a770b_row_vram" ] && : "${A770B_CARD_VRAM_TOTAL:=$_a770b_row_vram}"
    [ -n "$_a770b_row_oneapi" ] && : "${A770B_ONEAPI_DEVICE_SELECTOR:=$_a770b_row_oneapi}"
  fi
  unset _a770b_card_lines _a770b_row_vk _a770b_row_gpu _a770b_row_vram _a770b_row_oneapi _cards_py
fi
export A770B_CARD A770B_CARD_VRAM_TOTAL

# ── where things are ─────────────────────────────────────────────────────────────────────────────────────────
: "${A770B_DATA:=$HOME/local-ai}"                       # results/, logs/, seat/, seat-cache/ live here
: "${A770B_SEAT:=$A770B_DATA/seat}"                     # default worktree: a plain clone of the target repo
: "${A770B_MODELS:=$HOME/LLM/tested}"                   # working directories, colon-separated. One directory is that directory. The server reads the directory that holds the model; the sandbox never sees it.
: "${A770B_MODEL_STORE:=}"                              # optional storage directories, colon-separated, searched after A770B_MODELS. Empty means none.
: "${A770B_REFUSE:=}"                                   # REQUIRED: colon-separated live checkouts the seat must never touch (guard refuses to run while empty)
# flash attention off is the Gemma 4 condition on this card (with it on, prefill collapses with position and the GPU
# watchdog fires); without it the V cache must be f16, which the sliding window keeps small
# ── the installed card's registry: config/registry/<card>.<mode>.json, one file per card and mode
#    (harness/profiles.py env prints quoted defaults for unset or empty variables, so builder.env and the environment
#    still win per variable);
#    A770B_PROFILES lists the names, and there is no default profile — a card is chosen explicitly. Among what it
#    prints per profile: A770B_<P>_THINKING_MODE/_EFFORT/_BUDGET/_BUDGET_MESSAGE/_PRESERVE
#    from the registry row's optional `thinking` object (harness/profiles.py's docstring) — empty when the row sets
#    none. `a770b_profile_var <profile> THINKING_MODE` (etc., below) reads them like any other profile field; the
#    caller that starts the server (skills/local-build/scripts/local-build.sh's `serve`) is what maps them onto the
#    THINKING_MODE/THINKING_EFFORT/THINKING_BUDGET/THINKING_BUDGET_MESSAGE/THINKING_PRESERVE environment variables
#    harness/serve_compose.sh reads to build its --reasoning* flags.
# the mode's registry, and the VRAM cap. The cap is a per-card measurement (absolute GiB on the card, not a fraction of
# VRAM), and there is no default: doctor refuses while A770B_VRAM_CAP_GIB is unset and serve refuses a non-numeric cap.
# Set it in builder.env (or builder.<mode>.env) after measuring what else the card holds (`nvtop -s` per process); raise
# it only after a measurement. An explicit A770B_PROFILES_FILE still wins. No registry is NOT an error: a card with no
# file (or no A770B_CARD) gets an empty A770B_PROFILES, and every consumer quotes the one line
# `profiles.py empty-line` prints instead of a profile list; an existing but invalid file still fails hard.
# An explicit A770B_PROFILES_FILE must exist; only the path resolved from the card may be missing.
if [ -n "${A770B_PROFILES_FILE:-}" ] && [ ! -f "$A770B_PROFILES_FILE" ]; then
  echo "⛔ A770B_PROFILES_FILE=$A770B_PROFILES_FILE does not exist" >&2; unset _builder_card_ok; return 2 2>/dev/null || exit 2
fi
if [ "$_builder_card_ok" = 1 ]; then
  : "${A770B_PROFILES_FILE:=${A770B_CARD:+$A770B_PROJECT/config/registry/$A770B_CARD.$A770B_CARD_MODE.json}}"
fi
unset _builder_card_ok
: "${A770B_PROFILES_FILE:=}"   # empty when no card, or a bad one under doctor: no registry resolved
: "${A770B_VRAM_CAP_GIB:=}"
if [ -n "${A770B_PROFILES_FILE:-}" ] && [ -f "$A770B_PROFILES_FILE" ]; then
  _a770b_profile_lines=$(python3 "$A770B_PROJECT/harness/profiles.py" env --file "$A770B_PROFILES_FILE") || { echo "⛔ the registry $A770B_PROFILES_FILE is invalid (python3 harness/profiles.py check says why)" >&2; return 2 2>/dev/null || exit 2; }
  eval "$_a770b_profile_lines"; unset _a770b_profile_lines
else
  # keep a list the caller exported (run_suite.sh --model adds the ephemeral `candidate` before local-build.sh
  # sources this file again); only an unset list becomes empty
  : "${A770B_PROFILES:=}"
fi
# A prepared Strata candidate can be exercised before it earns a shipped registry row.
if [ -n "${A770B_STRATA_CONFIG:-}" ] && [ -n "${A770B_STRATA_CTX:-}" ]; then
  case " $A770B_PROFILES " in *" strata-candidate "*) ;; *) A770B_PROFILES="${A770B_PROFILES:+$A770B_PROFILES }strata-candidate";; esac
  export A770B_STRATA_CANDIDATE_MODEL="$A770B_STRATA_CONFIG" A770B_STRATA_CANDIDATE_CTX="$A770B_STRATA_CTX"
  export A770B_STRATA_CANDIDATE_ENGINE=strata A770B_STRATA_CANDIDATE_BACKEND=strata
  export A770B_STRATA_CANDIDATE_CARD="$A770B_CARD" A770B_STRATA_CANDIDATE_MODE="$A770B_CARD_MODE"
  export A770B_STRATA_CANDIDATE_TIMEOUT="${A770B_STRATA_TIMEOUT:-1500}"
  export A770B_STRATA_CANDIDATE_REASONING="${A770B_STRATA_REASONING:-on}"
fi
: "${A770B_OUTPUT_TOKENS:=}"
: "${A770B_HIDDEN_ROOT:=$A770B_DATA/hidden}"                  # hidden acceptance tests a run specification may name: files the model never sees, copied into the seat by verify after the patch applies
# ── the server ───────────────────────────────────────────────────────────────────────────────────────────────
: "${A770B_LLAMA_BIN:=${LLAMA_BIN:-$HOME/llama.cpp/build/bin/llama-server}}"
: "${A770B_DEVICE:=Vulkan0}"                             # llama-server --list-devices names the cards; the selector below pins exactly one, so its index is 0
: "${A770B_VK_DEVICE_SELECT:=}"                          # REQUIRED: Mesa device selector, vendor:device of the builder card with '!' (from `lspci -nn`); no default — doctor refuses while unset. Vulkan lists the boot card first, so an index alone drifts when the desktop moves
: "${A770B_ONEAPI_DEVICE_SELECTOR:=level_zero:gpu}"      # SYCL/Level Zero selector for the SYCL envelope (compose/a770-sycl.yaml); a TYPE filter, not a pin — the builder card's two DRM nodes are what hide the neighbour card. `level_zero:0` pins by index where a driver mis-handles multiple devices
: "${A770B_STRATA_ONEAPI_DEVICE_SELECTOR:=}"             # Optional indexed Level Zero pin for managed Strata (e.g. level_zero:1); keeps A770B_ONEAPI_DEVICE_SELECTOR at level_zero:gpu for containerized SYCL
: "${A770B_GPU_MATCH:=}"                                 # REQUIRED: substring of the builder card's name in `nvtop -s`, for VRAM readings and the cap; no default — doctor refuses while unset
: "${A770B_RESET_PATTERN:=engine reset|timedout}"       # kernel-log regex (grep -ciE) for a GPU reset; this is Intel's Xe driver wording — on
                                                          # a non-Intel driver set this to yours (see config/builder.env.example for how to find it)
: "${A770B_PORT:=7890}";  : "${A770B_HOST:=127.0.0.1}";  : "${A770B_ALIAS:=local-builder}"
: "${A770B_UBATCH:=512}";  : "${A770B_BATCH:=2048}"     # ubatch stays 512 in both modes (raising it gained 6 percent prefill when measured)
: "${A770B_API_KEY_FILE:=$(_xdg_config_home)/a770-builder/api.key}"   # the server's API key (one line, mode 600); created on first serve
: "${A770B_ALLOW_NO_NVTOP:=0}"                           # 1 = start without VRAM readings (NOT on a card that draws a desktop)
# Record which allow-listed container env vars the caller or builder.env set before defaulting
# GGML_VK_DISABLE_COOPMAT below, while preserving an outer A770B_USER_SET_VARS across nested sources.
# Keep _user_opt_vars in sync with IMAGE_OPTION_ENV_ALLOWLIST in harness/compose_override.py.
if [ "$_user_set_vars_present" != 1 ]; then
  _user_set_vars=""
  _user_opt_vars=(GGML_VK_DISABLE_COOPMAT)
  for _user_var in "${_user_opt_vars[@]}"; do
    if [ -n "${!_user_var:-}" ]; then
      _user_set_vars="${_user_set_vars:+$_user_set_vars }$_user_var"
    fi
  done
  A770B_USER_SET_VARS="$_user_set_vars"
  unset _user_set_vars _user_var _user_opt_vars
fi
unset _user_set_vars_present
export A770B_USER_SET_VARS
: "${GGML_VK_DISABLE_COOPMAT:=1}"; export GGML_VK_DISABLE_COOPMAT
# ── how the server is placed: container only ───────────────────────────────────────────────────────────────────
# The container envelope is the only way a server starts: A770B_SERVE=compose, driven by
# harness/serve_compose.sh. The profile row still becomes the llama-server argv from THIS registry; the
# container envelope (devices, groups, MESA pin, mounts, port) is compose/a770-vulkan.yaml; and the
# VRAM cap after load and the live-backend sidecar stay on the host. The host llama-server path was
# removed: A770B_LLAMA_BIN is only a path variable now; nothing runs it.
: "${A770B_SERVE:=compose}"
case "$A770B_SERVE" in compose) ;; *) echo "⛔ A770B_SERVE must be compose — host serving was removed (it is '$A770B_SERVE')" >&2; return 2 2>/dev/null || exit 2;; esac
# Remember an explicit envelope before the Vulkan default is filled in. Exported, like
# A770B_USER_SET_VARS, so a child that sources this file again can tell a filled-in
# default from a choice. A builder.env assignment of this name does not count: the
# caller flag above was taken first, and this block always recomputes the value.
# 0 stays 0 across that nested source unless a backend, or a path other than the
# Vulkan default, is actually set.
if [ "$_compose_explicit_present" = 1 ] && [ "${A770B_COMPOSE_EXPLICIT:-}" = 0 ]; then
  if [ -n "${A770B_SERVED_BACKEND:-}" ] \
      || { [ -n "${A770B_COMPOSE_FILE:-}" ] && [ "$A770B_COMPOSE_FILE" != "$A770B_PROJECT/compose/a770-vulkan.yaml" ]; } \
      || { [ -n "${A770B_COMPOSE_ENV_FILE:-}" ] && [ "$A770B_COMPOSE_ENV_FILE" != "$A770B_PROJECT/compose/a770-vulkan.env" ]; }; then
    A770B_COMPOSE_EXPLICIT=1
  else
    A770B_COMPOSE_EXPLICIT=0
  fi
elif [ "$_compose_explicit_present" = 1 ] && [ "${A770B_COMPOSE_EXPLICIT:-}" = 1 ]; then
  A770B_COMPOSE_EXPLICIT=1
elif [ -n "${A770B_COMPOSE_FILE:-}" ] || [ -n "${A770B_COMPOSE_ENV_FILE:-}" ] || [ -n "${A770B_SERVED_BACKEND:-}" ]; then
  A770B_COMPOSE_EXPLICIT=1
else
  A770B_COMPOSE_EXPLICIT=0
fi
unset _compose_explicit_present
export A770B_COMPOSE_EXPLICIT
: "${A770B_COMPOSE_FILE:=$A770B_PROJECT/compose/a770-vulkan.yaml}"     # the envelope: devices, groups, mounts, port, entrypoint
: "${A770B_COMPOSE_ENV_FILE:=${A770B_COMPOSE_FILE%.yaml}.env}"         # gitignored: image, PCI nodes, host group ids (getent). Derived from the envelope so a SYCL envelope cannot silently pair with the Vulkan env file (which would serve the Vulkan image while the operator believes it is SYCL)
: "${A770B_COMPOSE_PROJECT:=a770-builder}"                             # the compose project name: its own container namespace
: "${A770B_DOCKER:=docker}"                                            # the container runtime CLI (podman compose is untested)
# The uid:gid the container runs as. It must match the owner of A770B_API_KEY_FILE (mode 600), because the envelope
# mounts that file read-only; a fixed 1000 would break on a host whose operator is another uid. Defaults to this host.
: "${A770B_CONTAINER_UID:=$(id -u 2>/dev/null || echo 1000)}"
: "${A770B_CONTAINER_GID:=$(id -g 2>/dev/null || echo 1000)}"
: "${A770B_SERVE_SCRIPT:=$A770B_PROJECT/harness/serve_compose.sh}"
# ── the budget gate (built in; set A770B_BUDGET_GATE to an external script to use that instead) ─────────────
: "${A770B_BUDGET_GATE:=}"
: "${A770B_BUDGET_GATE_RECEIPT:=}"
export A770B_BUDGET_GATE_RECEIPT
: "${A770B_MIN_AVAIL_MB:=20000}"; : "${A770B_MIN_VRAM_MB:=3000}"
: "${A770B_FRAMEWORK_PORTS:=}"                           # ports the seat must never bind (another service's card), space-separated
: "${A770B_HEALTH_URL:=}"                                # optional: a status URL read once before a server starts; its answer is printed, never a refusal (empty = skip)
# ── opencode + sandbox ───────────────────────────────────────────────────────────────────────────────────────
: "${A770B_OPENCODE_BIN:=}"                              # directory holding `opencode`; empty = PATH, or the qualified install
: "${A770B_OPENCODE_HOME:=${XDG_DATA_HOME:-$HOME/.local/share}/a770-builder/opencode/1.19.6}"
: "${A770B_OPENCODE_FETCH:=0}"                           # ignored. A run does not install OpenCode. Install with local-build.sh setup-opencode --yes
: "${A770B_OPENCODE_MODELS:=$HOME/.cache/opencode/models.json}"
: "${A770B_PROFILE_TEMPLATE:=$A770B_PROJECT/config/opencode.profile.template.jsonc}"
: "${A770B_UV_CACHE:=$A770B_DATA/seat-cache/uv}"        # pre-warmed by harness/warm_cache.sh; mounted READ-ONLY, the sandbox has no network
# ── qualification (harness/run_one.sh, bench_model.sh) ──────────────────────────────────────────────────────
: "${A770B_TASK_BRIEF:=$A770B_PROJECT/briefs/T1-sanitize-entity-tests.md}"   # the coding task every candidate model gets — write your own for your repo
: "${A770B_PROBE_CORPUS:=$A770B_SEAT/**/*.py}"          # glob of source files for the long-context prefill probe
: "${A770B_TASK_TEST_FILE:=tests/test_sanitize_entity_name_matrix.py}"      # the file the task brief asks for (capture reports on it)
# ── the profiling kit (kit/corpus.py, harness/ctx_sweep.sh, harness/depth_probe.sh) ────────────────────────
: "${A770B_KIT:=$A770B_PROJECT/kit}"                     # the profiling kit's own tree, versioned with the harness
: "${A770B_CORPUS_FILE:=$A770B_KIT/corpus/large.py}"     # kit/corpus.py's generated file: real source only, sized for the display serious profile's window
: "${A770B_SUMMARY_CORPUS:=$A770B_SEAT/**/*.py}"         # bench_model.sh's judged 17k summary rung: the SEAT's own source, never the kit's generated corpus
: "${A770B_SERVED_BACKEND:=}"
: "${A770B_BUDGET_MESSAGE:=budget spent, answer now}"   # the marker llama-server injects when --reasoning-budget cuts thinking off; the one string the truncation detection (bench_model.sh, depth_probe.sh) greps for, and serve_compose.sh passes it so the marker is deterministic
export A770B_PROJECT A770B_DATA A770B_SEAT A770B_MODELS A770B_MODEL_STORE A770B_REFUSE A770B_PORT A770B_HOST A770B_ALIAS A770B_GPU_MATCH A770B_API_KEY_FILE A770B_CARD_MODE A770B_RESET_PATTERN A770B_CARD A770B_CARD_VRAM_TOTAL
export A770B_PROFILES
# exported for the compose envelope's ${…} interpolation (the values this file is the single source of)
export A770B_SERVE A770B_SERVE_SCRIPT A770B_COMPOSE_FILE A770B_COMPOSE_ENV_FILE A770B_COMPOSE_PROJECT A770B_DOCKER A770B_VK_DEVICE_SELECT A770B_ONEAPI_DEVICE_SELECTOR A770B_STRATA_ONEAPI_DEVICE_SELECTOR A770B_CONTAINER_UID A770B_CONTAINER_GID A770B_SERVED_BACKEND A770B_BUDGET_MESSAGE
# builder.env is sourced with set -a, so every assignment there is exported. These two are not
# settings for every child. fetch and swap pass the shell values on that command.
if [ "${A770B_DOWNLOAD_DIR+x}" = x ]; then export -n A770B_DOWNLOAD_DIR; fi
if [ "${A770B_MODELS_LOCK_TIMEOUT_S+x}" = x ]; then export -n A770B_MODELS_LOCK_TIMEOUT_S; fi
# qualify.sh sets this so a dry run or a refused start creates nothing.
if [ "${A770B_DEFER_DATA_DIRS:-}" != 1 ]; then
  mkdir -p "$A770B_DATA/logs" "$A770B_DATA/results" 2>/dev/null || true
fi
# The one resolver. A single directory still joins the name under it; a list is
# searched by harness/model_resolve.py, which is also what the mount uses.
a770b_model_path() {
  local _out _status
  _out=$(python3 "$(dirname "${BASH_SOURCE[0]}")/model_resolve.py" path --name "$1") || _status=$?
  if [ -n "${_status:-}" ]; then
    return "$_status"
  fi
  printf '%s\n' "$_out"
}
# Exports the mount, the volume options and the in-container path.
# Compose reads those variables. A symlink that leaves the chosen directory
# is refused here, before a container is started. A file outside the configured
# directories is the mount itself. Its extra shards are written beside the argv
# override, except when the third argument is dry: plan, signature and a bench
# dry-run must not create or remove that file. Dry still reports whether a real
# run would pass it, in A770B_SHARD_OVERRIDE.
prepare_model_mount() {
  local _spec _status _key _val _engine _saw_at _py _dest _shard_mode
  local -a _binds=()
  _engine=${2:-}
  _shard_mode=${3:-write}
  _saw_at=0
  _py="$(dirname "${BASH_SOURCE[0]}")/model_resolve.py"
  unset A770B_MODEL_MOUNT_TARGET
  _spec=$(python3 "$_py" resolve --name "$1" --engine "$_engine") || _status=$?
  if [ -n "${_status:-}" ]; then
    return "$_status"
  fi
  while IFS=$'\t' read -r _key _val; do
    case "$_key" in
      resolved) A770B_RESOLVED_MODEL="$_val" ;;
      mount) A770B_MODEL_MOUNT_DIR="$_val" ;;
      volume) A770B_MODEL_VOLUME_OPTS="$_val" ;;
      container) A770B_MODEL_IN_CONTAINER="$_val" ;;
      mount_target) A770B_MODEL_MOUNT_TARGET="$_val" ;;
      bind) _binds+=("$_val") ;;
      sglang_dir) A770B_SGLANG_MODEL_DIR="$_val" ;;
      sglang_name) A770B_SGLANG_MODEL_NAME="$_val" ;;
      sglang_at) A770B_SGLANG_MOUNT_SPEC="$_val"; _saw_at=1 ;;
      note) printf '%s\n' "$_val" >&2 ;;
      "") ;;
      *) printf '%s\n' "model resolve returned an unknown field" >&2; return 2 ;;
    esac
  done <<<"$_spec"
  export A770B_RESOLVED_MODEL A770B_MODEL_MOUNT_DIR A770B_MODEL_VOLUME_OPTS A770B_MODEL_IN_CONTAINER A770B_MODEL_MOUNT_TARGET
  if [ "$_shard_mode" = dry ]; then
    if [ ${#_binds[@]} -gt 0 ]; then
      A770B_SHARD_OVERRIDE=1
    else
      A770B_SHARD_OVERRIDE=0
    fi
    export A770B_SHARD_OVERRIDE
  elif [ -n "${A770B_DATA:-}" ]; then
    _dest="$A770B_DATA/logs/compose-shards.override.json"
    if [ ${#_binds[@]} -eq 0 ]; then
      python3 "$_py" binds --out "$_dest" || return $?
    else
      python3 "$_py" binds --out "$_dest" -- "${_binds[@]}" || return $?
    fi
    if [ ${#_binds[@]} -gt 0 ]; then
      A770B_SHARD_OVERRIDE=1
    else
      A770B_SHARD_OVERRIDE=0
    fi
    export A770B_SHARD_OVERRIDE
  fi
  if [ "$_engine" = sglang ]; then
    if [ -z "${A770B_SGLANG_MODEL_DIR:-}" ] || [ -z "${A770B_SGLANG_MODEL_NAME:-}" ]; then
      printf '%s\n' "model resolve did not name the sglang mount" >&2
      return 2
    fi
    export A770B_SGLANG_MODEL_DIR A770B_SGLANG_MODEL_NAME
    if [ "$_saw_at" = 1 ]; then
      export A770B_SGLANG_MOUNT_SPEC
    else
      unset A770B_SGLANG_MOUNT_SPEC
    fi
  fi
}
# The exportable name of one profile field. Hyphens become underscores so the
# name can be exported; that is the spelling a770b_profile_var reads.
profile_env_name() {
  local n
  n=$(printf '%s' "$1" | tr 'a-z-' 'A-Z_')
  printf 'A770B_%s_%s\n' "$n" "$2"
}
# a770b_profile_var <profile> <FIELD> — the value of A770B_<PROFILE>_<FIELD> (name upper-cased, - → _); empty if unset
a770b_profile_var() {
  local v
  v=$(profile_env_name "$1" "$2")
  printf '%s\n' "${!v:-}"
}
uv_run_no_project(){ UV_CACHE_DIR="$A770B_UV_CACHE" uv run --offline --no-project "$@"; }
# a770b_is_profile <name> — true when the name is in A770B_PROFILES
a770b_is_profile(){ case " $A770B_PROFILES " in *" $1 "*) return 0;; *) return 1;; esac; }
# The seat lock is one profile name in the config directory. A value already set, including an
# empty one, is the lock: the file is not read, so an existing setting keeps working.
# The caller who exported it is "environment". A builder.env that set it is named by that path.
# A bad file is recorded and does not unlock. This file does not exit, so stop and read-only
# commands still start. Source and the lock error are computed here; an incoming value is not kept.
A770B_SEAT_PROFILE_FILE="$(_xdg_config_home)/a770-builder/seat-profile"
unset A770B_SEAT_PROFILE_SOURCE A770B_SEAT_LOCK_ERROR
if [ "${_seat_from_caller:-0}" = 1 ]; then
  A770B_SEAT_PROFILE_SOURCE=environment
  export A770B_SEAT_PROFILE A770B_SEAT_PROFILE_SOURCE A770B_SEAT_PROFILE_FILE
elif [ -n "${_seat_file_source:-}" ] && [ "${A770B_SEAT_PROFILE+x}" = x ]; then
  A770B_SEAT_PROFILE_SOURCE=$_seat_file_source
  export A770B_SEAT_PROFILE A770B_SEAT_PROFILE_SOURCE A770B_SEAT_PROFILE_FILE
else
  unset A770B_SEAT_PROFILE
  # No reader and no seat file stays unlocked. A seat file that cannot be read,
  # for any reason, is a lock error and does not unlock.
  if [ -e "$A770B_SEAT_PROFILE_FILE" ] || [ -L "$A770B_SEAT_PROFILE_FILE" ]; then
    _seat_present=1
  else
    _seat_present=0
  fi
  if [ ! -f "$A770B_PROJECT/harness/seat_profile.py" ] || [ ! -r "$A770B_PROJECT/harness/seat_profile.py" ]; then
    if [ "$_seat_present" = 1 ]; then
      _seat_line="ERROR seat-profile could not be read"
    else
      _seat_line=MISSING
    fi
  else
    _seat_line=$(python3 "$A770B_PROJECT/harness/seat_profile.py" read 2>/dev/null) \
      || _seat_line="ERROR seat-profile could not be read"
  fi
  case "$_seat_line" in
    MISSING) ;;
    "OK "*)
      _seat_name=${_seat_line#OK }
      if a770b_is_profile "$_seat_name"; then
        A770B_SEAT_PROFILE="$_seat_name"
        A770B_SEAT_PROFILE_SOURCE=$A770B_SEAT_PROFILE_FILE
        export A770B_SEAT_PROFILE A770B_SEAT_PROFILE_SOURCE
      else
        A770B_SEAT_LOCK_ERROR="$_seat_name is not in the active registry"
        export A770B_SEAT_LOCK_ERROR
      fi
      ;;
    "ERROR "*)
      A770B_SEAT_LOCK_ERROR=${_seat_line#ERROR }
      export A770B_SEAT_LOCK_ERROR
      ;;
    *)
      A770B_SEAT_LOCK_ERROR="seat-profile could not be read"
      export A770B_SEAT_LOCK_ERROR
      ;;
  esac
  unset _seat_line _seat_name _seat_present
  export A770B_SEAT_PROFILE_FILE
fi
unset _seat_from_caller _seat_file_source _caller_internal
# profile_refusal <name> — the one refusal for a profile this card does not have: it names the card, the mode and this
# card's own profiles, or quotes profiles.py's empty line when the card has none. Never another card's rows.
profile_refusal(){
  if [ -n "$A770B_PROFILES" ]; then
    printf "profile %s is not measured on card %s in %s mode — this card's profiles: %s\n" "$1" "${A770B_CARD:-(unset)}" "$A770B_CARD_MODE" "$A770B_PROFILES"
  else
    python3 "$A770B_PROJECT/harness/profiles.py" empty-line --card "${A770B_CARD:-}" --mode "$A770B_CARD_MODE"
  fi
}
# a770b_api_key — the key the server requires and the rendered profile carries. Created once, readable only by the operator.
a770b_api_key(){
  if [ ! -s "$A770B_API_KEY_FILE" ]; then
    mkdir -p "$(dirname "$A770B_API_KEY_FILE")"
    # noclobber (set -C): two first callers cannot both create a key; the loser reads the winner's
    ( umask 077; set -C; python3 -c 'import secrets; print("a770b-" + secrets.token_hex(24))' > "$A770B_API_KEY_FILE" ) 2>/dev/null || true
    [ -s "$A770B_API_KEY_FILE" ] || return 1
  fi
  chmod 600 "$A770B_API_KEY_FILE" 2>/dev/null || true       # re-asserted on every read, not only at creation
  head -n 1 "$A770B_API_KEY_FILE"
}
# a770b_curl [curl args…] — the caller's curl, with the server key. The key stays local and is not printed.
# check_limit_vars [NAME...] — refuse a limit variable that is not a number, so a typo never means "no limit".
# Empty or unset is no limit. With no argument every limit variable is checked.
check_limit_vars(){
  local name value pattern bad=0
  [ $# -gt 0 ] || set -- A770B_HEALTH_TRIES A770B_WATCH_BACKSTOP_S A770B_STRATA_READY_S A770B_SMOKE_MAX_TIME \
    A770B_SWEEP_MAX_TIME A770B_PROBE_MAX_TIME A770B_BENCH_MAX_TIME A770B_BENCH_HTTP_MAX_TIME A770B_REVIEW_MAX_TIME \
    A770B_TOKENIZE_MAX_TIME A770B_OVERHEAD_TIMEOUT A770B_OPENCODE_FETCH_MAX_TIME
  for name in "$@"; do
    value=${!name:-}
    case "$name" in
      A770B_HEALTH_TRIES|A770B_WATCH_BACKSTOP_S) pattern='^[0-9]+$' ;;
      *) pattern='^[0-9]+([.][0-9]+)?$' ;;
    esac
    [ -z "$value" ] || [[ "$value" =~ $pattern ]] \
      || { echo "⛔ $name must be a number (got '$value'); leave it unset for no limit" >&2; bad=2; }
  done
  return "$bad"
}
a770b_curl(){
  local key rc
  key=$(a770b_api_key) || return $?
  rc=0
  curl -H @<(printf 'Authorization: Bearer %s' "$key") "$@" || rc=$?
  return "$rc"
}
# a770b_render_profile <profile> <ctx> <out> [nokey] — the ONLY opencode config a sandboxed run sees, rendered by
# harness/render_profile.py from the template with the server URL, the key, the window and the output limit, and, when
# A770B_SPEC names a run specification, with that specification applied against the seat in A770B_RENDER_SEAT; the
# renderer then writes <out>.echo.json saying what it rendered. Written mode 600: it carries the key. With a fourth
# argument the key is a placeholder and no specification is applied: for runs that need no server (verify).
# Unkeyed Strata v0.2.16 ignores the placeholder bearer. Skip key-file creation and still render the specification
# and model ID.
a770b_render_profile(){
  local profile="$1" ctx="$2" out="$3" key
  if [ -n "${4:-}" ] || { [ "${A770B_SERVED_ENGINE:-}" = strata ] && [ "${A770B_STRATA_AUTH:-}" = none ]; }; then
    key="no-key-for-this-run"
  else
    key=$(a770b_api_key) || { echo "⛔ cannot create the API key file $A770B_API_KEY_FILE" >&2; return 1; }
  fi
  rm -f "$out" "$out.echo.json"
  # The window is used in shell arithmetic below, which would run a command written inside an array subscript.
  [[ "$ctx" =~ ^[0-9]+$ ]] || { echo "⛔ the context window must be a whole number (got '$ctx')" >&2; return 1; }
  # the profile's own sampling (env.sh's TEMPERATURE/TOP_P defaults, or an override): an empty value adds no argument
  local -a sampling_args=()
  local temp top_p output
  temp=$(a770b_profile_var "$profile" TEMPERATURE)
  top_p=$(a770b_profile_var "$profile" TOP_P)
  [ -n "$temp" ] && sampling_args+=(--temperature "$temp")
  [ -n "$top_p" ] && sampling_args+=(--top-p "$top_p")
  # The number is also max_tokens, so it stays within half the served context and never above 32000.
  output=$(a770b_profile_var "$profile" OUTPUT_TOKENS)
  if [ -z "$output" ]; then
    output="${A770B_OUTPUT_TOKENS:-}"
  fi
  if [ -z "$output" ]; then
    output=$((ctx / 2))
    if [ "$output" -gt 32000 ]; then
      output=32000
    elif [ "$output" -lt 4096 ] && [ "$ctx" -ge 8192 ]; then
      output=4096
    fi
  fi
  # A770B_ALIAS is the id the server expects. Unset, that is local-builder; an attached run exports the served name.
  local -a model_args=(--model-id "${A770B_ALIAS:-local-builder}")
  if [ -n "${A770B_SPEC:-}" ] && [ -z "${4:-}" ]; then
    A770B_RENDER_APIKEY="$key" python3 "$A770B_PROJECT/harness/render_profile.py" render --template "$A770B_PROFILE_TEMPLATE" --out "$out" --baseurl "http://$A770B_HOST:$A770B_PORT/v1" --ctx "$ctx" --output "$output" --name "$profile" "${model_args[@]}" "${sampling_args[@]}" --spec "$A770B_SPEC" --seat "${A770B_RENDER_SEAT:?the seat the specification is checked against}" --echo "$out.echo.json"
  else
    A770B_RENDER_APIKEY="$key" python3 "$A770B_PROJECT/harness/render_profile.py" render --template "$A770B_PROFILE_TEMPLATE" --out "$out" --baseurl "http://$A770B_HOST:$A770B_PORT/v1" --ctx "$ctx" --output "$output" --name "$profile" "${model_args[@]}" "${sampling_args[@]}"
  fi
}
a770b_opencode_bin(){
  if [ -n "$A770B_OPENCODE_BIN" ]; then
    printf '%s\n' "$A770B_OPENCODE_BIN"
    return 0
  fi
  local opencode_path
  opencode_path=$(command -v opencode) || return 1
  dirname "$(readlink -f "$opencode_path")"
}
# True when this machine has an upstream 1.19.6 tarball. Prints nothing.
a770b_opencode_pin_supported(){
  python3 "$A770B_PROJECT/harness/opencode_pin.py" asset >/dev/null 2>&1
}
# The selected binary is OpenCode 1 and its help lists a standalone --dir. No message.
a770b_opencode_v1_ok(){
  local bin ver token help re_ver re_one re_dir
  bin=$(a770b_opencode_bin 2>/dev/null) || return 1
  [ -n "$bin" ] && [ -d "$bin" ] && [ -x "$bin/opencode" ] || return 1
  ver=$(OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1 "$bin/opencode" --version 2>/dev/null | head -n 1 || true)
  ver=${ver%$'\r'}
  re_ver='(^|[^0-9])([0-9]+\.[0-9]+)'
  re_one='^1\.[0-9]'
  if [[ "$ver" =~ $re_ver ]]; then token=${BASH_REMATCH[2]}; else token=""; fi
  [[ "$token" =~ $re_one ]] || return 1
  re_dir='(^|[[:space:]])--dir([[:space:]]|$)'
  help=$(OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1 "$bin/opencode" run --help 2>&1 || true)
  printf '%s\n' "$help" | grep -Eq "$re_dir"
}
# Choose a local OpenCode 1. An explicit directory stays. Otherwise PATH, then the harness install.
# No download: a run must work on a machine that already has the pinned binary.
a770b_select_opencode_v1(){
  local share
  if [ -n "${A770B_OPENCODE_BIN:-}" ]; then
    return 0
  fi
  if a770b_opencode_v1_ok; then
    return 0
  fi
  share="$A770B_OPENCODE_HOME"
  if [ -x "$share/opencode" ] && A770B_OPENCODE_BIN="$share" a770b_opencode_v1_ok; then
    export A770B_OPENCODE_BIN="$share"
  fi
}
# Install 1.19.6 when this call was asked to fetch. An explicit directory is left as given.
# PATH, then the harness install, wins when it already qualifies. The install directory is not ~/.opencode/bin.
a770b_prepare_opencode_v1(){
  local share tarball sha url asset_line rc
  [ "${1:-}" = "--fetch" ] || return 0
  a770b_select_opencode_v1
  if a770b_opencode_v1_ok; then return 0; fi
  # An explicit directory is left as given. Nothing is downloaded over it.
  [ -n "${A770B_OPENCODE_BIN:-}" ] && return 0
  share="$A770B_OPENCODE_HOME"
  asset_line=$(python3 "$A770B_PROJECT/harness/opencode_pin.py" asset) || {
    echo "⛔ OpenCode 1 is required; 1.19.6 is the qualified release; this machine has no upstream tarball" >&2
    return 2
  }
  url=$(printf '%s\n' "$asset_line" | sed -n '3p')
  sha=$(printf '%s\n' "$asset_line" | sed -n '2p')
  # A test points these at a local tarball. A profile run leaves them unset.
  [ -n "${A770B_OPENCODE_SHA256:-}" ] && sha="$A770B_OPENCODE_SHA256"
  [ -n "${A770B_OPENCODE_URL:-}" ] && url="$A770B_OPENCODE_URL"
  check_limit_vars A770B_OPENCODE_FETCH_MAX_TIME || return 2
  tarball=$(mktemp)
  rc=0
  # A transfer that sends nothing for 180 s is stalled. A slow one has no limit unless the caller sets one.
  curl -fsSL --retry 2 --connect-timeout 30 --speed-limit 1 --speed-time 180 \
    --max-time "${A770B_OPENCODE_FETCH_MAX_TIME:-0}" -o "$tarball" "$url" || rc=$?
  if [ "$rc" != 0 ]; then
    rm -f -- "$tarball"
    echo "⛔ OpenCode 1 is required; 1.19.6 is the qualified release; the harness could not install it" >&2
    return 2
  fi
  if ! python3 "$A770B_PROJECT/harness/opencode_pin.py" install --tarball "$tarball" --dest "$share" --sha256 "$sha"; then
    rm -f -- "$tarball"
    echo "⛔ OpenCode 1 is required; 1.19.6 is the qualified release; the harness could not install it" >&2
    return 2
  fi
  rm -f -- "$tarball"
  export A770B_OPENCODE_BIN="$share"
  if ! a770b_opencode_v1_ok; then
    echo "⛔ OpenCode 1 is required; 1.19.6 is the qualified release; the harness could not install it" >&2
    return 2
  fi
  echo "OpenCode 1.19.6 installed for profile runs" >&2
  return 0
}
# OpenCode 2 dropped `run --dir`. A run may start only a 1.x binary whose help still lists that flag.
# 1.19.6 is the qualified release. Nothing here downloads; install with local-build.sh setup-opencode --yes.
a770b_require_opencode_v1(){
  local refused
  a770b_select_opencode_v1
  if a770b_opencode_v1_ok; then return 0; fi
  if [ -n "${A770B_OPENCODE_BIN:-}" ]; then
    refused="OpenCode 1 is required; 1.19.6 is the qualified release; A770B_OPENCODE_BIN must be that binary's directory"
  else
    refused="OpenCode 1 is required; 1.19.6 is the qualified release; run: local-build.sh setup-opencode --yes"
  fi
  echo "⛔ $refused" >&2
  return 2
}
