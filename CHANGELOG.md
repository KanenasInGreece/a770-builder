# Changelog

## Unreleased

## 0.7.3

**Strata v0.2.38, Qwen4 B70 profile, candidate qualification, pack prep, and positive skill docs.** This release promotes Strata `v0.2.38` (`strata-q4-lite 0.1.84`) and adds `qwen4-35b-a3b-balanced-strata` for B70 inference. `docs/src/measurements.md` records the Qwen4 UD-Q4_K_M SYCL trial. Mapped CPU buffers count as host memory, and speed benches forward tensor and load flags. `A770B_STRATA_ONEAPI_DEVICE_SELECTOR` separates host Strata selection from containerized SYCL. `eval_tokenizer` and stub-tokenizer checks keep `bench` and `qualify` off Strata's 523-byte stub. `qualify start` accepts `--candidate` manifests and direct `.strata.json` configs. `qualify export` hashes assets, checks Strata `engine_tested`, preserves conformance, computes verdicts, and writes `<out>.todo.md`. `qualify status` prints a human summary, and default runs reuse healthy servers across `memory` and `suite`. `local-build.sh strata-prep` previews or runs Strata pack preparation. `local-build.sh status --json` emits structured state. `SKILL.md` uses positive instructions with load-on-demand references, and `README.md` uses Simplified Technical English.

- Promoted Strata `v0.2.38` (`strata-q4-lite 0.1.84`) as the default tested pin, keeping `v0.2.23` in `tested_builds` and failing closed on drifted or partial pins.
- Added the `qwen4-35b-a3b-balanced-strata` profile for B70 inference at `122,880` tokens (`71.3`/`1,544.5 tok/s` decode/prefill at `8k`; `3/3` counted stages on `SUITE-1@2`).
- Recorded the Qwen4-35B-A3B UD-Q4_K_M `llama.cpp` SYCL trial in `docs/src/measurements.md`.
- Added Strata checkpoint directory support and `0.1.84` host memory telemetry, blocking unpinned qwen4 draft/loop sidecars and extra draft keys.
- Added `local-build.sh status [--repo <dir>] [--json]` to emit structured server, VRAM, lock, run, and seat state.
- Rewrote `skills/local-build/SKILL.md` with positive instructions, a warm multi-task quick start, and load-on-demand command and qualify references.
- Rewrote `README.md` in ASD-STE100 and aligned `CONSTITUTION_SNIPPET.md`, `AGENTS.md`, and `docs/src/running.md`.
- Restored `PYTHONDONTWRITEBYTECODE=1` on `engine` calls and added `strata-prep` to the `local-build.sh` fallback usage line.
- Noted in `docs/src/running.md` that real-weight `strata-prep --yes` execution remains untested beyond `--plan` and mocked unit tests.
- Added `local-build.sh strata-prep` to preview and run Strata pack preparation from raw weights, writing the `.strata.json` config and optional candidate manifest.
- `qualify export` now writes `<out>.todo.md` with Q4S page-cache host memory beside `ram_gb_extra`, remaining fields, warnings, and three disposition options.
- Documented the completed isolated `engine build strata --yes` run for `v0.2.38` (`strata-q4-lite 0.1.84`) with all four pack-prep tools present.
- A CPU or CPU_Mapped model buffer counts as host memory, so a mapped load keeps the GPU model buffer as the device figure.
- The server uses load mode none only when the caller did not pass one.
- A speed bench forwards the row's MoE, tensor, load, and lazy flags, and it does not add a second load mode. Comma-separated or repeated tensor placements become one semicolon-separated `-ot` value.
- `models` skips a directory that only holds a tokenizer, and it skips mmproj and mtp GGUF sidecars.
- An identical storage copy is omitted when the working directory already holds that weight name and file sizes. Distinct same-named weights stay listed.
- The qualify hint names vllm, strata, or llama.cpp from the weight itself.
- Managed Strata accepts `A770B_STRATA_ONEAPI_DEVICE_SELECTOR`. It falls back to `env.ONEAPI_DEVICE_SELECTOR` when `A770B_ONEAPI_DEVICE_SELECTOR` is unset or `level_zero:gpu`, keeping containerized SYCL on `level_zero:gpu`. `report` checks the selected PCI card when `A770B_CARD`, `A770B_GPU_MATCH`, and Level Zero are present.
- `serve_strata.sh gate [<config>]` accepts `A770B_STRATA_CONFIG` when `<config>` is omitted, and reports a usage hint when neither is set.
- Prepared Strata configs support an optional `eval_tokenizer` Hugging Face tokenizer directory. `serve_strata.sh eval-tokenizer`, `qualify`, and `bench` refuse Strata pack stub `tokenizer.json` files instead of falling back to them.
- `engine_build.py` keeps catalog `repo` and `version` authoritative in `_resolve_strata_pin`, and derives the Strata `--build` help text from `config/engines.json`.
- Catalogue VRAM cells round numeric `vram_gib_after_load` values to at most two decimal places for display without changing registry JSON files.
- `model_list.py` bounds candidate marker checks against the matching configured root real path when available, falling back to the candidate's real path otherwise.
- `strata_managed.py` anchors `engine started:` log parsing to `[strata]` lines and clears stale `observed_pinned_host_memory` metadata in `stop()` when no fresh observation is found.
- `qualify start` accepts `--candidate <manifest.json>` without pre-measured fields, and synthesizes a temporary profile inside the job directory.
- `qualify start` also accepts direct local `.strata.json` configs with `--ctx`. Unprofiled vLLM and SGLang directories use `--candidate <manifest.json>`.
- `models` emits runnable `Next:` commands with `--profiles-file`, `--ctx`, `--backend`, `--tokenizer`, or `--candidate` hints.
- `engine_evidence.py attach-weights` hashes Strata config assets and `artifact.files` onto the job evidence copy with hash-cache reuse.
- Managed Strata records `build` from audited release pins. Qualification checks confirm Strata `engine_tested` against `build` and `source_commit`.
- Qualification export preserves supplied human metadata, trims filled names from the todo list, and maps `conformance_exit` to boolean `conformance`.
- Unrun post-hooks report `post-hook-ok: skipped`. Qualification verdicts report `pass` when every non-skipped check passes with no missing statistics, otherwise `needs-review`.
- `qualify status [job] [--json]` prints a concise human summary by default, and returns raw JSON with `--json`.
- On the default single pass, profile, candidate, and `.strata.json` runs reuse the healthy server across `memory` and `suite`. They stop it once after `suite`. With `--refs-repeat` above 1, `run_suite.sh` stops owned servers between passes. Bare GGUF runs still stop before `suite`.

## 0.7.2

**Storage-aware diagnostics, measured windows and speeds, and first-use fixes.** This release makes `models`, `report`, and `doctor` name where weights are stored. `models` adds each profiled row's measured window and speed when those figures exist. `status --repo` checks whether the seat `HEAD` matches the named repository. The caller checklist now says what to gather and to ask once before dispatch. Prompt token counts work with tokenizers 1.0 and with older tokenizers. A stripped environment can run a sandbox command when `USER` is unset, and when no envelope or backend is named and `compose/a770-vulkan.env` is absent, `doctor` checks the configured sibling compose envelopes.

- The sandbox sets `USER` when the caller did not, so a stripped environment can run a command.
- `doctor` checks each configured compose envelope when none is named and `compose/a770-vulkan.env` is absent, and it still reports a missing compose env when no envelope is configured.
- Prompt token counts work with tokenizers 1.0 and later, which clear truncation and padding and compile before encode, and they still work with older tokenizers.
- `models` prints the working directories and the storage directories, and adds each profiled row's recorded window, useful window, 8k speed, and suite pass count when those figures exist.
- `report` always names the storage directories. A runnable weight that is only in storage says to run `swap in` for a local copy.
- `doctor` names `A770B_MODELS` and `A770B_MODEL_STORE`. When the host checks pass and some profiles still have no weights here, it points at `models` for the next step.
- `status --repo <dir>` prints the seat HEAD and branch, and whether that HEAD matches the named repository.
- The installed-card sentence says those rows are profiled for the card. `models` is where to see what is ready or in storage on this host.
- The skill tells a caller to gather an unset store, a stale seat, an engine build or pin, a weight fetch, and a lock or switch override, and to ask once before dispatch.

## 0.7.1

**Applying the setup plan, a safe uninstall, a skill setup guide, and first-use fixes.** This release adds `setup --apply` to apply the setup plan and `uninstall` to remove only what setup recorded and left unchanged. The skill now includes `SETUP.md` for agents setting up a new host, plus fixes found during first-time skill use. The README now shows new users how to get started.

### Skill and diagnostics

- Corrected `CONSTITUTION_SNIPPET.md`: runs never download OpenCode. A missing binary fails offline and names `setup-opencode --yes`.
- Updated `profiles.py empty-line` with no card set to point to `local-build.sh setup` or setting `A770B_CARD`.
- Clarified `SKILL.md` on seat cloning, test commands for untested changes, showing captured patches, and asking before applying them.
- Updated `SKILL.md` on `engine build` defaults, `doctor` follow-ups, read-only directory creation, and where measured profile figures live.
- Updated `SETUP.md` to choose card and mode before engines, preview with `models`, and measure the host's VRAM cap with `nvtop -s` before writing `A770B_VRAM_CAP_GIB`.
- Clarified `SETUP.md` on `--seat-repo`, older release checkouts, `cards.local.json` fields, `uv` updates, engine follow-ups, and qualifying custom models.
- Expanded `SETUP.md` removal steps with full-removal items and an explanation of `containers could not be checked`.
- Updated `local-build.sh doctor` when `env.sh` refuses to point to the `⛔` line above for the cause.
- When `harness/env.sh` refuses (for example when `uv` is absent), `local-build.sh doctor` now prints its tool checks. It notes that card, settings, seat, cache and engine checks were not run because `builder.env` was not read. It then prints its `host not configured` summary instead of judging defaults or stopping on an unbound variable. Other commands still exit 2.
- Added `skills/local-build/SETUP.md` with the first-time setup and uninstall path for agents on an unconfigured host.
- Tightened `skills/local-build/SKILL.md` with `setup` and `uninstall`, updated its trigger description, and added skill file and trigger-prompt tests.

