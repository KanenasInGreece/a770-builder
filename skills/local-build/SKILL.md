---
name: local-build
description: >-
  Use this skill for local models on this machine's Intel Arc GPU: delegating a bounded, well-specified coding task to a
  local builder (a ruled change to named files, tests from a specification, a read too large for your window, or standing
  in when online agents are down or rate-limited) and verifying its patch; profiling or qualifying a model unattended on
  llama.cpp, vLLM, SGLang or Strata; finding out what the card can run, which profiled models are not downloaded and
  which downloaded weights have no profile; and serving, benchmarking, checking or stopping that model server. Use it
  even if the user only says "run it locally" or "will this model work on my Arc". Not for design decisions, a live
  checkout, a second OS account on this host, hosted model APIs, or models on other machines or non-Intel GPUs.
---

# local-build

Run the script as `bash <skill-dir>/scripts/local-build.sh <command>`; `<skill-dir>` is the folder holding this file.
`<project>` is the project checkout that `version` prints; the pages cited below as `<project>/docs/src/...` are there.

On an unknown host run `doctor` first. Run `status` before `run` or `serve`: it shows the live server, the VRAM cap
(`A770B_VRAM_CAP_GIB`), the locks and whether the seat is clean. The seat is the clone the local model edits (default
`A770B_SEAT`).

## Act without asking

Do these without asking:

- Read-only: `models`, `menu`, `report`, `status`, `doctor`, `profiles --name <profile>`, `fetch` without `--yes`, `engine build <recipe> --plan`.
- `run` the profile that is already loaded, when the seat lock allows it.
- On an idle card (`menu` top-level `state` is `cold`), start a profile whose `state` is `ready`.
- `swap in <profile>` copies storage into the working directory. It does not download.

Ask the user first:

- Any download, pull or build: `fetch --yes`, `engine build` or `engine update` with `--yes`, `setup-opencode --yes`.
- Replacing a loaded model (`--replace`, or any switch that stops a different model).
- `qualify`.
- Raising the VRAM cap or ubatch.
- Set variables in a compose env file.
- `--override-lock`.
- `use`, or any change to `A770B_SWITCH`.

A calling agent must not set or override `A770B_SWITCH` or `A770B_SEAT_PROFILE` in the environment. The environment outranks `builder.env`.

## Choose the job

