#!/usr/bin/env bash
# Sourced, never executed: the caller defines die, and env.sh has already
# defaulted the compose file to the Vulkan yaml. This replaces that file for
# the named backend and refuses an unknown name, so the Vulkan file cannot stay.
select_serve_envelope() {
  case "$1" in
    vulkan|sycl) A770B_COMPOSE_FILE="$A770B_PROJECT/compose/a770-$1.yaml" ;;
    vllm) A770B_COMPOSE_FILE="$A770B_PROJECT/compose/vllm.yaml" ;;
    sglang) A770B_COMPOSE_FILE="$A770B_PROJECT/compose/b70-sglang.yaml" ;;
    *) die "backend '$1' is not one this harness serves (vulkan, sycl, vllm, sglang)" ;;
  esac
  A770B_COMPOSE_ENV_FILE="${A770B_COMPOSE_FILE%.yaml}.env"
  A770B_SERVED_BACKEND="$1"
  export A770B_COMPOSE_FILE A770B_COMPOSE_ENV_FILE A770B_SERVED_BACKEND
}

# _value_for <NAME> — an exported value wins; otherwise the gitignored env file,
# which is the copy compose interpolates. Host paths stay in that file.
_value_for(){
  local key="$1" line val
  val="${!key:-}"
  if [ -n "$val" ]; then printf '%s\n' "$val"; return 0; fi
  [ -f "$A770B_COMPOSE_ENV_FILE" ] || return 0
  line=$(grep -E "^[[:space:]]*${key}=" "$A770B_COMPOSE_ENV_FILE" | tail -n 1 || true)
  val="${line#*=}"
  val="${val%\"}"; val="${val#\"}"; val="${val%\'}"; val="${val#\'}"
  printf '%s\n' "$val"
}

# old_trust_image <text> — true when the text names a published image that still trusts emSign ECC Root CA - G3.
# The value to test is the one compose will interpolate, or the id and repo digests it resolves to.
old_trust_image() {
  case "$1" in
    *33ed2a8936e94ac893a50eed3d2958141d352198233d107e58c1c7ee3b96a9b4*|\
    *7b4905e41d2720bfccf390e78e938e8148329b3da9467d3f1b008f0efc44cd97*|\
    *52218ad85513ab6686d4c090c83c2bd8c5b02423c63aa4dabd41837fe641fe3b*|\
    *24c872759256d4b0d3b9d0419ebdf6f3547e0fdbd3891fbb9f90e32ad255c94f*|\
    *b763b3587a8fd40f7575d8a12b38071cc2ed8a88086925e6936da7727723412f*) return 0 ;;
  esac
  return 1
}

# resolve_serve_image <backend> [engine] [row_recipe] [row_vllm_image] — resolve image via engine_state.py.
# Exports nothing on its own; sets A770B_RESOLVED_IMAGE_* in the caller's shell.
resolve_serve_image() {
  local backend="$1" engine="${2:-}" row_recipe="${3:-}" row_vllm="${4:-}" lines
  if ! lines=$(python3 -B "$A770B_PROJECT/harness/engine_state.py" resolve-image \
      --backend "$backend" \
      --engine "$engine" \
      --recipe "$row_recipe" \
      --row-vllm-image "$row_vllm" \
      --data-dir "${A770B_DATA:-}" \
      --compose-env-file "${A770B_COMPOSE_ENV_FILE:-}" \
      --shell); then
    return 2
  fi
  eval "$lines"
}