### Uninstall

- `local-build.sh uninstall` removes only what setup recorded. Without `--yes` it prints the plan and exits 2. With `--yes` the heading is `uninstalled`.
- With `--yes` it deletes a file only when its recorded hash still matches. It deletes a directory when that directory is empty after deeper paths in the same run are gone. The plan names those same paths.
- A setup-created uv cache or OpenCode directory goes with its contents only when it is strictly inside the data directory. A symlink is not followed. Otherwise it is kept and named. An OpenCode install outside the data directory is kept. The record stays only while those folders exist.
- A changed file and a backup stay. A kept file whose bytes cannot be matched says its contents are not what setup alone wrote. A backup is a copy from before setup changed that file. It does not say you changed that file. Uninstall does not say sha256. Appended lines go only from `builder.env` or `builder.<mode>.env`, and only while they still match.
- A recorded file that is already gone is dropped from the record, with or without a hash.
- Setup stores one path for one file. A symlinked config directory does not make an unedited builder.env look edited.
- Uninstall refuses a container only when docker answers and lists a container of this seat. A missing program, an empty docker command, or a docker that cannot be reached prints containers could not be checked and continues. The docker command defaults to docker. The project name defaults to a770-builder.
- A permission error while clearing the uv cache reports that error. The next step is to fix the permissions.
- A directory setup created under its own a770-builder folder is not a shared parent. OpenCode folders under the data home stay in the record while they exist.
- A shared parent setup created that is not empty is dropped from the record. It is not listed. It does not keep the record. An empty one is removed after the other paths.
- A path outside the data directory, the per-user config directory, `compose/`, and the recorded cache directories is kept and named. A non-empty shared parent is the exception and is dropped.
- Uninstall refuses while a server is running or a run holds the lock. Each refusal names the next step.
- Unset, empty, or configured `A770B_MODELS` still treats `$HOME/LLM/tested` as a model directory when that directory exists. A model directory is refused or kept only when it exists. Uninstall proceeds when the home models folder has no tested directory. When the data directory is inside a model directory, uninstall does not remove files there and the listed paths stay. A recorded file that overlaps a model directory is refused when the data directory is not inside that model directory. A directory that is a model directory, lies inside one, or is an ancestor of one is not removed, and that does not refuse the run. One that is only a shared parent is left out of the list. Any other such directory is kept and named. An unset download directory protects the first models directory when that directory exists.
- A symlink above the directories setup writes does not block uninstall. A symlink below them still refuses the run. A config directory that is now a symlink is kept and named.
- The record stays while anything setup created is kept. A dropped shared parent does not keep it. What uninstall says matches what is left. With `--yes`, removed names a path only when this run deleted it and it is gone. A directory that stayed is kept with the true reason, or left out. The record sentence matches whether the record file exists.
- Uninstall says nothing to do only when that run does not change or remove the record. When the record is removed, uninstall says nothing setup created is left, except what the lines above name.
- A data directory that holds only the manifest and the lock is not described as full.
- Engines and container images stay, each as one line. While an engine is recorded, uninstall keeps engines.lock.json, its backup, its lock, and any other engine sidecar setup recorded. engine list still shows that engine. Setup records a sha256 for each file it writes. A rewrite refreshes that hash only when the previous bytes still match. Otherwise the hash is dropped and the map stays. A file with no hash never gains one.
- An older manifest without hashes still loads, and those files are kept.

### Setup and updates

- Setup apply refuses before any write when the named card is not a builder and no role override is set. The plan shows that gap.
- A release-tag install is clone, checkout `vX.Y.Z`, then copy the contents of `skills/local-build`. An existing destination does not nest another `local-build` directory.
- On a detached checkout, `check-update` names `git fetch --tags` and `git checkout`. On a branch it names `git pull`. It does not name git when there is no project checkout. It does not name a missing skill source folder.
- The update line names the skill source, when that folder exists, and the destination. Copying the skill by hand is named before `npx` when the source folder exists.
- `local-build.sh setup --apply --yes` applies the setup plan. It writes missing keys to per-user `builder.env` and missing `compose/*.env` files for chosen engines. It also builds those engines, installs OpenCode `1.19.6` if needed, and warms the `uv` cache.
- Setup never runs `sudo`, installs OS packages, starts a server, or downloads model weights. It never overwrites existing settings, never writes `A770B_VRAM_CAP_GIB`, and adds `A770B_SWITCH=ask` only on a new install.
- Read-only preflight checks exit `2` before any write on host, path, `builder.env` syntax, or permission errors, or when `--yes` is omitted.
- Each created resource is recorded in `$A770B_DATA/setup-manifest.json`. Existing files are backed up before editing, and remaining manual steps are printed at the end.
- `local-build.sh` now strips `#` comments only outside quotes when reading `A770B_PROJECT` from `builder.env`, so project paths containing `#` work in installed copies.
- Setup says it did not read `nvtop` instead of reporting empty `nvtop` rows. `cards.py detect` keeps its `nvtop` messages.
- When unverified devices include a builder card, `setup` and `cards.py detect` advise `A770B_CARD` only for builder cards and note other devices. When the chosen card is wrong or lacks the builder role, `setup` says to set `A770B_CARD` or add `A770B_CARD_ROLE=builder`.
- On an upgraded host without `A770B_SWITCH`, `setup` still leaves `builder.env` untouched. The plan and remaining list now note that a different model is replaced without asking and where to add `A770B_SWITCH=ask`.
- Plan action lines now skip compose env steps when no chosen engine needs one and skip building engines already in `engines.lock.json`. Kept compose env files stay unchanged when `A770B_DRM_CARD` or `A770B_DRM_RENDER` differs from the configured card. SGLang files also check resolved `A770B_SGLANG_CARD_NODE` and `A770B_SGLANG_RENDER_NODE` paths, reporting every mismatch in one remaining item per file.

### Documentation

- Added a `Getting started` section to `README.md` so new users can install the skill and start setup. Removed a paragraph of option names that `docs/src/running.md` already covers.

### Known limitations

- A full delegated run on a freshly set-up host has not been tried.
- Building an engine through `setup`, and removing an OpenCode that setup installed, are covered by tests only.
- An engine built with a `--build` id outside the tested builds is recorded as your own. A later `setup --engines` for that recipe can build the default over it.
- `uninstall` does not read docker settings from `builder.env`. With a custom docker command or project name there, it may miss a running server.
- The SGLang and vLLM-EXL3 recipes have not had a full build from public sources. Strata has had one, on one host. The A770 profiles were not measured again for this release.
- Measured profiles ship only for the A770 in both card modes and the B70 as an inference card. Other setups must qualify their own model.

## 0.7.0

**A setup plan, one list of models, a way to pin the builder's model, local card definitions, and fixes from end-to-end testing.** This release adds `local-build.sh setup`, which prints what a machine needs and changes nothing; `models`, which gives each profile one state and the next command; `use` and `A770B_SWITCH`, which pin the model the builder uses; `check`, which tests an installed engine build; and a local card file with a card detector. It also carries the fixes from two rounds of end-to-end testing through the installed skill. The version moves from 0.6.12 to 0.7.0 because the patch number would pass 10.

### Setup

- `local-build.sh setup` prints a plan and changes nothing. It reads the distribution, the kernel, whether the process is root, the discrete card row, the DRM nodes, the render and video groups, and the versions of the host tools. A missing tool or card stays a line in the plan, and the command exits 0. `setup --plan` is that same plan. `setup --apply` is not in this release: it exits 2 and names `setup --plan`. The plan never runs sudo. A Fedora-family host gets a `dnf` line and a Debian-family host an `apt` line, and the plan says those lines are not executed. There is no default engine. Profiled models are suggestions, shown by `local-build.sh models` and by `local-build.sh fetch <profile>` without `--yes`. A value of `A770B_PROJECT` in builder.env may be unquoted or wrapped in single or double quotes, and a leading tilde is expanded. The file is not sourced.

### End-to-end

- SKILL.md is shorter and has a state table, a lock section and an ask-first list. README points to `setup-opencode`, `use`, `--override-lock` and `A770B_SWITCH` in docs/src/running.md.
- `check` prints `check passed` or one `check failed: <step>` line and exits non-zero when a question fails, the depth probe is short, serve does not stay up, the host is not loopback, or the record cannot be written; speed is reported and does not fail the check. A step that did not run is not a pass, a failed probe or a failed serve is recorded as failed, and a signal leaves the previous record. A lock write that fails before that verdict, for CheckError, EngineLockError, OSError or URLError, exits 1. A CheckError or EngineLockError from the first read after serve prints the error and one `check failed: load` line and exits 1. That read returned no key, so the previous record stays. A label read after a passed record is only a label: CheckError, EngineLockError, OSError or URLError prints a warning on stderr, and the check still prints `check passed` and exits 0. A host that is not loopback prints a verdict and exits 2. The other verdicts exit 1. A refusal before the serve starts (a server already up, the engine gate, the card lock, or the serve marker) is not a failed check and prints no verdict.
- `swap in` of a profile whose weight is a directory copies that directory. It does not look for one file inside it.
- A refusal that names a per-profile model variable uses the exportable spelling: upper case, with hyphens turned into underscores.
- When `swap in` finds no storage copy, it names `A770B_MODEL_STORE` and the directories it searched, or says that variable is unset.
- `swap out` compares a file with the artifact of its own row. Several rows that share the file are used when they agree on one digest. When they disagree, or no row matches, it says nothing about the artifact sha256.
- `use --clear` says the environment still overrides the file only when a variable really does.
- Each sentence of a switch-policy refusal ends with one full stop.
- `serve` exits non-zero when the new model failed to start and the previous model was restored. The message says the old model is serving. A start that did not roll back is unchanged. A qualify load and the reviewer serve now fail on a rollback instead of going on with the wrong model.
- `run` of a brief that is not there says the brief file was not found, before the seat lock. It does not call the profile an unknown argument.
- `status` names an invalid `A770B_SWITCH` value and the three allowed values, ask, never and allow.
- Every command with `HOME` unset or empty uses the account home from the passwd database. Only an empty passwd home field says HOME is required. A host with no getent gets the same refusal.
- A relative `XDG_CONFIG_HOME` is ignored, with one notice. `use` follows the same rule. The XDG spec says to ignore a relative value.

