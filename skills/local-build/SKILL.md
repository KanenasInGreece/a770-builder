---
name: local-build
description: >-
  Use this skill for local models on this machine's Intel Arc GPU: setting up or removing the local builder on this
  machine; delegating a bounded, well-specified coding task to a local builder (a ruled change to named files, tests from
  a specification, a read too large for your window, or standing in when online agents are down or rate-limited) and
  verifying its patch; profiling or qualifying a model unattended on llama.cpp, vLLM, SGLang or Strata; finding out what
  the card can run, which profiled models are not downloaded and which downloaded weights have no profile; and serving,
  benchmarking, checking or stopping that model server. Use it even if the user only says "run it locally", "set up the
  local builder" or "will this model work on my Arc". Not for design decisions, a live checkout, a second OS account on
  this host, hosted model APIs, or models on other machines or non-Intel GPUs.
---

# local-build

Run commands as `bash <skill-dir>/scripts/local-build.sh <command>`, where `<skill-dir>` holds this file and `<project>` is the checkout `version` prints.

On an unknown host, run `doctor` first. Run `status --repo <repo>` before `run` or `serve` to check the live server, VRAM against `A770B_VRAM_CAP_GIB`, locks, seat HEAD parity with that repo, and whether the seat (`A770B_SEAT`, the standalone clone the model edits) is clean. The `A770B_*` names are historical. They apply to whichever Intel Arc card `A770B_CARD` selects.

**Unconfigured host or removal:** load [SETUP.md](SETUP.md) only when the user asks to set up or remove `local-build`, or when the host was never set up: `models` prints `card: (not set)`, `status` prints `no builder card set (A770B_CARD)`, or a command stops with `project not found` or `uv is not on PATH`. Any other `MISSING` line from `doctor` (even when it exits `1` with `host not configured`) is a gap to fix by following the line itself, not a reason to run setup; still ask the user first if fixing it clones, downloads, edits `builder.env` or sets an override.

## Act without asking

Do these without asking:

- Read-only (changes no settings and downloads nothing, though `status`, `doctor`, `profiles` and `fetch` may create empty `$A770B_DATA/logs` and `$A770B_DATA/results` folders): `models`, `menu`, `report`, `status`, `doctor`, `profiles --name <profile>`, `fetch` without `--yes`, `engine build <recipe> --plan`, `setup` (or `setup --plan`), `uninstall` without `--yes`.
- `run` the profile already loaded, when the seat lock allows it.
- On an idle card (`menu` top-level `state` is `cold`), start a profile whose `state` is `ready`.
- `swap in <profile>` (copies storage into the working directory; never downloads).

Ask the user first:

- Any download, clone, pull, build or install: `fetch --yes`, `engine build` or `engine update` with `--yes`, `setup-opencode --yes`, `setup --apply --yes`, cloning the project or seat repo.
- Removing setup files (`uninstall --yes`) or working weights (`swap out <name> --yes`).
- Replacing a loaded model (`--replace`, or any switch that stops a different model).
- `qualify` (takes the card for hours).
- Raising the VRAM cap or ubatch, or setting `A770B_VRAM_CAP_GIB`.
- Editing `builder.env`, setting variables in a compose env file, `use`, changing `A770B_SWITCH`, or passing `--override-lock`, `--override-check` or `--accept-build`.
- Applying a captured patch to the user's repository (show the patch first).

A calling agent must not set or override `A770B_SWITCH` or `A770B_SEAT_PROFILE` in the environment. The environment outranks `builder.env`.

## Choose the job

