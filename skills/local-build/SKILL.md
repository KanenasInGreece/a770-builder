---
name: local-build
description: >-
  Use this skill on a Linux workstation with an Intel Arc GPU owned by one host
  operator whenever the user asks to set up or uninstall local-build, delegate a
  bounded coding edit, write tests from a specification, read and summarize a
  large file, run local work during online rate limits, or verify a captured
  patch. Also use it to inspect which models are ready, in storage, missing
  weights, or unprofiled (models, menu, report, status), run warm
  serve/run/verify loops, prepare Strata packs (strata-prep), qualify a GGUF or
  model unattended on llama.cpp, vLLM, SGLang, or Strata, or benchmark, check,
  and stop the local model server. Triggers include "run it locally", "set up
  the local builder", "uninstall local-build", "what can my Arc run", and
  "qualify this GGUF". Keep scope to this host's Intel Arc GPU, sandboxed
  standalone Git clones, and local engines.
---

# local-build

Invoke every command as `bash <skill-dir>/scripts/local-build.sh <command>`.
`<skill-dir>` holds this file, and `<project>` is the checkout printed by `local-build.sh version`.

Load [SETUP.md](SETUP.md) when the user asks to configure or remove `local-build`, or when `doctor`, `models`, or `status` reports an unconfigured host (`card: (not set)`, `no builder card set`, `project not found`, or missing `uv`).

## Quick start: warm multi-task loop

1. **Inspect state once** (read-only):

   ```bash
   bash <skill-dir>/scripts/local-build.sh status --repo <repo> --json
   bash <skill-dir>/scripts/local-build.sh models
   bash <skill-dir>/scripts/local-build.sh menu
   ```

   Read `<project>/docs/src/catalogue.md` for operating notes, then read measured figures from `profiles --name <profile>`, `<project>/config/registry/<card>.<mode>.json`, or `<project>/docs/catalogue.html`.
   Gather every blocker (missing store, stale seat, engine build, weight fetch, or lock override) and ask the user once in a single prompt.

2. **Prepare a standalone clone seat** (after user approval for a new or refreshed seat):

   ```bash
   git clone --no-hardlinks <repo> <seat>
   ```

3. **Serve once** and pick a `ready` row whose `useful_ctx` fits your brief (~4 characters per token for English, fewer for code):

   ```bash
   bash <skill-dir>/scripts/local-build.sh serve <profile>
   ```

4. **Reuse the warm server across tasks**, naming exact files and test commands in each brief (`<project>/briefs/TEMPLATE.md`):

   ```bash
   bash <skill-dir>/scripts/local-build.sh run <brief-1.md> --profile <profile>
   bash <skill-dir>/scripts/local-build.sh verify <label-1>
   bash <skill-dir>/scripts/local-build.sh run <brief-2.md> --profile <profile>
   bash <skill-dir>/scripts/local-build.sh verify <label-2>
   ```

   Pass `--test "<cmd>"` to `verify` whenever the brief calls for a custom check in place of `tests/*.py`.
   Judge every result by `$A770B_DATA/results/<label>.task.md`, `$A770B_DATA/results/<label>.patch`, and `verify <label>`.

5. **Confirm HEAD parity and apply after user approval**:

   ```bash
   git -C <repo> rev-parse HEAD
   git -C <seat> rev-parse HEAD
   git -C <repo> apply --check "$A770B_DATA/results/<label>.patch"
   git -C <repo> apply "$A770B_DATA/results/<label>.patch"
   ```

   If the two `HEAD` commits differ, report the drift to the user and ask whether to check application cleanly or refresh the seat and re-run.

6. **Stop and optionally shelve weights**:

   ```bash
   bash <skill-dir>/scripts/local-build.sh stop
   bash <skill-dir>/scripts/local-build.sh swap out <name> --yes   # after user approval
   ```

## Permissions