### Seat lock

- `local-build.sh use <profile>` writes the seat lock, one profile from the active registry, to `${XDG_CONFIG_HOME:-~/.config}/a770-builder/seat-profile`. `use` prints the lock and where it came from. `use --clear` removes it. The write replaces a symlink instead of following it. `A770B_SEAT_PROFILE` in the environment, including an empty value, wins over the file and is reported as `environment`. The same assignment in `builder.env` wins too, and the report names that file. `use <profile>` and `use --clear` say when that setting still overrides the file. A file that is not one registry name refuses `run`, `serve` and `bench` and names `use --clear`. A seat file that exists while `harness/seat_profile.py` cannot be read refuses those commands and names a reinstall or `sync_local_build.sh`, because `use --clear` needs that reader. No seat file and no reader stays unlocked. `status`, `profiles`, `use` and `stop` still run. `run`, `serve` and `bench` refuse a different profile before they take the card, and name `--override-lock`.
- `A770B_SWITCH` is `ask`, `never` or `allow`. Unset means `allow`. `ask` needs `--replace` before a different loaded model is stopped. `never` refuses that replacement even with `--replace`. The same profile may restart when the resolved loaded path, or the one mounted file, is the file being started. The sidecar records only the base name. When the live state does not identify a path, the refusal says the requested file was not compared. A different file under that name is a replacement. A failed reload stops the new server before the previous one is started; the card is then idle, so that start is not a replacement, and there is no bypass. A running container with no profile name counts as a different model. `qualify` and the kit pass `--override-lock` and `--replace` on `local-build.sh`. Under `never` they always refuse, including a dry-run, whether or not a model is loaded. The ladder refuses at the start for the same reason, and also when the seat file cannot be read. `allow` and an unset policy do not ask docker what is loaded. `fetch`, `swap` and deletes still need `--yes`. `status` and `models` show the lock and the switch policy when either is set. `local-build.sh --replace` opens the `ask` fence. An inherited `A770B_REPLACE` does not: `local-build.sh`, `ladder.sh`, `bench_model.sh` and `run_one.sh` drop it. A direct `serve_compose.sh start` honours an exported `A770B_REPLACE` as the replace flag of that start. `builder.env` cannot set it. qualify's llama.cpp phase sets `A770B_REPLACE=1` on that one `serve_compose.sh` command. A calling agent must not set or override `A770B_SWITCH` or `A770B_SEAT_PROFILE` in the environment. The environment outranks `builder.env`.

### Runs

- A profile run, `build`, `qualify`, the ladder, the sandbox and `measure_overhead.sh` do not download OpenCode. An empty `A770B_OPENCODE_BIN` selects OpenCode 1 from `PATH`, then the harness install, with no network. When neither is usable the command fails before a model is loaded or a seat is touched, and names `local-build.sh setup-opencode --yes`. That command installs pinned OpenCode 1.19.6 only with `--yes`. Without `--yes` it prints the archive, the URL, that the size is not known, and the destination, and downloads nothing. `A770B_OPENCODE_FETCH` does not install anything. `doctor` reports the same gap.

### Models

- `local-build.sh models` lists each profile of the active card and mode. `--json` prints the same document. The state is the first that applies: `not eligible`, `does not fit`, `needs engine`, then `ready`, `needs check`, `in storage`, `downloadable` or `not downloadable`. A row is `ready` only when `report` would call it runnable. `models`, `menu` and `report` share that per-row check: a local `docker image inspect` of the image serve would start, a Strata config serve accepts, and the device variables serve needs. When docker cannot be asked, the row is not ready. The env file is the `.env` beside that backend's compose file, the same path `select_serve_envelope` assigns. An `A770B_COMPOSE_ENV_FILE` already set does not replace the other backends. Each reason is one line. Unset variables of one env file share that line. A row with no usable engine is `needs engine` even when its weights are absent, and every reason stays. The next command follows the cause: `engine build` only when no image and no build exist; a missing setting names the variable and the file; docker not answering says to start docker; an image that is not local, or one serve refuses, follows that image's source: `env` says to pull it or unset the variable, and a pull is the user's decision; `lock` says `local-build.sh engine build <recipe> --build <active>`; `row` or `legacy` says `engine build <recipe>` or to correct the pin, and names where the pin is. When a setting and the image are both missing, that line names both. A missing device setting stays `needs engine`. A refused Strata config says none applies. A `does not fit` row says none applies and does not suggest `serve`. A check that failed names `engine build <recipe> --build <tested>` or `serve <profile> --override-check`, not `check`. A file outside every configured directory is not called a working directory. The check state is `engine_check.decide` for a serve that does not accept or override, so a failed check is not `ready` and is not described as not checked. `A770B_<PROFILE>_MODEL` is the file serve loads; when it differs from the row it is labelled and that file is not listed again as `qualify only`. Every state's `reasons` name the next command. A `qualify only` row carries its path and `qualify start`. Two shipped rows that share a name are both kept. `reasons` keeps every reason that applies. The fit figures are the ones `harness/serve_compose.sh` enforces after a load: llama.cpp and Strata use `A770B_VRAM_CAP_GIB` (Strata has no image and uses that cap), vLLM uses `0.9 * A770B_CARD_VRAM_TOTAL`, and SGLang uses `A770B_CARD_VRAM_TOTAL`. `ram_gb_extra` is compared with `MemTotal` from `host_memory.read_meminfo`. An estimate only reports and does not refuse the listing. A missing number is named and is not treated as over the limit. A weight under `A770B_MODELS` or `A770B_MODEL_STORE` that no profile names is `qualify only`. A card that exists only in `cards.local.json`, with no shipped registry file, lists compatible shipped profiles of the same mode as `qualify only`. A row whose recorded VRAM is over a known limit is left out. A newer installed build is labelled. A cached weight hash is read. A missing one is not computed, and the listing writes nothing.
- `menu` lists eligible profiles. A profile that is loaded but does not clear the task bar stays in the live list and is labelled `loaded, not eligible`. The cold slice stays eligible only. Each row adds `needs` and `state`. Reading and drafting fitness stay `not measured`. `ready`, `also` and `slice` stay. The live image is read with `docker ps` and, when a container is already up, `docker inspect`. `menu` and `models` create no directory and start no container. `menu`, `models`, `report`, `profiles` and `profiles.py render --installed` read one registry, `A770B_PROFILES_FILE`. A file that is not the shipped registry for that card and mode is announced by its base name. `render --installed --file` reads that file. `render --installed --root` reads that tree's shipped registry and ignores an exported `A770B_PROFILES_FILE`. A file whose card or mode disagrees with the requested card and mode exits 2.
- `doctor` treats a host gap as `host not configured` and exits 1. A profile whose weights are not downloaded is an `info` line and the command exits 0. That line names `fetch` only when the artifact is complete enough for `fetch` to plan a download. A missing registry stays a host gap.
- CIFS and SMB locations are compared without regard to case for the whole path: host, share, and the path below the share. A false match only refuses a removal. An NFS path stays case-sensitive.
- `fetch` and `swap` pass the registry and the transfer settings into that process. A registry path resolved for the card, and `A770B_DOWNLOAD_DIR` set only in `builder.env`, reach it. The served-model check uses the same data directory, compose project, docker command and Strata state file as serve.
- `fetch <profile>` prints the size, licence, destination and free space. It downloads only with `--yes`, into dot-prefixed temporary files, and keeps a file only when the sha256 matches. A token already on the machine is not printed. A redirect to another host is followed without the Authorization header. The token is not placed in a URL, and a redirect that is not https is refused. A row that lacks artifact data is refused, and the message names the missing fields. A directory is published by one rename after every file is verified, and a split set is published only after every shard verifies. `swap in` copies storage into the working directory when there is room. A directory that already exists is compared file by file: missing files are copied, a differing file is left as it is, and the command does not succeed while one differs. `swap out <name> --yes` removes the working copy only when a different storage copy has the same fresh sha256 and the file is not the served model, not the only copy, and not the same filesystem object. Two mounts of one network or fuse export count as one object. A nested export of one host is the same directory, and nfs and nfs4 are one filesystem, as are cifs and smb3. A host named once by address and once by name cannot be detected. The live Strata snapshot is read, including its working directory, tokenizer, program, draft files and every absolute path in its arguments, including a value written as `--flag=value`. An unreadable snapshot refuses the removal, and a missing snapshot or config path is named. A stale partial directory is removed without following a link, and a file that is not in the manifest is not published. A single file that differs is left in place and `swap in` exits 2. `fetch` refuses to complete a directory that is a symlink and says to remove the link. A removal that stops part way names what was removed and what is still there. A Strata `.strata.json` is not copied.
- `plan`, `signature` and a bench dry-run do not write or delete `compose-shards.override.json`. A real bench that did not resolve shard binds drops an earlier serve's file. The dry-run command names that file only when this bench would pass it. A directory at that path is refused with the next command to run. An escaping symlink named by an absolute path tells you to use the link target.
- `A770B_MODELS` may list several working directories, separated by colons. `A770B_MODEL_STORE` is an optional list of storage directories. One working directory is resolved as before. The same helper finds a model for serve, bench, report and qualify. A container mounts only the directory that holds the model. A symlink below that directory that leaves it is refused. A symlink that is a parent of the directory is not an escape. A symlink into another configured directory is skipped and the copy there is used. A host lookup does not refuse an escaping symlink; the container mount does. With no expected sha256, an exact path is taken without reading later directories. `A770B_MODEL_SHA256` is an optional list of sha256 digests; a value that is not those digests is ignored and the message says to unset it or correct it. A local-disk directory that is mounted, including a storage directory, is relabelled with `:z`. nfs, nfs4, cifs, smb3, 9p, fuse, and a nested mount of one of those, omit `:z`. An explicit file outside the lists is mounted as that file, read-only, with `:z` when the filesystem can relabel the file. A split GGUF mounts each shard file the same way, the other shards through a compose override, and does not mount the parent directory. An explicit directory is mounted itself, without `:z` when it is the home directory, when it contains the home directory, or when another filesystem is mounted inside it. An absolute path under a configured directory keeps that directory as the mount, and a symlink below it that leaves it is refused. `stop`, `ps` and `down` substitute one directory when `A770B_MODELS` is a list, and `bench` resolves the directory that holds the model. Weight hashes are reused from `model-hashes.json` when the size and modification time match; a cache that is not valid JSON is rebuilt on the next hash.

