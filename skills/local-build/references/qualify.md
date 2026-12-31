# Qualification and Strata Pack Preparation Reference

Load this file before running `qualify start`, `qualify export`, or `strata-prep`.
Full protocol notes live in `<project>/docs/src/profiling.md` and `<project>/docs/src/running.md`.

## `qualify` Subcommands

`qualify` runs a detached qualification job that survives caller exit. Agree on card time with the user before starting.

| Command | What it does |
|---|---|
| `qualify start ... [--dry-run]` | Validates inputs, prints the plan (`--dry-run`), or launches the detached job. |
| `qualify status [job] [--json]` | Prints a concise human summary (default) or raw JSON (`--json`). |
| `qualify wait <job> [--timeout <s>]` | Waits for job completion (`--timeout` limits the wait only; exit `124` on timeout). |
| `qualify result <job> [--json]` | Exit `0` finished, `3` running, `4` failed/stopped/lost (`--json` exits `4` until `result.json` exists). |
| `qualify export <job> [--out <file>] [--allow-incomplete]` | Writes a candidate registry row outside the project plus `<out>.todo.md`. |
| `qualify stop <job>` | Stops a running qualification job safely. |
| `qualify list` | Lists known qualification jobs and their states. |

## Input Forms for `qualify start`

1. **Registry profile:**
   `local-build.sh qualify start --engine <engine> --model <profile> [--dry-run]`
2. **Bare GGUF (stops before `suite`):**
   `local-build.sh qualify start --engine llama.cpp --model <file.gguf> --ctx <n> --backend <vulkan|sycl> --tokenizer <dir>`
3. **Candidate manifest (for unprofiled vLLM, SGLang, or custom rows):**
   `local-build.sh qualify start --candidate <manifest.json> [--dry-run]`
4. **Direct prepared Strata config:**
   `local-build.sh qualify start --engine strata --model <path.strata.json> --ctx <n> [--dry-run]`
5. **External registry file:**
   Add `--profiles-file <file.json>` (outside the project tree) with `--engine` and `--model`.

Common optional flags: `--kv <type>`, `--kv-v <type>`, `--extra <flags>`, `--reasoning on|off`, `--reasoning-budget <n>`, `--stages a,b`, `--refs-repeat <n>`, `--absorb-max-s <n>`, `--skip-window`, `--no-suite`, `--fit-only`, `--dry-run`, `--foreground`.

## Warm Server Reuse and Verdict Rules

- On the default single pass (`--refs-repeat 1`), profile, candidate, and `.strata.json` runs reuse the healthy server from `memory` into `suite` and stop it once after `suite`.
- With `--refs-repeat` greater than `1`, `run_suite.sh` stops owned servers between repeat passes.
- Bare GGUF runs stop before `suite`.
- Verdict is dynamic: `pass` when every non-skipped check passes and required statistics are present; otherwise `needs-review`.
- Unrun post-hooks record `post-hook-ok: skipped`.
- `qualify` leaves the registry untouched. Review the exported row before adding it to `config/registry/<card>.<mode>.json`.

## `qualify export` and `<out>.todo.md`

`qualify export <job> [--out <file>]` writes the row file outside the project checkout and creates `<out>.todo.md` beside it.

`<out>.todo.md` lists:
- Remaining human-filled fields (already-supplied metadata is preserved and trimmed).
- Warnings and missing checks from the run.
- For Q4S Strata runs, observed OS page-cache host memory in GiB beside `ram_gb_extra`.
- Three disposition options: merge as measured, rerun after fixing the blocker, or keep as a fit result / note.

## `strata-prep` (Strata Pack Preparation)

`strata-prep` stages tokenizer files, runs the four tools under `<A770B_STRATA_ROOT>/terminal/tools/`, and writes the prepared `.strata.json` config and optional candidate manifest.

```bash
bash <skill-dir>/scripts/local-build.sh strata-prep \
  --raw-dir <raw-weights-dir> \
  --plan
```

Execute after user approval:

```bash
bash <skill-dir>/scripts/local-build.sh strata-prep \
  --raw-dir <raw-weights-dir> \
  --out-dir <prepared-dir> \
  --config-out <prepared-dir>/model.strata.json \
  --candidate-out <outside-project>/candidate.json \
  --ctx <int> \
  --kv int8 \
  --vram-reserve-mib 3600 \
  --yes
```

Key flags:
- `--plan`: prints every planned step and exits `0` with zero writes.
- `--yes`: stages `tokenizer-compat/` and `generation_config.json`, runs the four pack-prep tools, and writes `.strata.json` plus optional `--candidate-out`.
- `--vram-reserve-mib <int>`: overrides the default `3600` MiB reserve.
- `--candidate-out <path.json>`: writes a candidate manifest outside the project tree for `qualify start --candidate`.

Set `eval_tokenizer` in the `.strata.json` config to a full Hugging Face tokenizer directory when the pack ships a Strata stub `tokenizer.json`.