- **Act immediately:** read-only commands (`models`, `menu`, `report`, `status`, `doctor`, `profiles --name <profile>`, `fetch` plan, `engine build <recipe> --plan`, `strata-prep --plan`, `setup --plan`, `uninstall` plan, `qualify status|list|result`), `run` on the loaded profile when the seat lock allows it, `serve <profile>` for a `ready` row on an idle card, and `swap in <profile>`.
- **Ask the user first:** downloads, clones, builds, installs (`fetch --yes`, `engine build --yes`, `engine update --yes`, `setup-opencode --yes`, `setup --apply --yes`, `strata-prep --yes`), removals (`uninstall --yes`, `swap out <name> --yes`), switching loaded models (`--replace`), `qualify start`, VRAM cap or ubatch changes, `builder.env` or compose `.env` edits, `use`, `A770B_SWITCH` changes, override flags (`--override-lock`, `--override-check`, `--accept-build`), and applying patches.

Full command tables, state-to-next-command rules, and approval lists live in [references/commands.md](references/commands.md).

## Qualify and prepare weights

Preview first, then start unattended qualification or Strata pack prep after user approval:

```bash
bash <skill-dir>/scripts/local-build.sh qualify start --engine <llama|llama.cpp|vllm|sglang|strata> --model <name> --dry-run
bash <skill-dir>/scripts/local-build.sh qualify status
bash <skill-dir>/scripts/local-build.sh strata-prep --raw-dir <dir> --plan
```

Full flags, warm `memory -> suite` reuse, dynamic verdicts, and `<out>.todo.md` details live in [references/qualify.md](references/qualify.md).

## Environment and operating rules

- Keep `A770B_SWITCH` and `A770B_SEAT_PROFILE` unset in the calling environment so `builder.env` governs switching and the seat lock (an exported environment variable outranks `builder.env`).
- Use a standalone Git clone outside `A770B_REFUSE` for `A770B_SEAT`, operated by the single host account that owns Docker and the GPU.
- Keep the card mode's VRAM cap and ubatch (`-ub 512`) from `builder.env`, and use speculative decoding as qualified per model artifact, engine build, backend, and card.
- Stop active runs with `local-build.sh stop-run`, servers with `local-build.sh stop`, and qualification jobs with `local-build.sh qualify stop <job>`.
- Redirect stdin from `/dev/null` when running `opencode run < /dev/null` from a non-TTY shell; OpenCode 1.19.6 is installed via `local-build.sh setup-opencode --yes` after user approval.
- Name exact touched test files (one command per line) in briefs because the model sandbox stops individual shell commands at 120 seconds, and warm offline `uv` dependencies with `<project>/harness/warm_cache.sh`.
- Run `local-build.sh run`, `verify`, and `qualify` with default open timing; pass `--timeout` when the user specifically requests a clock limit.
- Run long operations (`fetch --yes`, `swap in`, `check`, large `serve`, `engine build --yes`, `setup --apply --yes`) in the background and wait for completion.
- Start and stop managed servers through `local-build.sh serve` and `local-build.sh stop`; attach external Strata servers on `127.0.0.1`.
- Treat GGUF quant labels as weight encoding, and use `useful_ctx` from the registry row as the prompt limit.
- **Seat state:** inspect the seat after a failed capture, then call `local-build.sh reset` when ready for the next run.
- **Registry check:** read measured numbers from `profiles --name <profile>`, `<project>/config/registry/<card>.<mode>.json`, or `<project>/docs/catalogue.html`; treat `<project>/docs/src/catalogue.md` as operating notes and ruled-out entries.

## Read when needed

- [SETUP.md](SETUP.md) — first-time host configuration and removal.
- [references/commands.md](references/commands.md) — complete command reference, state table, and approvals.
- [references/qualify.md](references/qualify.md) — qualification jobs, `.strata.json` configs, `<out>.todo.md`, and `strata-prep`.
- [references/engine-labels.md](references/engine-labels.md) — meanings of `engine_label` values from `menu` or `models`.
- `<project>/docs/src/running.md` — run specifications (`--spec`), `fetch`, `swap`, engine builds, Strata, and seat locks.
- `<project>/docs/src/profiling.md` — `qualify start`, exported rows, and `useful_ctx`.
- `<project>/docs/src/catalogue.md` — operating notes and rejected models or settings.