### Engines

- `check <profile>` starts the installed build on loopback, only when this command started it, and records pass or fail in `engines.lock.json`. It takes the card lock before it looks for a server, and a signal stops the running step and the server it started. The steps are load, a streamed tool call the model chooses, one sandboxed file, and a content-only depth probe. When every probe passed and only the lock write failed, that step is `record`. The requests use the row's sampling and the kit's reply budget. A row with no `requests`, or a `requests` object that does not name `max_prompt_tokens`, whose useful window is its whole context is probed at that window minus the generation room. 8k speed is reported and does not decide the result. An unavailable VRAM reading is "not measured" when `A770B_ALLOW_NO_NVTOP=1`, and a failed load otherwise. A failed step is named, including a code edit that does not finish. `serve` and `run` refuse a build that differs from the row until `--accept-build`, a passing check, or `--override-check`. A failed check of the build the row was measured on is labelled and does not refuse. `--accept-build` records acceptance and does not clear a failed check. `--override-check` also runs a differing build that was never checked, and says so. `qualify` passes `serve --measure`, and the profiling kit's builder stage passes `run --measure`, so measuring a differing build is not refused. When that skips a refusal, `serve` and `run` say the gate was skipped, and say a failed check was passed over when there is one. `status` and `menu` do not hash weight files. A build that differs stays labelled on `status`, `menu`, `serve`, `run` and the task capture. The label is computed when it is read. Build, commit, and base digest are compared only when both sides state them, and commits match by prefix.
- The shipped `inkling2-mini-iq4nl-vulkan` row unsets `GGML_VK_DISABLE_COOPMAT` in `image_options`. Serve and bench apply that unset. A value you export yourself still wins on the image the harness starts. The measurement image's wrappers unset the variable unconditionally, so a value you set does not survive there. The row was measured with cooperative matrices allowed. That image's binaries are the stock llama.cpp b12855 ones, with the certificates removed and those wrappers added. The 221 tok/s prefill at 8k was on the stock image with the variable set. On 2026-12-05 the stock image with the row's unset loaded at 21.4 GiB on the B70. llama-benchy at 8k, three runs, gave 589 tok/s prefill and 18.8 tok/s decode, against 602 and 19.0 published, and a short coding task passed verify.
- `report` names a registry row's engine recipe when that recipe is ignored, and says why: its catalog backend is not the backend being served. It uses the same per-row check as `models`. The env file is the `.env` beside that backend's compose file. An `A770B_COMPOSE_ENV_FILE` already set does not replace the other backends. Each reason is one line. Unset variables of one env file share that line. It runs `docker image inspect` and starts nothing.
- `doctor` reads `RECIPE` and `VLLM_IMAGE` on each profile of the envelope's backend, the same way serve does, and reports an image that differs from the one a row with no recipe would use. It stays offline and read-only. A row recipe does not make it fail unless serve of that row would refuse.
- The llama-sycl catalog lists build `b12808` at commit `ed2153e70`, the commit the `qwen38-27b-iq3s-sycl` row records. No digest or tag is stored for that build, so `engine build llama-sycl --build b12808` is a source build from that commit. Before this entry the same command pulled the tag `full-intel-b12808`.
- A hardlink the tar data filter cannot resolve is reported as an engine build error, the same way as any other refused archive.
- `qualify export` applies the serve-evidence check to result-level `row_artifact`, `engine_tested` and `image_options`. A field the evidence does not confirm is left out, with the same warning in the todo file. An unconfirmed result-level value does not hide a confirmed profile-level one.
- A SGLang rebuild removes the copy container before promoting the overlay. The previous overlay is put back only when the sglang lock entry did not change. A failure after that entry was replaced keeps the new overlay.
- When Python's tarfile has no data filter, a Strata archive that contains any symlink or hardlink is refused before anything is written. The message says to use Python 3.12, or 3.8.17 / 3.9.17 / 3.10.12 / 3.11.4 or a later patch release. An archive with no symlink or hardlink is still extracted. With the data filter, a member under an earlier symlink is refused and a link whose target leaves the destination is refused. An interrupt during the install rename puts the previous tree back. The new tree stays only when this attempt's `builds` entry differs from the pre-promotion snapshot, names this install, and carries this attempt's `built_at`. Another recipe's lock write does not count, and neither does another run rewriting that strata entry. A leftover `.old-<pid>-<version>` is not put back unless this run started the rename, and a symlinked one is not used.
- The generated SGLang image builds `_moe_a8x.so` with `MOE_EXACT=1` for the exact-miss path (`EXL3_EXACT_MISS`). After the plugin copy, one process loads that library through `EXL3_MOE_LIB` and `qsa_row_sycl.so`. On that step it sets `EXL3_NVTIER`, `EXL3_NVTIER_STORE`, `EXL3_NVTIER_LAYERS`, `EXL3_NVTIER_PRIOR`, `EXL3_NVTIER_SVM_PREFETCH`, `EXL3_NVTIER_STAGE`, `EXL3_NVTIER_NO_VICTIM`, `EXL3_NVTIER_ASYNC`, `EXL3_NVTIER_STAGE_PROF`, `EXL3_NVTIER_PREFILL_M`, `EXL3_NVTIER_KERNEL_PREFILL_M`, `EXL3_NVTIER_PROF_EVERY` and `EXL3_NVTIER_FILL_THREADS`, then checks `NvTierAsync.step`. No full build of this recipe has been run.
- `engine update vllm` stops before the pull when the catalog tag resolves to a digest other than the stored one, and does not record that image as `0.26.0-b2`. The catalog has no vLLM version or commit to compare. `engine build vllm --yes` pulls the stored digest. `engine build vllm --build <tag> --yes` pulls another tag under its own id.
- A Strata install uses `uv` when it is on `PATH`. Otherwise it uses the new virtualenv's pip, and refuses before installing when that pip is older than 26.2.2 and vendors `pip/_vendor/certifi/cacert.pem`. A pre-release of 26.2.2, such as 26.2.2rc1, is older. Install uv 0.13.4 or newer. A distribution pip with no vendored bundle is still used.

### Cards

- One loader reads `config/cards.json` and, when the file is present, `${XDG_CONFIG_HOME:-~/.config}/a770-builder/cards.local.json`. A shipped card id keeps the shipped record. `A770B_CARDS_FILE` still replaces the whole set for the shell and for `doctor`. The VRAM reader does not read that variable. A relative `XDG_CONFIG_HOME` is treated as unset for that file and for `builder.env`. The detached qualify runner forwards `XDG_CONFIG_HOME`.
- A local file with a bad shape is refused. The message names the file and the fix. The same refusal is used when a local card reuses a shipped PCI id or a shipped `gpu_match`. `vk_device_select` must be that card's PCI id followed by `!`. `oneapi_selector` must not contain a shipped PCI id.
- `cards.py detect` reads a discrete Arc device from sysfs and, when needed, from `nvtop`, without raising privileges. The size is `mem_info_vram_total`, or `nvtop`'s `mem_total`. The PCI BAR is not read and is not a size. Without either size the device is unverified. The refusal names the missing `mem_info_vram_total`, a missing `nvtop` bus id or `mem_total`, and an Intel display device at `0000:00:02.0` when that device is present. Each unverified shipped card names `set A770B_CARD=<id> for <bdf>`, and adds `A770B_CARD_ROLE=builder` when that card's role is not builder. An unknown PCI id still names `python3 harness/cards.py propose --card <id> --mode inference --total-gib <GiB> --idle-gib <GiB>`. Sysfs shows the vendor, the class and the address without raised privileges. It does not show a dedicated size once `mem_info_vram_total` is absent, and a row with no bus id cannot be tied to one device while that display device is present. A lone `nvtop` row with no bus id is used only when it is the only Intel-named row and no Intel display device sits at that address. More than one sized device needs `--card-bdf`.
- `cards.py propose` prints a cap for a card that is not shipped. It writes nothing. Shipped cards keep the caps already in `config/cards.json`. `--mode inference` accepts a display reserve of zero and refuses any other reserve when the arguments are read.
- On the percentage fallback, a local `vram_gib` is the total only when exactly one PCI device carries that card's id. When `mem_info_vram_total` is present, that value must not be above the file and must not be more than 0.1 GiB below it. The reading is refused when a shipped card's PCI device is present and that card's `gpu_match` is in the `nvtop` name; that case needs `nvtop` byte figures. `nvtop`'s byte figures stay the device's own totals. A chip-family name such as `DG2` does not by itself refuse the card.
- `doctor` passes `--card`, `--role` and `--cards-file` as `--opt=value`. A checkout without `harness/cards.py` is a `MISSING` line that names the update.

### Documentation