| You want to | Go to |
|---|---|
| Hand a coding task or a large read to a local model | [Delegate a task](#delegate-a-task) |
| Measure a model so it can earn a profile | [Qualify a model](#qualify-a-model) |
| Know what can run here, or what is missing | `models`, then `report` if you need the groups |
| Handle the server itself | [Commands](#commands) |

Run `models` first. It is a short list. `profiles` with no `--name` prints the whole registry, thousands of lines. `report` lists usable engines, profiles that can run now, missing weights and unprofiled weights. It starts, writes and downloads nothing. Why a row is `ready` is only in `<project>/docs/src/running.md` (Commands, `models`). Read it when a row is not `ready`.

## State, then the next command

Choose only a row whose `state` is `ready`. Follow the models row's `reasons` line that starts with `Next:`.

`menu`'s top-level `state` `ready` means a server is loaded now. `cold` means none is. A row in `ready`, `also` or `slice` can still be `needs engine` or `downloadable`. Read that row's `state`. `fitness.reading` and `fitness.drafting` are `not measured` on every row. Do not use them to choose.

| State | What to do |
|---|---|
| `ready` | Serve or run it. Without asking, only when it is the loaded model, or when `menu` is `cold`. Replacing a different loaded model needs a yes. |
| `in storage` | `swap in <profile>`. Copies into the working directory when there is room. Does not download. |
| `downloadable` | `fetch <profile>` prints the plan and exits 2. Downloads nothing. `--yes` needs a yes. |
| `needs engine` | Follow `Next:`. A pull or a build needs a yes. `engine build <recipe> --plan` prints the plan and exits 0. |
| `needs check` | Follow `Next:`. That is `check`, or after a failed check the tested build or `serve --override-check`. `check` takes the card. |
| empty `menu` | `slice`, `ready` and `also` are empty, or `note` is set. Read `note`. Do not invent a profile. |
| needs the user | `not downloadable` or `does not fit`. `Next:` says to set a model path, or that none applies. Stop and ask. |

Any other `state`, including `not eligible` and `qualify only`, is named in `reasons`. `qualify` needs a yes. About 4 characters per token is a rule of thumb for English text, and less for code. The row's `useful_ctx` is the limit.

## Commands

| Command | What it does |
|---|---|
| `doctor` | host, card, registry and seat. A host gap exits 1. Missing weights are `info` and exit 0 |
| `status` | server, health, VRAM against the cap, locks, active run, seat. A set seat lock or `A770B_SWITCH` is printed with its source |
| `report [--json]` | engines, runnable profiles, missing weights, unprofiled weights. Starts, writes and downloads nothing |
| `menu` | eligible profiles for this card and mode. Top-level `ready` means loaded now; `cold` means idle. Each row has `needs` and `state`. Creates nothing |
| `models [--json]` | each profile's `state` and `reasons`. Run this before `profiles`. The `ready` rule is in `<project>/docs/src/running.md` |
| `profiles [--name <profile>]` | one registry row, with `use_for` and warnings. Without `--name` it prints the whole registry |
| `run [<seat>] <brief.md> --profile <profile> [--spec <spec.json>] [--timeout <s>] [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` | start or switch, run in the sandbox, capture, reset the seat. The seat lock is checked once the profile is known. OpenCode is not downloaded. A missing OpenCode 1 binary names `setup-opencode --yes` |
| `run ... --base-url http://127.0.0.1:<port>/v1 --served-model-name <id> [--engine strata]` | the same against a server you manage. Nothing is started or stopped. Pass `--profile` |
| `verify <label_or_patch> [<seat>] [--test "<cmd>"] [--timeout <s>]` | apply the patch to a clean seat and run its tests, with no model |
| `serve <profile> [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` · `stop` | start or switch · stop. The seat lock is refused before the card is taken. `ask` needs `--replace` to stop a different loaded model. `never` refuses that. A differing build needs `--accept-build`, a passing `check`, or `--override-check` |
| `bench <profile> [--pp <sizes>] [--override-lock] [--replace] [--dry-run]` | serve, then measure speed. The lock and switch rules match `serve`. `--dry-run` only prints the command |
| `use <profile>` or `use --clear` | lock `run`, `serve` and `bench` to one profile, or clear it. Alone, `use` prints the lock and its source. Ask first |
| `stop-run` | end the run in progress |
| `reset [<seat>]` | discard every uncommitted and ignored file in the seat |
| `qualify start\|status\|wait\|result\|export\|stop\|list` | profile a model in a detached job. Ask first |
| `engine list [--json]` · `engine build <recipe> [--build tested\|latest\|<id>] [--yes] [--plan] [--sycl-target <t>]` · `engine update <recipe> [--yes] [--plan] [--sycl-target <t>]` | list, or pull or build one recipe. `--plan` exits 0. Without `--yes` the plan is printed and the command exits 2. Nothing is pulled or built until `--yes` |
| `check <profile> [--accept-build]` | load, one tool call, one sandboxed file, depth, then 8k speed. Speed never fails the check. `--override-check` is refused |
| `fetch <profile> [--yes]` | print the plan and exit 2. Download only with `--yes`, after a yes |
| `setup-opencode [--yes]` | install OpenCode 1.19.6 only with `--yes`. Without it, print the archive, the URL, that the size is not known, and the destination |
| `swap in <profile\|name>` · `swap out <name> --yes` | copy storage into the working directory when there is room; remove the working copy only with `--yes`, and only when storage matches |
| `version` (or `--version`) · `check-update` | versions of this copy and the project · ask for a newer release |

There is no default profile: `serve` and `bench` take one, and `run` needs `--profile` or `"profile"` in the spec. Detail is in `<project>/docs/src/running.md`. Read "Downloading and placing weights" before `fetch --yes` or `swap`, and "Engine recipes" before `engine build --yes`. On an engine-lock error, do not delete the lock to get past the error.

`fetch`, `swap in`, `check`, `serve` of a large model and `engine build` take minutes. Run them in the background and wait for the result. A two-minute tool timeout can kill a copy half done.

## Delegate a task

1. Write the brief: name the exact files (never directories), the exact test command, and a stop condition
   (`<project>/briefs/TEMPLATE.md`).
2. Run `local-build.sh models`, then `local-build.sh menu`. Take a row whose `state` is `ready`. Match the brief to that row's `use_for`, useful window and speed. `profiles --name` gives the full `use_for`.
3. Dispatch. With no `<seat>` the default seat is used; to smoke-test that seat, pass the brief alone.

   ```bash
   bash <skill-dir>/scripts/local-build.sh run <brief.md> --profile <profile>
   ```

   The capture is `$A770B_DATA/results/<label>.task.md` and `<label>.patch`.
4. Confirm, then read the capture, the patch and the tests it ran:

   ```bash
   bash <skill-dir>/scripts/local-build.sh verify <label>
   ```

Judge the result by the capture and `verify`, never by an exit code or the model's own test line.

**Time.** A run is never failed for taking long: `run`, `verify` and `qualify` set no clock of their own, though the
`qualify` watchdog still stops a kit stage that makes no progress. `--timeout` or a spec `"timeout"` is an optional limit
that you choose; leave it out unless the user asks for one. To end something that hangs, use `stop-run`, `stop` or `qualify stop <job>` (`<project>/docs/src/running.md`, "Time limits").

A spec is optional. A flag wins over a spec key, and a spec cannot lower the sandbox's floor. Read `<project>/docs/src/running.md` ("Run specification") before `--spec`, and when a spec is refused.

## Qualify a model

`qualify` serves the model, measures it and runs the coding kit, in a job that continues after you exit. It takes the
card for hours, so agree the timing with the user. It never adds a profile; its verdict is always `needs-review`.

1. Name a registry profile, or a GGUF with `--ctx`, a tokenizer and `--backend vulkan|sycl`, or a candidate file outside the project with `--profiles-file`. Read `<project>/docs/src/profiling.md` for which combination applies.
2. Check the plan with `--dry-run`, then start without it. `start` prints the job id and its directory.

   ```bash
   bash <skill-dir>/scripts/local-build.sh qualify start --engine <llama|llama.cpp|vllm|sglang|strata> --model <name> --dry-run
   ```

3. `qualify status [job]`, `qualify list` or `qualify wait <job>`. `wait --timeout <s>` limits only the wait (exit 124).
4. `qualify result <job>`: exit 0 finished, 3 still running, 4 failed, stopped or lost. With `--json`, exit 4 until `result.json` exists.
5. `qualify export <job> [--out <file>]` writes a row and the fields a person must fill. `--out` must be outside the project.

Read `<project>/docs/src/profiling.md` before `qualify start` and before adding an exported row.

## Lock versus a user request

The seat lock binds `run`, `serve` and `bench`. It does not bind `fetch`, `swap` or `check`.

`use <profile>` writes the lock. A different profile is refused before the card is taken. `--override-lock` lets that one command continue. It does not skip a lock that cannot be read, and it does not stand in for `--yes`.

The code accepts the flag from whoever runs the command. It does not record who asked. Ask the user before you pass it. Where the lock is stored is in `<project>/docs/src/running.md` (Seat lock, under Paths, server, key and gates).

## Rules

- **Always:** use a standalone clone as the seat; judge by the capture and `verify`; end a run with `stop-run`; put the
  files, the exact test and a stop condition in the brief. One operator per host: the account that owns Docker and the card.
- **Ask first:** see [Act without asking](#act-without-asking). Respect a seat lock and `A770B_SWITCH`.
- **Never:** a live checkout or a linked worktree as the seat; raise the card mode's VRAM cap or ubatch (`-ub 512`) by
  hand; kill by process name (`bwrap` is also every Flatpak app); install this skill for another OS account or put a
  service user in `docker`. The script refuses a linked worktree and any path listed in `A770B_REFUSE`.
- **Speculative decoding:** use only the setting measured for the exact model artifact, engine build, backend and card.
  Qualify a new combination under the mode's cap.

## Gotchas

- A run resets the seat afterwards, so nothing of yours survives there. A seat with any uncommitted or ignored file is
  refused before a run; `reset` clears it.
- If the capture fails, the seat is left as it is. Inspect it before `reset`.
- The model's shell stops a command after 120 seconds by default. Name only the touched test files, one command per line. Run the full suite yourself after reviewing the patch.
- The sandbox always runs `uv` offline. A test that needs an uncached package fails until `<project>/harness/warm_cache.sh` has warmed the cache.
- A missing OpenCode 1.19.6 fails `run` offline and names `setup-opencode --yes`. `A770B_OPENCODE_FETCH` does not install anything. A shell with no terminal must run `opencode run < /dev/null`.
- Do not `verify` a `qualify` kit label on the default seat. Do not start the server with `docker compose` yourself.
- A GGUF quant names the weight encoding only. Decode speed does not set the useful window (`<project>/docs/src/profiling.md`, "The usable window").
- With the engine omitted, `vulkan` and `sycl` mean llama.cpp, and `vllm` and `sglang` mean themselves. Read `<project>/docs/src/running.md` ("Managed native Strata") before Strata. An attached Strata server needs 127.0.0.1.

## Read when needed

- `references/engine-labels.md`: when a row shows `engine_label`.
- `<project>/docs/src/running.md`: before `fetch --yes`, `swap`, `engine build --yes`, a seat lock, or a refused spec.
- `<project>/AGENTS.md`: when running the measuring ladder by hand.
- `<project>/kit/PROFILE.md`: when filling or interpreting registry fields.
- `<project>/docs/src/catalogue.md` and `<project>/docs/src/measurements.md`: before a model or setting, for rejections and history.
- `<project>/docs/src/prerequisites.md`: when `doctor` reports something missing.