| You want to | Go to |
|---|---|
| Set up an unconfigured host or remove setup | [SETUP.md](SETUP.md) |
| Hand a coding task or large read to a local model | [Delegate a task](#delegate-a-task) |
| Measure a model so it can earn a profile | [Qualify a model](#qualify-a-model) |
| See what can run here, or what is missing | `models` (short list), then `report` for grouped causes |
| Control the server, weights or engines | [Commands](#commands) |

## State, then the next command

Choose only a row whose `state` is `ready`, and follow the `models` row's `Next:` line. `menu` top-level `state` is `ready` when a server is loaded and `cold` when idle; individual rows in `ready`, `also` or `slice` can still be `needs engine` or `downloadable`, so read each row's `state`. `fitness.reading` and `fitness.drafting` are `not measured` on every row—do not use them to choose.

| Row `state` | Next step |
|---|---|
| `ready` | Serve or run it (ask first if replacing a different loaded model). |
| `in storage` | `swap in <profile>` when there is room. |
| `downloadable` | Absent from the configured directories. Check the `store:` line in `models` first. When `store: (not set)` and the weights may already exist in storage, ask before setting `A770B_MODEL_STORE`. Do not ask for `fetch --yes` until that is settled. Otherwise `fetch <profile>` (plan only, exits `2`), then `--yes` after a yes. |
| `needs engine` | For any profile that needs an engine, including one the user named, run `engine build <recipe> --plan` (read-only). Then offer building with `--yes`, fixing the pin named in `Next:`, or switching to another profile whose engine is already usable. |
| `needs check` | Follow `Next:` (`check`, or after a failed check the tested build or `serve --override-check`). `check` takes the card. |
| empty `menu` | `slice`, `ready` and `also` are empty, or `note` is set. Read `note`; never invent a profile. |
| needs the user | `not downloadable` or `does not fit`. Stop and ask. |

Any other state (`not eligible`, `qualify only`) is explained in `reasons`. Use ~4 characters per token as a rough rule for English and less for code; the row's `useful_ctx` is the limit.

## Commands

| Command | What it does |
|---|---|
| `doctor` | Host, card, registry and seat checks. Host gaps exit `1` (`host not configured`); missing weights are `info` and exit `0`. |
| `status [--repo <dir>]` | Server, `/health`, VRAM against cap, locks, active run, seat HEAD and branch, and set seat lock or `A770B_SWITCH` with source. `--repo` compares that HEAD with the named repository. |
| `report [--json]` | Usable engines, runnable profiles, missing weights and unprofiled weights. Starts, writes and downloads nothing. |
| `menu` | Eligible profiles as JSON with `needs` and `state`. Creates nothing. |
| `models [--json]` | Each profile's `state`, `reasons`, `store:`, window, and 8k speed. Run this before `profiles`; why a row is `ready` is in `<project>/docs/src/running.md`. |
| `profiles [--name <profile>]` | One registry row with `use_for` and warnings. Without `--name` it prints thousands of lines. |
| `setup [--plan \| --apply --yes] [--engines a,b] [--models DIR[:DIR...]] [--store DIR[:DIR...]] [--download-dir DIR] [--refuse PATH[:PATH...]] [--seat-repo DIR] [--json]` | Read-only plan (`setup` or `--plan`, exits `0`); `--apply` without `--yes` prints the plan and exits `2`. Apply writes config, writes `compose/*.env` only for container engines named with `--engines` (`llama-vulkan`, `llama-sycl`, `vllm`, `vllm-exl3`, `sglang`), builds chosen engines, installs OpenCode 1.19.6 if needed and warms the `uv` cache; never runs `sudo`. |
| `uninstall [--yes]` | Without `--yes`, prints what setup recorded to remove or keep and exits `2`, or `0` with `nothing setup recorded`. With `--yes`, removes only matching setup-owned items. |
| `run [<seat>] <brief.md> --profile <profile> [--spec <spec.json>] [--timeout <s>] [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` | Start or switch, run in sandbox, capture and reset seat. Checks seat lock once profile is known; never downloads OpenCode. |
| `run ... --base-url http://127.0.0.1:<port>/v1 --served-model-name <id> [--engine strata]` | Same against a server you manage; starts and stops nothing. Pass `--profile`. |
| `verify <label_or_patch> [<seat>] [--test "<cmd>"] [--timeout <s>]` | Apply the patch to a clean seat and run tests in the sandbox with no model. |
| `serve <profile> [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` · `stop` | Start or switch · stop. `A770B_SWITCH=ask` needs `--replace` to replace another model; `never` refuses. A differing build needs `--accept-build`, passing `check` or `--override-check`. |
| `bench <profile> [--pp <sizes>] [--override-lock] [--replace] [--dry-run]` | Serve, then measure speed (`--dry-run` prints the command only). Lock and switch rules match `serve`. |
| `use [<profile> \| --clear]` | Show, set or clear the seat lock (with its source). |
| `stop-run` | End the run in progress safely by its own pid. |
| `reset [<seat>]` | Discard every uncommitted and ignored file in the seat. |
| `qualify start\|status\|wait\|result\|export\|stop\|list` | Profile a model in a detached job. |
| `engine list [--json]` · `engine build <recipe> [--build tested\|latest\|<id>] [--yes] [--plan] [--sycl-target <t>]` · `engine update <recipe> [--yes] [--plan] [--sycl-target <t>]` | List, pull or build one recipe. `--plan` exits `0`; without `--yes` prints plan and exits `2`. Without `--build`, llama.cpp recipes take `latest` (others take `tested`); to match a profile's measured build, name it with `--build`. After a later container build (`llama-vulkan`, `llama-sycl`, `vllm`, `vllm-exl3`, `sglang`), run `setup --apply --yes --engines <recipe>` (after a yes) to write its `compose/*.env`. |
| `check <profile> [--accept-build]` | Load, tool call, one sandboxed file, depth, then 8k speed (speed never fails the check; `--override-check` is refused). |
| `fetch <profile> [--yes]` | Plan download (exits `2`); downloads only with `--yes`. |
| `setup-opencode [--yes]` | Without `--yes`, prints archive, URL, unknown size and destination (exits `2`). Installs OpenCode 1.19.6 only with `--yes`. |
| `swap in <profile\|name>` · `swap out <name> --yes` | Copy storage into working dir when room fits; remove working copy only with `--yes` when storage matches. |
| `version` (or `--version`) · `check-update` | Skill and project versions · check GitHub once for a newer release. |

There is no default profile: `serve` and `bench` require `<profile>`, and `run` requires `--profile` or `"profile"` in `--spec`. On an engine-lock error, never delete the lock to get past it.

`fetch`, `swap in`, `check`, `serve` of a large model, `engine build` and `setup --apply --yes` (with engines) take minutes: run them in the background and wait so a short tool timeout does not kill work half done.

## Delegate a task

1. Before dispatch, run the read-only pair `status --repo <repo>` and `models` (and `doctor` on an unknown host). Collect every blocker — an unset store, a stale seat, an engine build or pin, a weight fetch, a lock or switch override — and ask the user once, in one prompt. Check seat freshness with `status --repo <repo>`. Ask before refreshing a stale seat (`git fetch` and fast-forward, or a re-clone) or cloning a new seat. Put the user's repository in the seat: make a standalone clone (`git clone --no-hardlinks <repo> <seat>`, default `A770B_SEAT`) only after a yes; never use a live checkout or linked worktree.
2. Write the brief: name exact files (never directories), the exact test command and a stop condition (`<project>/briefs/TEMPLATE.md`). If the change has no test file, name a sandbox-allowed read-only check (such as `grep`, `python3 -m py_compile <file>` or `node --check <file>`) and never follow a failing check with `echo` or anything that exits `0`.
3. Run `local-build.sh models`, then `local-build.sh menu`. `models` shows `state`, window, and 8k speed for a first cut. `profiles --name <profile>` or `menu` gives the full row. Read `<project>/docs/src/catalogue.md` before choosing a model or setting (operating notes and rejected models/settings; its profile table is only a generated placeholder—read measured figures from `profiles --name <profile>`, `<project>/config/registry/<card>.<mode>.json` or `<project>/docs/catalogue.html`). Pick a `ready` row matching `use_for`, useful window and speed. Do not ask again for a blocker already named in the one prompt from step 1.
4. Dispatch (omitting `<seat>` uses `A770B_SEAT`): `bash <skill-dir>/scripts/local-build.sh run <brief.md> --profile <profile>`. Capture lands at `$A770B_DATA/results/<label>.task.md` and `$A770B_DATA/results/<label>.patch` (full tracked diff plus new regular files; any model-made symlink is named in `<label>.task.md` and left out of the patch).
5. Confirm with `bash <skill-dir>/scripts/local-build.sh verify <label>` (pass `--test "<cmd>"` when the patch touches no `test/*.py` or `tests/*.py` file and there are no hidden tests). Read the capture, test output and `$A770B_DATA/results/<label>.patch`, and show the patch to the user. Only after a yes, compare `git -C <repo> rev-parse HEAD` with `git -C <seat> rev-parse HEAD`. When they differ, stop. Tell the user the target repo moved since the seat commit. Check whether `git -C <repo> apply --check` applies cleanly, or ask whether to refresh the seat and re-run. Never force-apply silently. When they match, run `git -C <repo> apply --check <patch>` followed by `git -C <repo> apply <patch>`.

Judge results by the capture and `verify`, never by an exit code or the model's own test line.

**Time and spec.** A run is never failed for taking long: `run`, `verify` and `qualify` set no clock of their own (a `qualify` watchdog stops stalled kit stages); omit `--timeout` and spec `"timeout"` unless the user asks for one, and end hangs with `stop-run`, `stop` or `qualify stop <job>`. Read `<project>/docs/src/running.md` ("Run specification") before passing `--spec`; CLI flags win over spec keys and a spec cannot lower the sandbox floor.

## Qualify a model

`qualify` serves, measures and runs the coding kit in a detached job that survives caller exit. Agree timing first; it never adds a profile (verdict is always `needs-review`).

1. Name a registry profile, a GGUF with `--ctx`, a tokenizer and `--backend vulkan|sycl`, or a candidate file outside the project with `--profiles-file` (see `<project>/docs/src/profiling.md`).
2. Check with `--dry-run`, then start without it (`start` prints job id and directory):

   ```bash
   bash <skill-dir>/scripts/local-build.sh qualify start --engine <llama|llama.cpp|vllm|sglang|strata> --model <name> --dry-run
   ```

3. Monitor with `qualify status [job]`, `qualify list` or `qualify wait <job>` (`--timeout <s>` limits only the wait, exit `124`).
4. `qualify result <job>`: exit `0` finished, `3` running, `4` failed/stopped/lost (`--json` exits `4` until `result.json` exists).
5. `qualify export <job> [--out <file>]` writes a row with human-filled fields (`--out` must be outside the project).

## Lock versus a user request

The seat lock (`use <profile>`) binds `run`, `serve` and `bench`, not `fetch`, `swap` or `check`, and refuses another profile before the card is taken. `--override-lock` lets one command proceed, but never skips an unreadable lock or stands in for `--yes`. Because the code does not record who asked, always ask the user before passing `--override-lock`.

## Rules and gotchas

- **Seat and host:** always use a standalone clone as the seat—never a live checkout or linked worktree (refused, as are paths in `A770B_REFUSE`). One operator per host (the account owning Docker and the card); never install for another OS account or put a service user in `docker`.
- **Caps, processes and speculation:** never raise the card mode's VRAM cap or ubatch (`-ub 512`) by hand; never kill by process name (`bwrap` is also every Flatpak app); use speculative decoding only as measured for the exact model artifact, engine build, backend and card (qualify new combinations under the mode's cap).
- **Seat resets:** a successful run resets the seat afterwards, so nothing of yours survives there; any uncommitted or ignored file blocks a run (`reset` clears it). If capture fails, the seat is left intact—inspect it before `reset`.
- **Sandbox and tests:** the model's shell stops a command after 120 seconds by default, so name only touched test files (one command per line) and run the full suite yourself after review. The sandbox runs `uv` offline; uncached packages fail until `<project>/harness/warm_cache.sh` warms the cache.
- **OpenCode:** a missing OpenCode 1.19.6 fails `run` offline and names `setup-opencode --yes`; `A770B_OPENCODE_FETCH` installs nothing. Non-TTY shells must run `opencode run < /dev/null`.
- **Verification and serving:** never `verify` a `qualify` kit label on the default seat, and never start the server with `docker compose` yourself. A GGUF quant names weight encoding only, and decode speed does not set the useful window.
- **Backends and Strata:** with the engine omitted, `vulkan` and `sycl` mean llama.cpp and `vllm` and `sglang` mean themselves. Attached Strata requires `127.0.0.1`.

## Read when needed

- [SETUP.md](SETUP.md): first-time setup on an unconfigured host or removing setup.
- [references/engine-labels.md](references/engine-labels.md): when `menu` or `models` shows `engine_label`.
- `<project>/docs/src/running.md`: before `--spec` ("Run specification"), `fetch --yes`, `swap`, `engine build --yes`, Strata, a seat lock or a refused spec.
- `<project>/docs/src/profiling.md`: before `qualify start`, adding an exported row or interpreting `useful_ctx`.
- `<project>/docs/src/prerequisites.md`: when `doctor` reports missing host packages or tools.
- `<project>/AGENTS.md`: when running the measuring ladder by hand.
- `<project>/kit/PROFILE.md`: when filling or interpreting registry fields.
- `<project>/docs/src/catalogue.md`: required before choosing a model or setting (operating notes and rejected models/settings; its profile table is only a generated placeholder—read measured figures from `profiles --name <profile>`, `<project>/config/registry/<card>.<mode>.json` or `<project>/docs/catalogue.html`; history is in `<project>/docs/src/measurements.md`).