- The catalogue's Inkling section gives two serve routes. The stock b12855 image is `engine build llama-vulkan --build tested --yes`. The measurement image is the one the 2026-11-30 speeds were taken on. A value you set wins on the harness path. That image's wrappers unset the variable unconditionally. On 2026-12-05 the stock b12855 image with the row's unset was measured on the B70: 21.4 GiB after load, 589 tok/s prefill and 18.8 tok/s decode at 8k. With no lock, serve uses the compose env pin. `engine build llama-vulkan` with no `--build` installs `latest`.
- `artifact.prepare.recipe` value `strata-pack` names Strata's native pack preparation, done with the pinned Strata terminal (see the catalogue), which turns the two IQ3_S shards into `Qwen3.8-Flash-Next-IQ3_S.strata.json`. The harness records the name and does not run it.
- `models` states each profile, names the next command, and names a private registry by its file name. `ready` is the same per-row result as `report`: the image is present locally, a Strata config serve accepts, and the device variables are set. When docker cannot be asked, the row is not ready. Each reason is one line. A failed check names the tested build or `serve --override-check`. A file outside every configured directory is not called a working directory. `doctor` exits 0 when the only gap is weights that are not downloaded, and names `fetch` only when `fetch` can plan that download. `detect` names a missing size. Each shipped card names `A770B_CARD=<id> for <bdf>`, and `A770B_CARD_ROLE=builder` when the role is not builder. An unknown PCI id names `propose`. A lone `nvtop` row is refused when an Intel display device sits at `0000:00:02.0`.
- `report` says when a row's engine recipe was ignored. `doctor` resolves each profile of the envelope's backend the way serve does, and reports an image that differs from the one a row with no recipe would use.
- The `strata` recipe has had one build from its public sources. The `vllm-exl3` and `sglang` recipes have not. The observation and its limits are under Engine recipes on the running page.
- The `local-build.sh` usage lines include `--sycl-target`.

### Known limitations

- `setup --apply` is not built: it exits 2 and says so. `setup` only prints a plan. There is no `uninstall` command and no install from a release tag.
- The SGLang and vLLM-EXL3 recipes have not had a full build from public sources. Strata has had one, on one host. The A770 profiles were not measured again for this release.
- When the driver exposes no `mem_info_vram_total` and `nvtop` gives no memory size, the plan and `cards.py detect` mark the card's memory size as unverified instead of guessing it.

### Tests

- The test suite no longer leaves the runner, its watch and their helpers behind and now fails if one survives a test. The stop-run selftest waits until the new process's command line is visible before it asks whether the pid is a run. The worker-group tests wait up to 30 s on their conditions.

## 0.6.12

**Engine recipes, row identity, and one remeasured profile.** This release adds `local-build.sh` commands that list, build and update six engine recipes, and registry rows that can name their weights, the engine build that measured them, and a short allow-list of container settings. The running, security, prerequisites, catalogue and profile pages describe those commands and fields. The shipped Inkling 2 Mini profile is now the llama.cpp b12855 measurement.

### Engines

- `config/engines.json` names six engine recipes: `llama-vulkan`, `llama-sycl`, `vllm`, `vllm-exl3`, `sglang` and `strata`. Bringing your own engine stays accepted for all of them.
- `local-build.sh engine list|build|update` shows and builds them. `--plan` prints what would happen. Nothing is pulled, cloned, built or downloaded without `--yes`.
- `--sycl-target` is accepted on `build` and `update`. Only `sglang` uses it, as `N108_TARGETS` for `kernels/n107-qsa/csrc/build_sycl.sh`. The default is `A770B_SGLANG_SYCL_TARGET`, or `spir64`. The other offload kernel build stays on `spir64`.
- llama.cpp images are pulled by digest, or built from a pinned commit with every external base pinned by digest. Stock vLLM is pulled by digest. `vllm-exl3` and `sglang` are built from pinned commits on pinned base images. `--build latest` on those two builds the current HEAD of their repositories, and on `sglang` it also resolves the base tag at build time. The catalog names a prebuilt image for each of them. `prebuilt_digest` is only checked for format, and those images are not pulled. Strata is installed at v0.2.23. Its engine archive is the catalog's v0.2.22 asset, and that archive and the unpacked binary are checked against the recorded SHA-256 values. The previous Strata directory stays until the new install is recorded. The install creates its virtualenv with the harness's own Python (`python3 -m venv`). On Debian and Ubuntu that module is the `python3-venv` package. The install then runs `pip` (or `uv pip`) for the terminal's Python requirements on the host, as you, with no hash check.
- Every built image passes the certificate trust check before it is recorded. A refreshed image takes its final tag only after the second check passes. Strata has no image, so it does not take that scan. It is recorded after the two SHA-256 checks, a clean checkout, and an offline `import sys` of the new virtualenv.
- `$A770B_DATA/engines.lock.json` records installed builds. A write that replaces the lock copies the previous bytes to `engines.lock.json.bak`. The image a serve uses is chosen in this order: the image variable in the environment, the lock, a vLLM row's `vllm_image`, then the compose env file. A value set in `builder.env` is exported into the environment and beats the lock. One you exported before the harness starts still wins over `builder.env`.
- The SGLang build also writes the host overlay files and an `overlay.env` listing their paths. Nothing reads that file automatically; copy its lines into your SGLang env file. The expert pack and the compile cache paths stay yours to set.

The SGLang, vLLM-EXL3 and Strata recipes have not had a full build from public sources.

### Profiles

- Registry rows accept `artifact` (source repository, revision, file hashes), `engine_tested` and `image_options`. All three are optional. A row that does not name `engine_tested.recipe` gets its backend's default recipe (`llama-vulkan`, `llama-sycl`, `vllm`, `sglang` or `strata`). For a container backend, a lock build of that recipe is served ahead of the compose env file. The lock holds one active build per recipe, used for every row of that recipe whatever its `engine_tested.build`. `engine build llama-vulkan` and `engine build llama-sycl` default to `latest`; pass `--build <id>` for a measured build. Only a vLLM row that names `vllm_image` and no recipe skips the lock.
- The vLLM-EXL3 row names recipe `vllm-exl3`, so an installed `vllm-exl3` build is used ahead of its `vllm_image`, and an exported `A770B_VLLM_IMAGE` still wins over both.
- `qualify export` writes `artifact`, `engine_tested` and `image_options` from the profile row only when the serving evidence confirms them.
- `image_options` is limited to an allow-list of container environment variables. The only name today is `GGML_VK_DISABLE_COOPMAT`. The Vulkan backend sets that variable to `1` when the row does not. A value you export yourself wins over the row.
- Shipped rows now carry `artifact`: repository, revision, licence, and the hashes of the files that were checked. Every hashed file matched the publisher listing at that revision (an LFS object id, or the publisher git id for a small file), so no row is missing `artifact`. The Inkling row's licence is apache-2.0, the base model's; the GGUF card itself names none. The Flash-Next EXL3 rows use `qwen-community-1.0`. The Strata row's `artifact.prepare` names the pack that turns its two IQ3_S shards into the prepared config the row serves.
- Those rows also carry `engine_tested`, except `flashnext` and `flashnext-ram24`, which omit it because no engine build was observed. Nothing was remeasured. The three B70 SYCL rows record llama.cpp `b12815` (commit `2a8bf0f`). A serve line `1 (2a8bf0f)` does not confirm that build number; `12815 (2a8bf0f)` does. Re-qualifying those three rows from the image they were measured on leaves `engine_tested` for the operator to fill in. The other llama.cpp rows match the `N (commit)` line their build prints.
- A copy of a shipped row that is retargeted to another backend or engine must drop or change its `engine_tested`, or the registry check refuses it.

### Fixes

- A profile recipe whose catalog backend is not the one being served is not used for the image. The serve uses that backend's own default, a pinned vLLM row still stays off the stock vLLM lock, and the notice names the row recipe and both backends.
- `status`, `stop` and removal of another checkout's server work without the compose image pins being set.
- The trust refresh reads certifi from `/usr/local/bin/python3`, or else `/usr/bin/python3`, when neither `/opt/venv/bin/python3` nor `/root/.venv/bin/python3` is executable.

### Documentation

- The engine commands, the lock and the image order, the row fields `artifact`, `engine_tested` and `image_options`, and what an engine build fetches are described in the running, security, prerequisites, catalogue and profile pages, in `SECURITY.md`, `README.md` and `skills/local-build/SKILL.md`. The SGLang, vLLM-EXL3 and Strata recipes are still described there as not fully built from public sources.

### Measurements

- Inkling 2 Mini on llama.cpp b12855 is recorded in the registry and documentation. The shipped `inkling2-mini-iq4nl-vulkan` row is that measurement: a 262,144-token window, `SUITE-1@2` with no reasoning budget (it was 2,048 tokens), cooperative matrices allowed, 19.0 tok/s decode at 8k. Those speeds need the dedicated Vulkan image on the catalogue page, which unsets `GGML_VK_DISABLE_COOPMAT`; the stock image that `engine build llama-vulkan` installs keeps cooperative matrices off (221 tok/s prefill at 8k). If you built `inkling-vulkan:b12602` for 0.6.11, rebuild it from the new `Dockerfile.inkling` at b12855. The earlier 65,536-token row remains in the measurements page as a replaced measurement. That page also records other Inkling trials from the same date, including a SYCL screen. ArcAngel and a third-party vLLM recipe are among them, and the harness does not serve either.
- A Qwen3.8 Flash Next Coder IQ1_M trial on Strata with an Arc A770 is recorded. It did not become a profile.

### Known limitations

- A moved upstream tag of stock vLLM is recorded under the tested build id `0.26.0-b2`, with no version check. `engine update vllm` resolves the catalog tag again and does not pull the digest stored for that id. The image's `vllm.__version__` is saved as `engine_version` and is not compared with the id. `engine build vllm` for that tested id still pulls the stored digest. Any other `--build` value the command accepts, a commit included, is pulled as `intel/llm-scaler-vllm:<value>` with no version check.
- The usage lines in `local-build.sh` omit `--sycl-target`. The option is accepted on `engine build` and `engine update`.
- `qualify export` copies result-level `row_artifact`, `engine_tested` and `image_options` onto the row without the serve-evidence check. No part of the harness writes those three result fields.
- The three B70 SYCL rows cannot re-confirm their `engine_tested` build. They record llama.cpp `b12815` (commit `2a8bf0f`), and the image they were measured on prints `1 (2a8bf0f)`, which the check refuses. `12815 (2a8bf0f)` would confirm it.
- The shipped Inkling row's cooperative-matrix speeds need the catalogue's dedicated Vulkan image, which unsets `GGML_VK_DISABLE_COOPMAT`; a stock `llama-vulkan` image leaves them off, and `inkling-vulkan:b12602` from 0.6.11 must be rebuilt.

