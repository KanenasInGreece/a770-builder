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

## Choose the job

| You want to | Go to |
|---|---|
| Hand a coding task or a large read to a local model | [Delegate a task](#delegate-a-task) |
| Measure a model so it can earn a profile | [Qualify a model](#qualify-a-model) |
| Know what can run here, or what is missing | `report` (add `--json` to parse it), or `models` for each row's state |
| Handle the server itself | [Commands](#commands) |

`report` lists which engines are usable on this host and why not, the profiles that can run now, the profiled models
whose weights are not downloaded, and the downloaded weights no profile names. A profile whose engine recipe belongs
to another backend says that recipe was ignored and names both backends. `models` and `menu` use that same per-row
check. A row is ready only when the check would call it runnable: `docker image inspect` finds the image serve would
start, a Strata config is one serve accepts, and the device variables serve needs are set. When docker cannot be
asked, the row is not ready. The env file is the `.env` beside that backend's compose file, the same path
`select_serve_envelope` assigns. An `A770B_COMPOSE_ENV_FILE` already set does not replace the other backends. Each
reason is one line. Unset variables of one env file share that line. It starts, writes and downloads nothing. What only a start can show is left to `doctor` and `serve`.

## Commands

| Command | What it does |
|---|---|
| `doctor` | one line per host, card, registry and seat check. A host gap exits 1 (`host not configured`). Weights that are not downloaded are an `info` line and the command still exits 0. `fetch` is suggested only when that profile's artifact can be fetched |
| `status` | server, health, VRAM against the cap, locks, active run, seat. When a seat lock or `A770B_SWITCH` is set, each is printed with the lock's source |
| `report [--json]` | engines, runnable profiles, missing weights, unprofiled weights. A private registry is named by its file name. Each reason is one line. Unset variables of one env file share that line. The env file is the `.env` beside that backend's compose file. It runs `docker image inspect` and starts nothing |
| `menu` | eligible profiles: ready on the live server, or needing a reload; the cold list when none is up. A loaded profile that misses the task bar stays, labelled `loaded, not eligible`. Each row adds `needs` and `state`. `ready`, `also` and `slice` stay. Readiness is the same per-row check as `report`. Reads the live image with `docker ps` and `docker inspect`, may run `docker image inspect`, and creates nothing |
| `models [--json]` | each profile's state for this card and mode, with `reasons` that name the next command. `not eligible`, then `does not fit`, then `needs engine`, then the rest. No usable engine stays `needs engine` when the weights are also absent. `engine build` is the next command only when no image and no build exist. A missing setting names the variable and the file. Docker not answering says to start docker. An image that is not local, or one serve refuses, follows that image's source: `env` says to pull it or unset the variable, and a pull is the user's decision; `lock` says `local-build.sh engine build <recipe> --build <active>`; `row` or `legacy` says `engine build <recipe>` or to correct the pin, and names where the pin is. When a setting and the image are both missing, that line names both. A missing device setting stays `needs engine`. A refused Strata config says none applies. A `does not fit` row says none applies and does not suggest `serve`. `ready` is the same per-row result as `report`. A failed check names the tested build or `serve --override-check`, not `check`. A file outside every configured directory is not called a working directory. An estimate of fit only reports and does not refuse. Weights no profile names are `qualify only`, with the path and `qualify start`. A private registry is named by its file name |
| `profiles [--name <profile>]` | full registry rows, with `use_for` and warnings |
| `run [<seat>] <brief.md> --profile <profile> [--spec <spec.json>] [--timeout <s>] [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` | start or switch the server, run the task in the sandbox, capture, reset the seat. A seat lock is refused before OpenCode once the profile is known. OpenCode is selected before the seat is touched and is not downloaded. A missing 1.19.6 binary fails first and names `setup-opencode --yes`. The build gate matches `serve`. The kit builder passes `--measure`. When that skips a refusal, the label says the gate was skipped and names a failed check that was passed over |
| `run [<seat>] <brief.md> --profile <profile> --base-url http://127.0.0.1:<port>/v1 --served-model-name <id> [--engine strata]` | the same against a server you manage; nothing is started or stopped |
| `verify <label_or_patch> [<seat>] [--test "<cmd>"] [--timeout <s>]` | apply the patch to a clean seat and run its tests, with no model |
| `serve <profile> [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` · `stop` | start or switch the server · stop it. Another locked profile is refused before the card is taken. `A770B_SWITCH=ask` needs `--replace` to replace a loaded model. `never` refuses that. A differing build is refused until it is accepted, `check` passes, or `--override-check` is passed. `--measure` is how qualify serves and how the kit's reviewer serves. It is not refused. When it skips a refusal, the label says the gate was skipped and names a failed check that was passed over |
| `bench <profile> [--pp <sizes>] [--override-lock] [--replace] [--dry-run]` | serve, then measure speed with llama-benchy; the seat lock and switch policy match `serve`; `--dry-run` only prints the command |
| `use <profile>` or `use --clear` | lock `run`, `serve` and `bench` to one profile of the active registry, or clear that lock. `use` alone prints the lock and its source |
| `stop-run` | end the run in progress |
| `reset [<seat>]` | discard every uncommitted and ignored file in the seat |
| `qualify start\|status\|wait\|result\|export\|stop\|list` | profile a model in a detached job |
| `engine list [--json]` · `engine build <recipe> [--build tested\|latest\|<id>] [--yes] [--plan] [--sycl-target <t>]` · `engine update <recipe> [--yes] [--plan] [--sycl-target <t>]` | list the catalog and the lock, or pull or build one recipe; detail in `<project>/docs/src/running.md` ("Engine recipes") |
| `check <profile> [--accept-build]` | load, a streamed tool call the model chooses, one sandboxed file, content-only depth, then 8k speed. Speed never fails the check. When every probe passed and only the lock write failed, that step is `record`. The record is in `engines.lock.json`. `--override-check` is refused here |
| `fetch <profile> [--yes]` | print the download plan; download the profile's weights only with `--yes` |
| `setup-opencode [--yes]` | install pinned OpenCode 1.19.6. Without `--yes`, print the archive, the URL, that the size is not known, and the destination, and download nothing. `A770B_OPENCODE_FETCH` does not install anything |
| `swap in <profile\|name>` · `swap out <name> --yes` | copy storage into the working directory when there is room; remove the working copy only with `--yes`, and only when storage matches |
| `version` (or `--version`) · `check-update` | versions of this copy and the project · ask for a newer release |

There is no default profile: `serve` and `bench` take one, and `run` needs `--profile` or `"profile"` in the spec.
Details of every command, attaching and configuration: `<project>/docs/src/running.md`.

## Delegate a task

1. Write the brief: name the exact files (never directories), the exact test command, and a stop condition
   (`<project>/briefs/TEMPLATE.md`).
2. Pick a profile from `local-build.sh menu`; it lists what is eligible on this machine's card and mode (`A770B_CARD_MODE`:
   `display` or `inference`). Compare the brief's edit scope and the size of the files it names with each row's
   `use_for`, useful window and speed. Take a smaller, faster profile for ordinary edits, tests and reads that fit its
   window, and a larger one when the deliverable is larger than the brief or spans several files. `profiles --name`
   gives the full `use_for`, including what a profile fails.
3. Dispatch. With no `<seat>` the default seat is used; to smoke-test that seat, pass the brief alone.

   ```bash
   bash <skill-dir>/scripts/local-build.sh run <brief.md> --profile <profile>
   ```

   The capture is `$A770B_DATA/results/<label>.task.md` and `<label>.patch` (`A770B_DATA` defaults to `~/local-ai`).
4. Confirm, then read the capture, the patch and the tests it ran:

   ```bash
   bash <skill-dir>/scripts/local-build.sh verify <label>
   ```

Judge the result by the capture and `verify`, never by an exit code or the model's own test line.

**Time.** A run is never failed for taking long: `run`, `verify` and `qualify` set no clock of their own, though the
`qualify` watchdog still stops a kit stage that makes no progress. `--timeout` or a spec `"timeout"` is an optional limit
that you choose; leave it out unless the user asks for one. To end something that hangs, use `stop-run`, `stop` or `qualify stop <job>` (`<project>/docs/src/running.md`, "Time limits").

### Run specification (optional)

```json
{ "profile": "<profile>",
  "card": "Local_Documentation/BUILDER_CARD.md",
  "scope": { "edit": ["src/foo.py", "tests/test_foo.py"] },
  "bash_allow": ["make check"],
  "context": { "definitions_of": ["src/foo.py"] },
  "verify": { "test": "uv run --with pytest python -m pytest -q tests/test_foo.py", "hidden": ["test_foo_hidden.py"] } }
```

`card` is the model's standing instructions (a file in the seat, or `{"text": "..."}`, at most 8000 characters). A
command-line flag wins over a spec key, and a spec cannot lower the sandbox's floor. Read
`<project>/docs/src/running.md` ("Run specification") before using other keys or when a spec is refused.

## Qualify a model

`qualify` serves the model, measures it and runs the coding kit, in a job that continues after you exit. It takes the
card for hours, so agree the timing with the user. It never adds a profile; its verdict is always `needs-review`.

1. Name the model: a registry profile on any engine; or a GGUF under `A770B_MODELS` or `A770B_MODEL_STORE` with `--ctx`, a tokenizer
   (`--tokenizer` or `A770B_TOKENIZER_DIR`) and `--backend vulkan|sycl` (llama.cpp only); or, for a new model on vLLM,
   SGLang or Strata, a candidate row in a file outside the project passed with `--profiles-file`.
2. Check the plan with `--dry-run`, then start without it. `start` prints the job id and its directory.

   ```bash
   bash <skill-dir>/scripts/local-build.sh qualify start --engine <llama|llama.cpp|vllm|sglang|strata> --model <name> --dry-run
   ```

3. Follow it with `qualify status [job]`, `qualify list` or `qualify wait <job>`. `wait --timeout <s>` limits only the
   waiting (exit 124); the job goes on.
4. Read `qualify result <job>`: exit 0 finished, 3 still running, 4 failed, stopped or lost. Those running and finished
   codes apply without `--json`; `--json` (the record) exits 4 while `result.json` does not exist yet, even mid-run.
5. `qualify export <job> [--out <file>]` writes a registry row and a list of the fields a person must fill. `--out` must
   be outside the project.

Read `<project>/docs/src/profiling.md` before starting a job (options, what is checked, the usable window, what to
review) and before adding an exported row to the registry.

## Rules

- **Always:** use a standalone clone as the seat; judge by the capture and `verify`; end a run with `stop-run`; put the
  files, the exact test and a stop condition in the brief. One operator per host: the account that owns Docker and the card.
- **Ask first:** raising a cap. Respect a seat lock and `A770B_SWITCH`. Do not run `use`, pass `--override-lock` or `--replace`, or edit `A770B_SWITCH` unless the user asks. A calling agent must not set or override `A770B_SWITCH` or `A770B_SEAT_PROFILE` in the environment. The environment outranks `builder.env`.
- **Never:** a live checkout or a linked worktree as the seat; raise the card mode's VRAM cap or ubatch (`-ub 512`) by
  hand; kill by process name (`bwrap` is also every Flatpak app); install this skill for another OS account or put a
  service user in `docker`. The script refuses a linked worktree and any path listed in `A770B_REFUSE`.
- **Speculative decoding:** use only the setting measured for the exact model artifact, engine build, backend and card.
  Qualify a new combination under the mode's cap.

## Gotchas

- A run resets the seat afterwards, so nothing of yours survives there. A seat with any uncommitted or ignored file is
  refused before a run; `reset` clears it.
- If the capture fails, the seat is left as it is. Inspect it before `reset`.
- The local model's shell tool stops a single command after 120 seconds by default. Put only the touched test files in
  the brief's test command, one command per line; run the full suite yourself after reviewing the patch.
- The sandbox runs `uv` offline. A test that needs an uncached package fails until the cache is warmed on the host
  (`<project>/harness/warm_cache.sh`).
- A profile run uses OpenCode 1 (qualified at 1.19.6). `A770B_OPENCODE_BIN` selects that binary's directory. When it is
  empty, `PATH` is used, then the harness install. If neither is OpenCode 1, the run fails offline and names
  `local-build.sh setup-opencode --yes`. `A770B_OPENCODE_FETCH` does not install anything. If you
  call `opencode run` yourself from a shell with no terminal, add `< /dev/null`.
- Do not run a bare `verify` over a `qualify` kit label: it uses the default seat and replaces that stage's verdict files.
- Do not start the server with `docker compose` yourself: it skips the profile's arguments and the start checks.
- A GGUF quant label names the weight encoding only. A slow run is often the wrong file or backend, not the wrong model
  family.
- Decode speed does not set a profile's useful window (`<project>/docs/src/profiling.md`, "The usable window").
- A profile names its engine: llama.cpp on the `vulkan` or `sycl` backend, `vllm`, `sglang`, or Strata (engine and
  backend both `strata`). An unserved engine, or a backend that contradicts the engine, is refused. With the engine
  omitted, `vulkan` and `sycl` mean llama.cpp, and `vllm` and `sglang` mean themselves.
- The project ships no SGLang image (`engine build sglang` can build one) and does not package llama-benchy.
  SGLang starts from the profile's `tool_parser` and `reasoning_parser`.
- A profile's model is a GGUF file for llama.cpp, the file or directory a vLLM or SGLang row names, or for managed Strata
  a prepared JSON config whose `model_name` identifies the served model.
- `serve strata-candidate` uses the prepared Strata runtime, config and context from the environment, and works with
  `bench` and `run --profile` too. Read `<project>/docs/src/running.md` ("Managed native Strata") before using Strata.
- An attached Strata server (`--engine strata`) must use numeric loopback and report the requested text model loaded
  with enough context for the profile.
- `check <profile>` records the installed build. It does not download. Speed is printed and does not fail the check. It takes the card lock before it looks for a server, and it stops the server it started. `serve` and `run` refuse a differing build until it is accepted, the check passes, or `--override-check` is passed. A failed check of the build the row was measured on is labelled and does not refuse. `--override-check` also runs a differing build that was never checked, and the message names that flag. The label on `status`, `menu`, `models` and the task capture is the same decision `serve` makes, computed from the lock when you read it. `models` and `menu` call a row `ready` only when `report` would call it runnable: a local `docker image inspect` finds the image, a Strata config is one serve accepts, and the device variables serve needs are set. When docker cannot be asked, the row is not ready. The env file is the `.env` beside that backend's compose file, the same path `select_serve_envelope` assigns. An `A770B_COMPOSE_ENV_FILE` already set does not replace the other backends. Each reason is one line. Unset variables of one env file share that line. A missing device setting stays `needs engine`. A `does not fit` row does not suggest `serve`. A check that failed names the tested build or `serve <profile> --override-check`, not `check`. A file outside every configured directory is not called a working directory. `status`, `menu` and `models` do not hash a weight file. A cached hash is the only one they read. Build, commit, and base digest count only when both sides state them. Commits match by prefix.
- `fetch <profile>` prints the size, licence, destination and free space, and downloads nothing until `--yes`. A token already on the machine is used and is not printed. A redirect to another host is followed without that token. `swap in` copies a storage file into the working directory when there is room, and a directory that already exists is compared file by file. `swap out <name> --yes` removes the working copy only when a different storage copy has the same sha256 and the file is not being served. Two mounts of one network or fuse export count as one copy. nfs and nfs4 are one filesystem, including a nested export, and so are cifs and smb3. CIFS and SMB compare the whole location without regard to case: host, share, and the path below the share. An NFS path stays case-sensitive. A host named once by address and once by name cannot be detected. A file that differs is left in place and `swap in` exits 2. A Strata `.strata.json` is not copied; regenerate it on this host.
- `engine build` and `engine update` fetch and build nothing until `--yes`. `--plan` prints the plan and exits 0.
  Without `--yes` the same plan is printed and the command exits 2. Strata has no image variable. The build prints
  `A770B_STRATA_ROOT`, `A770B_STRATA_PYTHON` and `A770B_STRATA_ENGINE_SHA256` and does not export them. Serve reads
  those three from the environment, not the lock. A SGLang build writes `overlay.env`; nothing reads it until those
  lines are copied into the SGLang env file. A corrupt `$A770B_DATA/engines.lock.json` stops a serve that has no image
  variable set and uses a lock recipe (`<project>/docs/src/running.md`, "Engine recipes"): restore
  `engines.lock.json.bak` or rebuild, and do not delete the lock to get past the error. The
  `sglang` and `vllm-exl3` recipes have not had a full build from public sources. The `strata` recipe has, once.
  What a build fetches, and what it does not check, is in `<project>/docs/src/security.md` ("Engine builds"). The
  command detail is in `<project>/docs/src/running.md` ("Engine recipes").

## Read when needed

- `<project>/AGENTS.md`: when running the measuring ladder by hand.
- `<project>/kit/PROFILE.md`: when filling or interpreting registry fields.
- `<project>/docs/src/catalogue.md` and `<project>/docs/src/measurements.md`: before trying a model or setting, to see
  whether it was already rejected, and for measurement history.
- `<project>/docs/src/prerequisites.md`: when `doctor` reports something missing.