Update installed copies of the skill.

Checked on a fresh checkout of the merged tree before the version bump, which changes only the version number: 1,938 tests passed, 6 skipped, and both self-tests passed.

## 0.6.11

**Security fix: values from data files are no longer run by the shell.** In 0.6.10 and earlier, loading the harness with a registry file, a cards file or a `--profiles-file` written by someone else could run commands on your computer, outside the sandbox, through shell characters in a text field. A context window that is not a whole number could do the same. Values now reach the shell literally or are refused. If you load registry files you did not write, update before you do it again. The repository's own registry and card files load exactly as before.

Related changes in the same fix:
- Extra server words are no longer matched against file names on your computer.
- Docker Compose no longer interpolates `$` in values the harness writes into its override file, so they cannot pull your environment into the server's arguments. A server kept from an earlier version whose arguments hold `$` is restarted once.
- Values exported by the caller still win over `builder.env` in a POSIX-mode shell and in a bash built without programmable completion.

No card was remeasured for this release. Update installed copies of the skill.

Checked on a fresh checkout of the merged tree before the version bump, which changes only the version number: 1,829 tests passed, 6 skipped, and both self-tests passed.

## 0.6.10

**New documentation.** The README is now a short description of the project. Profiles, running, profiling, kit tests, measurements, security and a new prerequisites page are in `docs/`, built from `docs/src/` and the registry. The operating guide, the new-host notes, the model ledger and the old table renderers are removed. The skill text and the constitution snippet are rewritten, so refresh installed copies.

**A new `report` command.** It says, without changing anything, which engines and profiles this host can run now.

**Slow runs are no longer failed.** Replies, long prompts, model loads and waits have no time limit unless the caller sets one. This closes the known limit listed for 0.6.9.

**Qualification admission.** A run is admitted when the kit prompt fits the usable window, with no fixed margin. A row's recorded request peak is reported and does not refuse a run.

**Arc A770 video memory** is read from the driver where the monitor reports only a percentage.

**The builder's boundary is tighter.** A tool call outside the seat is refused and the run continues. Symlinks the model made are left out of the patch, and `verify` refuses a patch that creates or retargets one. OpenCode does not start on a seat that holds project configuration. SGLang starts with its server key kept off command lines and out of the container log.

**Profiles measured since 0.6.9**, all on `SUITE-1@2` with 3 of 3 counted coding stages and a 3/3 depth probe on each row's recorded run.

| Profile | Window | VRAM after load | Decode at 8k (llama-benchy) | Reference exercises |
|---|---|---|---|---|
| Arc A770, Qwen3.8-27B IQ3_S, SYCL | 122,880 | 13.76 GiB | 13.0 tok/s | passed |
| Arc A770, Qwen3.8-27B IQ3_S, Vulkan | 196,608 | 14.72 GiB | 6.4 tok/s | passed |
| Arc Pro B70, Qwen3.8-27B Q6_K-OQ8, SYCL | 122,880 | 25.02 GiB | 22.8 tok/s | passed |
| Arc Pro B70, Qwen3.8-27B Q6_K-QKV8-MTP, SYCL | 122,880 | 25.35 GiB | 22.5 tok/s | 2 of 3 |

The A770 Vulkan row is slow: its counted stages took 1,092 to 6,361 s. An earlier run of the OQ8 row passed 2 of 3 counted stages, and its entry says so.

Checked on a fresh checkout of the merged tree before the version bump, which changes only the version number: 1,793 tests passed, 6 skipped, and both self-tests passed.

## 0.6.9

**Qualification runs on its own.** `local-build.sh qualify` runs the screen, the speed, window, depth and memory measurements and the kit suite as a detached job that survives its caller, then writes a result and an exportable profile row. It covers llama.cpp, vLLM, SGLang and Strata. Runs are contained so that a memory runaway inside one is stopped. SGLang qualification was not exercised for this release.

**Kit version 2 (`SUITE-1@2`).** Task and reference briefs no longer point at files the builder's seat does not hold, which could end a stage with an empty change. Rows measured on `SUITE-1@1` keep that label and are not compared with `SUITE-1@2` rows. A profile and its export show the kit version.

**Managed Strata moves to v0.2.23.** The harness holds every configured engine argument, requires a stated VRAM reserve, and checks the running engine's command line against the config. A prepared config must now state `--vram-reserve-mib`; see the Arc Pro B70 recipe in `docs/OPERATING.md`.

**Fixes to what a qualification records.** llama.cpp request sizes are read from real server logs. A vLLM or SGLang run can export without a host-buffer figure the engine does not print. An exported row carries only the benchmark's measurement options. A profile's request figures come from the counted stages only.

**Profiles measured again on the Arc Pro B70 (32 GB), `SUITE-1@2`, all at a 122,880-token context.** Counted coding stages passed 3 of 3 on each row's recorded run. The 28.8 GiB cap is checked after load.

| Profile | VRAM after load / peak | Decode during the kit | Reference exercises | Depth probe at 100k |
|---|---|---|---|---|
| Qwen3.8-Flash-Next IQ3_S, Strata | 26.98 / 27.21 GiB | 32.1 tok/s | passed | 3/3 |
| Qwen3.8-27B UD-Q6_K, llama.cpp SYCL, no thinking cap | 24.32 / 24.59 GiB | 22.8 tok/s | passed | 3/3 |
| Qwen3-Coder-30B int4, vLLM, gpu-memory-utilization 0.90 | 28.76 / 29.58 GiB (peak above the cap) | 19.5 tok/s | 0 of 3 | 2/3 |

Repeat runs did not always pass every stage; the vLLM row states its own record over three runs.

**Known limit.** The smoke, depth and sweep requests still carry time limits, so a slow engine can record a failed or missing check that says nothing about its work.

Checked on a fresh checkout of the released tree: 1,535 tests passed, 6 skipped, and both self-tests passed.

## 0.6.8

Each engine is profiled with its own statistics switches, written down once in a table in the harness. A start applies them, refuses an extra flag that would defeat them (including the underscore spelling vLLM also accepts), and records on the profile row which switches it used and whether each took effect. If llama.cpp's verbosity switch is not confirmed, the four statistics that depend on it are written empty.

The useful window of a profile no longer comes from a decode-speed rule. It is the served context, unless the operator sets a prefill limit with `A770B_ABSORB_MAX_S`, in which case it follows the measured time to first token at the 8k and far-end points of the window sweep. Decode speed is recorded and gates nothing. Profiles made before this release keep their old value and are read as made under the old rule.

The README catalogue now names the depth or context behind every figure: speeds at 8k, the far-end speed at its own measured depth, and memory at the served context.

Measured on a fresh checkout of the release commit: the full test suite passes (1,161 tests) and the harness self-test passes. The committed registry files are unchanged.

## 0.6.7

The reply limit follows the served context. It is half that window, and it is never above 32000. When the half is below 4096 and the window is at least 8192, the limit is 4096. A profile output token or an exported output token still wins. A 32768-token window still sends 16384. A 65536-token window sends 32000.

A profile can now carry the peak request from a kit suite: the largest prompt, the largest completion, how many replies stopped for length, and the prefill and decode rates that suite already printed. A suite that measured none of those does not erase an existing record.

No new server flags.

Checked on a fresh checkout of bcad7d3: 1113 pytest tests passed, and the harness selftest passed.

## 0.6.6

A profile run whose OpenCode directory is not selected installs OpenCode 1.19.6 when PATH is not OpenCode 1, and does not grade the profile for that mismatch. An explicit directory is used as given. Doctor does not download.

The linux x64 release asset checksum is 47734e08968b30cc22a0bffb6d9feeed76ad4aa743213a12122040392d09a057. The archive has one regular file, named opencode. The extracted binary prints 1.19.6 and its `run --help` lists `--dir`. The linux arm64 asset checksum is 5b68c1f4c5e75b4134e664cc8f36d634d64208d4fcfe5bcf3b48bab699c2dbac.

A fresh checkout of the change passed 1097 pytest tests and `tests/selftest.sh`.

## 0.6.5

A card run starts only on OpenCode 1.

The qualified release is 1.19.6. `A770B_OPENCODE_BIN` selects that binary's directory. Empty means PATH. The gate refuses a binary that is not 1.x, or whose `run --help` has no standalone `--dir` token. `--directory` and `--dir=` do not count. The refusal names the selector and the qualified release. Bubblewrap's own `--dir` arguments stay.

Argument, profile, and fit checks still refuse first. The gate runs before the card lock and before a server is attached or started, so OpenCode 2 cannot spend a card run. Ladder, sandbox, build, measure, and doctor use the same gate. Doctor reports the miss and continues.

A fresh checkout of the change passed 1082 pytest tests and the harness selftest. No card run was started for this pin.

## 0.6.4

Harness bug fix.

A bare GGUF task rung exported the model, context and KV type and left the card, mode and backend empty. The unmarked keep then accepted a server that had no live identity file, and the rung exited 3 before any stage ran.

The keep now writes that identity or refuses the server. The check that refuses a server with no identity is unchanged. An empty card still fails closed after one reload.

On an Arc A770, the same bare-GGUF stage was run again at context 16384 on llama.cpp SYCL build 12679. The unmarked start left no identity file. The rung then wrote one naming card a770, mode inference, backend sycl and profile candidate, and the serving selection was published as verified. Device plus KV buffers were 14869.56 MiB (14.521 GiB), under the 15.3 GiB cap. The stage was stopped after that check, so the suite is not a kit pass and no registry row was added.

## 0.6.3

A stopped run is no longer graded as a finished result. The capture is kept, the verifier does not run, and the stage is recorded as interrupted with quality unknown. The suite report refuses to publish that run as a profile.

The harness records host RAM, swap, and cgroup limits separately from VRAM. Catalogue prefill and decode speeds are shown to one decimal place. The registry keeps the raw measurement.

Stopping a run ends the leader and the recorded worker group. The watch that does that does not hold the card lock or the seat lock.

## 0.6.2

### Inkling 2 Mini on Arc Pro B70

- Adds `inkling2-mini-iq4nl-vulkan`, using ggml-org IQ4_NL weights and llama.cpp b12602 Vulkan on Arc Pro B70. See the [operating guide](https://github.com/KanenasInGreece/a770-builder/blob/v0.6.2/docs/OPERATING.md) for the pinned artifacts and image recipe.
- The 65,536-token configuration completed a 62,949-token context sweep at 86 prompt tokens/s and 6.8 generated tokens/s, peaking at 24.22 GiB. The separate 8,192-token throughput run measured 106.0 prompt tokens/s and 11.0 generated tokens/s.
- Passed all counted coding stages, the design gate and all three reference checks at depth. Qualification applies to this Vulkan build and weight artifact. The evaluated Intel XPU vLLM build did not support Inkling 2 Mini's looped architecture.
- The harness reserves reasoning headroom for depth checks independently of the speed measurement. The README explains how model, runtime and quantization are selected together for the builder.

## 0.6.1

### Strata on Intel Arc Pro B70

- Added managed Strata serving, health, stop, HTTP benchmarks, and the profiling ladder. The skill uses a prepared config, verifies the selected Level Zero card, and ties the server to its recorded owner. The explicit attachment path remains available.
- Added the `qwen38-flash-next-iq3s-strata` profile for ISTA-DASLab Qwen3.8-Flash-Next GSQ-RCO IQ3_S on Strata v0.2.17 with SYCL engine 0.1.63. The server used a 32,768-token context, int8 KV, and native suffix drafting at `--spec 2`.
- The B70 measured 25.64 GiB after load and a 27.70 GiB pinned host mirror. Three 8,192-token benchmarks averaged 1,337 tok/s prefill and 28.7 tok/s decode. The context sweep reached 31,632 input tokens at 33.5 tok/s decode. The depth probe passed 2/3, and the coding kit passed all three counted stages.
- Speculative decoding is qualified per model artifact, engine build, backend, and card. Published profiles record the settings used for their measurements.

## 0.6.0

Add the measured Intel Qwen3-Coder 30B-A3B INT4 AutoRound profile for one Arc Pro B70 with Intel LLM Scaler 1.5.

- 101,024 tokens served, with the depth probe passing 2/3 near 100K.
- At a 100,000-token prompt, llama-benchy measured 2,215 tok/s prefill and 19.42 tok/s decode.
- 26.77 GiB after load and 27.59 GiB sampled peak VRAM.
- 3/3 counted coding-kit stages and 0/3 public reference exercises.
- Selects the GPTQ loader for the existing GPTQ-packed tensors through a runtime metadata override.

The B70 model ledger records the pinned checkpoint revision, serving image, and qualification setup.

## 0.5.10

### Changes

- Protect disposable suite seats before replacement and serialize seat and card ownership across suite, ladder, and standalone commands.
- Bind serving cleanup to the container created by the invocation and keep ownership evidence when Docker cannot confirm cleanup.
- Keep unavailable telemetry explicit. Associate grader and server evidence with the run that produced it, serialize registry updates, and preserve binary patches.
- Make release publication retry the same version when the tag or GitHub release is pending.

### Validation

- 792 pytest tests passed.
- The harness selftest and offline sandboxed kit selftest passed.
- Shell syntax and Git whitespace checks passed.

### Upgrade note

A suite seat created before this release has no ownership nonce. Use a new seat path for the first run after upgrading, or move an existing seat aside after checking its contents. The harness refuses to replace directories it cannot identify as disposable.

## 0.5.9

This release drops the compromised emSign ECC Root CA - G3 root from the server images and refuses uv and uvx older than 0.13.4. No card was remeasured and no speed changed.

### Compromised emSign root in TLS trust bundles

In October 2026, eMudhra intermediate keys that chain to the root named `emSign ECC Root CA - G3` were compromised. A client that still has that root in its own bundle will accept a certificate an attacker signs with those keys. Three roots with similar names, `emSign Root CA - G1`, `emSign Root CA - C1`, and `emSign ECC Root CA - C3`, were not part of that incident and are not what this change removes.

The packages that still trusted the compromised root, and the versions that stop trusting it:

- certifi below 2026.10.19 (GHSA-6q48-6c7w-9gw2). This tree uses certifi 2026.10.23. The 2026.10.18 upload was the first removal; 2026.10.19 put back the unaffected emSign roots and is the floor.
- uv below 0.13.4 (GHSA-hq85-5cpj-mr62). uv carries its own copy of the bundle, so an updated operating-system store does not fix an old uv. This tree uses the uv 0.13.5 static binary.
- pip below 26.2.2. Older pip vendors its own certifi and keeps trusting the root after the operating system has dropped it. A distribution pip that reads only the system trust store follows that store.

What the review found on the host, and what was not bumped:

- The `uv` on `PATH` was already 0.13.5, and its binary does not contain the root.
- The tool set this project installs with `uv run --with` and `uvx --from` resolves to pytest 9.1.1, pytest-asyncio 1.4.0, tokenizers 0.23.3, huggingface-hub 2.3.0, certifi 2026.10.23, and shellcheck-py 0.11.0.1. An OSV query of that set reported no known vulnerabilities. There is no project lockfile to retarget.
- No `cacert.pem` under the seat cache or the uv cache still named the root.

What was still exposed, and what changed:

- `harness/env.sh` now refuses to load when `uv` is missing or older than 0.13.4. The sandbox bind-mounts whichever `uv` is on `PATH`. An older binary would make package fetches from the host trust the compromised root. The check runs before any path or knob is read.
- Vulkan llama.cpp. The previous pin was build 10902 (`sha256:33ed2a8936e94ac893a50eed3d2958141d352198233d107e58c1c7ee3b96a9b4`). That image had certifi 2026.07.22 and uv 0.12.13, and the root was present. It is also inside the window for CVE-2026-107183, a use-after-free in llama.cpp's chat-template mapper, fixed before build 11393 and reachable through `POST /completion` when a chat parser is in use. The tracked example and this host's `compose/a770-vulkan.env` now pin `ghcr.io/ggml-org/llama.cpp@sha256:f0be303ba81eafe6abd5d4a7aef4eaa64a6b394b5c5878280598b3fbcb790ba6` (build 11870). Inside that image: Python 3.13.17, certifi 2026.10.23, uv 0.13.5, and the root is absent from the bundles and from the uv binary. No local rebuild was required.
- Intel SYCL llama.cpp. The previous local pin was `sha256:7b4905e41d2720bfccf390e78e938e8148329b3da9467d3f1b008f0efc44cd97`. The current upstream full image is build 11870, `sha256:b763b3587a8fd40f7575d8a12b38071cc2ed8a88086925e6936da7727723412f`. Its virtualenv already had pip 26.2.2 and certifi 2026.10.23. Ubuntu's pip under `/usr/lib/python3/dist-packages` still had the root, and that pip cannot be uninstalled (Debian shipped it without a RECORD file). `compose/refresh-ca.Dockerfile` keeps the server binary, copies the virtualenv's clean bundle over every `cacert.pem` that still contains the root, and refuses to finish if the root remains. This host's built image is `a770-builder/llama-intel-ca@sha256:91db58024af05b9fe6ea1eb928b654781bc757926d40207c50a178789f0cc68f`. The named system certificate is gone, the conf line is gone, OpenSSL does not read that subject from the system bundle, and a text scan of the other bundles found zero copies of the root. The unaffected emSign roots C3, C1, and G1 remain. The entrypoint is still `/app/tools.sh`.
- vLLM. `intel/llm-scaler-vllm:0.26.0-b2` and the tag `1.5` are the same image, `sha256:52218ad85513ab6686d4c090c83c2bd8c5b02423c63aa4dabd41837fe641fe3b`, published before the incident, with certifi 2026.07.22. No newer published tag of that engine is past the incident. The experimental `0.31.0-b1` tag is also older than the incident and was not used. The same Dockerfile upgraded the virtualenv to pip 26.2.2 and certifi 2026.10.23 and replaced the Ubuntu pip bundle. This image has no uv binary. This host's built image is `a770-builder/llm-scaler-vllm-ca@sha256:d321efe647fbde0ebcc710e83e1ebddf3bf6d698416ef09f29537d8144df6aa5`. The named system certificate is gone, the conf line is gone, OpenSSL does not read that subject from the system bundle, and a text scan of the other bundles found zero copies of the root. The entrypoint is still the oneAPI `setvars` line followed by `vllm serve`.
- Flash-Next SGLang. The trial image `sha256:24c872759256d4b0d3b9d0419ebdf6f3547e0fdbd3891fbb9f90e32ad255c94f` vendors certifi 2026.07.22 and uv 0.12.16. The registry listing for a newer tag was refused, so there was no newer image to retarget. The Dockerfile upgraded pip and certifi, replaced uv with 0.13.5, deleted the uv and pip wheel caches (a cached wheel still held the old bundle after the first attempt), and replaced the remaining bad bundles. This host's built image is `a770-builder/sglang-flashnext-ca@sha256:b8bf61f86109262b3fa42a7512d388f74135ae52be9af45e040d77646b81e5ee`. `uv` and `uvx` both report 0.13.5 and do not contain the root. The named system certificate is gone, and the grpc roots bundle no longer contains the root's name. The entrypoint is still `/opt/entrypoint.sh`. The measured registry row keeps the old digest: that row is a record of a run, not the image to start.

The three local image ids exist only on the machine that built them. Another host builds `compose/refresh-ca.Dockerfile` from the base digest named in the matching `compose/*.env.example` and pins the id that build prints. The tracked default is the local tag, not the vulnerable upstream digest, so a checkout that has not built the refresh does not start the old image. `local-build.sh doctor` still warns while an env line is a tag rather than an id.

Compose sets the container user from `A770B_CONTAINER_UID`. The Dockerfile's `USER root` applies to the build. The server process user is unchanged.

### Review of that change

A read of the first commit found holes in the rebuild and in what a host can still start. The fixes:

- The uv binary is copied from `ghcr.io/astral-sh/uv` digest `sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff`, not from a floating tag. Every file named `uv` or `uvx` under the image is replaced, and each of them is scanned.
- pip 26.2.2 and certifi 2026.10.23 are installed with `--require-hashes`. A download that travels through the old trust store cannot substitute a different wheel. The hashes are the PyPI wheels `fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70` and `e9b54de76e530bb6cf0ccd036787103acb58fd42ba930ea8bf948ddbaa2f61d1`.
- The build fails if the root remains in any `cacert.pem` or in `ca-certificates.crt`. The system store is not replaced with the certifi bundle. A text scan of that store missed the certificate: its name is inside the certificate, not written out as text. The earlier check could treat a mixed `find` result as clean. The result is now the list of files that still contain the root.
- The Intel, vLLM, and SGLang compose files set `pull_policy: never`. The default name is a local build. Without that, compose would pull `a770-builder/...` from Docker Hub, a name this project does not publish.
- Serve refuses four published digests that still contain the root: Vulkan `33ed2a8936e9`, the older Intel pin `7b4905e41d27`, vLLM `52218ad85513`, and SGLang `24c872759256`. Doctor warns on those names and still passes. A digest that is not one of those four stays silent.
- The measured vLLM row names the local image `exl3xpu:b70-15ded2f`. That name stays in the registry. On this machine the image's virtualenv certifi was 2026.07.22, so it was rebuilt with the same Dockerfile and tagged with the same name. Its local id is now `sha256:1447e63c1a928413355270edbfa46d31d6ae974e394c68d4cd4128c5122cea22`. That rebuild, and the three tags above, finish only when the fingerprint list is absent from the certificate bundles. Four shared libraries still contain the root and are left in place, as the next paragraph says. The entrypoints are unchanged.

A second read of the same change found paths that still started the old bytes:

- Serve was reading only an exported image variable. The pin in the gitignored env file, which is what compose interpolates, was not checked. Serve now reads that file too, and a one-shot bench uses the same check.
- The SYCL base `sha256:b763b3587a8fd40f7575d8a12b38071cc2ed8a88086925e6936da7727723412f` still has the root in Ubuntu's pip bundle. The new-host notes were telling a host to pin that digest and serve it. Those notes now say it is a build input. Serve refuses it, and doctor warns on it.
- The measured name `exl3xpu:b70-15ded2f` is not a digest, so the digest list cannot see a stale local build. Serve scans that name for the root before starting it.
- The rebuild now copies `uv` and `uvx` as two binaries. A directory that cannot be listed, or a file that cannot be read, fails the build. The scan includes `/home`, `/srv`, `/var`, `/app`, and `/workspace`. Wheel caches under those trees are removed.
- A `uvx` on `PATH` older than 0.13.4 is refused, the same way an old `uv` is. The harness asks `uvx --version` before it will load. A dry-run stand-in answers that probe and records a call only when the bench actually runs.

The certificate file in the system store does not contain the root's name as text. OpenSSL reads it from the certificate itself. The file is `/usr/share/ca-certificates/mozilla/emSign_ECC_Root_CA_-_G3.crt`, and `/etc/ca-certificates.conf` lists it. `update-ca-certificates` removes a certificate only when that line starts with `!`. Deleting the line and the file first leaves the symlink in place and reports that nothing was removed. The rebuild marks the line, rebuilds the store, then deletes the certificate, the symlink, any link whose target is that certificate, and the conf line, and rebuilds the store again. It does not copy the certifi bundle onto the system store, and it does not follow a symlink while replacing a bundle. A bundle that still contains the root's name as text, including one that is not named `cacert.pem`, is replaced. The build fails if the named certificate remains, if a link to it remains, or if OpenSSL still reads that subject from the system bundle. A text search misses a bundle that stores the root only inside the certificate. The rebuild asks OpenSSL for the subject of every `.pem`, `.crt`, and `.cer`, and it replaces a bundle whose subject is that root. `uv` and `uvx` are replaced and scanned in every top-level directory. The same subject check runs before the measured local image starts. A server that is already answering is kept only when it is this project's only container and the trust check accepts that container's image. No container, a failed lookup, or two containers is not a keep. The check refuses a tag when the resolved image id or a repo digest is one of the published bad images, then scans that id. Serve starts that same id. An empty image name does not fall through to the compose file's default tag. A certificate file in PEM form, `BEGIN CERTIFICATE`, `BEGIN TRUSTED CERTIFICATE`, or `BEGIN X509 CERTIFICATE`, that OpenSSL cannot parse fails the rebuild and fails the scan. A trust-directory file is read the same way when its name is the 8-character subject hash plus `.0`, `.1`, `.2`, or a later number. A library whose name ends in `.so.1` is not that file. A certificate is refused when its SHA-256 is the compromised root or one of the sixteen compromised intermediates, even when the file never contains the root's name. That list is the certificates whose keys were disclosed, including the copies cross-signed under another issuer. AAA Certificate Services is not on it, and neither are `emSign Root CA - G1`, `emSign Root CA - C1`, or `emSign ECC Root CA - C3`. An empty image id is a refusal.

A later read found four holes in that check. A fingerprint file that already exists, including an empty one or a symlink to `/dev/null`, was treated as the list, so the name check was all that remained. The check now writes the nineteen published SHA-256 values into a directory it creates, and it fails if that file is a symlink or is not those nineteen lines. The values are the ones in Mozilla Bugzilla 2083449, the bug description and comment 2, as republished by Tanium from that bug. `GHSA-6q48-6c7w-9gw2` is the certifi advisory that removes the root. A trust-directory name that is a symlink is read, including when the target has no certificate extension, and a `.der` file is read too. The link is removed rather than written through. Replacing a bundle still does not follow a symlink, and a shared library is not overwritten with a certificate. The same pass text-scans `uv`, `uvx`, Java `cacerts`, NSS `cert8.db` and `cert9.db`, `libnssckbi`, shared libraries (including `hf_xet`), Rust `.rlib` files, and `webpki-roots` sources. A `uv` binary or a shared library that still contains a compromised name fails the build. A Java keystore that still contains one after the `emsigneccrootcag3 [jdk]` alias is removed is deleted. An NSS database, a Rust rlib, or a webpki-roots source file that contains one is deleted. AAA Certificate Services stays out of the fingerprint list and is not removed from the system bundle. The scan does not read every executable in the image. A compressed archive that does not store one of those names in the clear is outside this pass. Serve uses the same lists and does not delete files while it scans. Four shared libraries still contain the root because they embed `webpki-roots` 1.0.9 (RUSTSEC-2026-0381). The fixed crate is 1.0.10 or newer, and 1.0.11 is the current release. PyPI has no newer `openai-harmony` than 0.0.8 (uploaded 2025-11-05) and no newer `outlines-core` than 0.2.14 (uploaded 2026-01-09). The vLLM image has no Rust compiler, so this refresh cannot rebuild them. The build leaves four installed files in place and does not refuse the image because of them. The path has to be exact: `/opt/venv/lib/python3.12/site-packages/openai_harmony/openai_harmony.abi3.so`, `outlines_core/outlines_core.cpython-312-x86_64-linux-gnu.so` under that same `site-packages` directory, and `sglang/srt/rust_extensions/_server.cpython-312-x86_64-linux-gnu.so` and `_multimodal.cpython-312-x86_64-linux-gnu.so` under it. The SHA-256 has to match as well. The vLLM and exl3 copies of Harmony share one digest, and the SGLang copy has another, so five digests are written in the check. A file of the same name anywhere else, including another virtualenv, `/tmp`, or `python/build`, fails the build. Before that check the build removes `/root/.cargo`, `/sgl-workspace/sglang/rust/target`, and `/sgl-workspace/sglang/python/build`. Those are build leftovers, and the ring template `ed25519_pkcs8_v2_template.der` lives in the Cargo home. A certificate under any other directory, including one named `.cargo`, is still read. They are not the bundle pip or uv reads. They do carry their own HTTPS client, so a call those libraries make still trusts this root: Harmony downloads its encoding files when they are not cached, Outlines can fetch through its Rust client, and SGLang's `_server` is part of a server process. The exception is those four paths and those five digests. It does not expire by itself. A later wheel built with `webpki-roots` 1.0.10 or newer is the replacement, and the exception has to be removed in the same change. Any other shared library that contains a compromised name fails the build. A `uv` binary that still contains one fails the build. A file that merely contains the name is not overwritten with a certificate. A DER file in the trust walk that starts like a certificate but that OpenSSL cannot parse fails the build.

### What this host still has

- `/bin/uv` and `/usr/bin/uv` are 0.12.24 and still contain the root. `/bin/uvx` and `/usr/bin/uvx` are the same version. A text scan of those two `uvx` files did not find the root's name. The harness still refuses them, because a `uvx` older than 0.13.4 is below the floor. None of them is the binary on `PATH` (`~/.local/bin/uv` and `~/.local/bin/uvx` are 0.13.5). The harness refuses to start if a shell puts an older binary first.
- Fedora's `python3` is 3.14.8, and the RPM pip is 26.0.1. That pip reads the system trust store, and the store on this machine does not contain the compromised root. Updating those RPMs needs administrator rights, which this session did not have. No `.python-version` file was added: pinning the managed 3.14.9 would change which interpreter `uv run` selects.
- Reinstalling Ubuntu's `python3-pip` inside a refreshed image would put the old bundle back. The serve path does not run apt. A rebuild of the Dockerfile is the way to restore the replacement.
