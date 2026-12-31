# Running the seat

This page covers installing, configuring and operating the `local-build` skill day to day. Measured profiles and per-model recipes are on [catalogue.html](catalogue.html); measuring a model and adding a profile are on [profiling.html](profiling.html); the packaged coding suite is on [kit-tests.html](kit-tests.html); the sandbox boundary, image trust checks and what the harness touches on the host are on [security.html](security.html).

## Prerequisites and host requirements

- **Linux with unprivileged user namespaces and the Intel GPU kernel driver.** The sandbox uses `bubblewrap` (`bwrap`), which needs unprivileged user namespaces. Intel Arc cards use the `xe` or `i915` driver (Linux 6.8 or newer). macOS has no `bubblewrap`, and Windows is not a target.
- **One operator per host.** The account running the skill must belong to `docker` and `render` (usually `video` too) and be able to open `/dev/dri/renderD*`. **Never** install this skill for a second OS account or put a service user in `docker`; `docker` is root-equivalent. Other users who need the model are HTTP clients of a port the operator already served, never callers of `run` or `serve`.
- **Container runtime.** `docker` with the `docker compose` plugin on `PATH`. Every managed llama.cpp, vLLM and SGLang server runs in a container (`A770B_SERVE=compose` is the only serving mode).
- **Host binaries.**
  - Checked by `local-build.sh doctor`: `python3`, `bwrap`, `socat`, `uv` (0.13.4 or newer), `curl`, `git`, `flock`, `timeout`, and `nvtop` (needed for VRAM readings and cap enforcement, unless `A770B_ALLOW_NO_NVTOP=1` on a card that draws no desktop). `harness/env.sh` refuses to start when `uv` or `uvx` on `PATH` is older than 0.13.4, because older bundles trust a compromised root certificate (see [security.html](security.html)).
  - Required by `harness/sandbox_run.sh`, not checked by `doctor`: `setpriv`.
  - **OpenCode 1**, qualified at 1.19.6. OpenCode 2 dropped `run --dir` and is refused. `A770B_OPENCODE_BIN` names the directory holding `opencode` and is used as given. When it is empty, `PATH` is used, then the harness install under `A770B_OPENCODE_HOME`. A run does not download. If neither is OpenCode 1, the command fails offline and names `local-build.sh setup-opencode --yes`. Without `--yes` that command prints the archive, the URL, that the size is not known, and the destination, and downloads nothing. `A770B_OPENCODE_FETCH` does not install anything.
  - Optional: `systemd-run`, `systemctl` and `journalctl` (out-of-memory tracking, GPU reset checks and detached qualification jobs); `ss` (an attached server's cgroup).
  - For the profiling kit only: system `node` (a version manager under your home directory is invisible inside the sandbox), `cmake`, `make` and `g++` (see [kit-tests.html](kit-tests.html)).
- **GPU user-space drivers.** The container images carry their own Vulkan or oneAPI / Level Zero runtimes, so the host needs no Vulkan packages for them. Managed native Strata uses the host's Level Zero loader (`libze_loader.so.1`) and an operator-prepared Python environment.

## Install

1. **Clone the repository** to the path `A770B_PROJECT` will name (default `~/local-ai/A770_Builder`):

   ```bash
   git clone https://github.com/KanenasInGreece/a770-builder.git ~/local-ai/A770_Builder
   git -C ~/local-ai/A770_Builder checkout vX.Y.Z
   ```

   `vX.Y.Z` is a release tag. The `VERSION` file in that checkout names the release. This route does not use `npx`.

2. **Create the seat.** The seat (`A770B_SEAT`, default `~/local-ai/seat`) is the working tree the sandboxed model edits. Make it a standalone Git clone of the target repository:

   ```bash
   git clone <target-repo-url> ~/local-ai/seat
   ```

   **Never** point the seat at a live checkout, a subdirectory, a symlink, or a linked worktree (`git worktree add`). A linked worktree shares `.git` with the live checkout; the guard refuses any tree whose `.git` is not its own directory. Where several projects delegate work, give each its own seat, and do work on the harness itself in a clone of its own.

3. **Warm the dependency cache on the host.** The sandbox mounts `A770B_UV_CACHE` read-only and runs `uv` offline. During a build, the sandbox reaches only the configured model server, through its bridge; verification runs without that bridge or its key. Sandboxed tests use this cache offline. The host launcher does not install OpenCode; run `local-build.sh setup-opencode --yes` once when the pinned binary is not already on the machine. Fill the cache once, again with extra package names whenever a brief's test command needs them:

   ```bash
   bash harness/warm_cache.sh                  # pytest and pytest-asyncio
   bash harness/warm_cache.sh httpx pydantic   # extra packages for your tests
   ```

4. **Create the builder configuration.** Copy `config/builder.env.example` to `~/.config/a770-builder/builder.env` (or `<project>/config/builder.env`) and set at least `A770B_CARD`, `A770B_VRAM_CAP_GIB` and `A770B_REFUSE` (see [Configuration](#configuration)).

5. **Configure the backend envelope.** For each backend you serve, copy its example (`compose/a770-vulkan.env.example`, `compose/a770-sycl.env.example`, `compose/vllm.env.example` or `compose/b70-sglang.env.example`) to the `.env` beside it and set the host's DRM nodes, group ids and pinned image (see [Containerized backends](#containerized-backends)).

   **Never** commit host-specific `builder*.env` or Compose `.env` files, API keys, or Hugging Face tokens. Commit only the example configuration.

6. **Install the `local-build` skill** into your coding agent's skill directory. Create the destination, then copy the skill's contents into it. That stays correct when the destination already exists.

   ```bash
   mkdir -p <agent-skill-directory>/local-build
   cp -a ~/local-ai/A770_Builder/skills/local-build/. <agent-skill-directory>/local-build/
   ```

   Or install that same copy with `npx`:

   ```bash
   npx skills add KanenasInGreece/a770-builder --skill local-build -g --copy
   ```

   `scripts/local-build.sh` finds the project from `A770B_PROJECT` in the environment, then the checkout it runs from, then `A770B_PROJECT=` in `${XDG_CONFIG_HOME:-~/.config}/a770-builder/builder.env`, then `$HOME/local-ai/A770_Builder`. `skills/local-build/CONSTITUTION_SNIPPET.md` is an optional standing-rule block for an orchestrating agent; `python3 harness/profiles.py render --installed --card <card> --mode <mode>` prints the installed card's one-line summary to place between its `local-build:installed` markers.

## Setup plan

Run `local-build.sh setup` right after cloning the project to see what this machine needs. It is read-only: it installs no OS packages, downloads no models, builds no images, and writes no files.

```bash
bash <skill-dir>/scripts/local-build.sh setup
bash <skill-dir>/scripts/local-build.sh setup --plan --json
bash <skill-dir>/scripts/local-build.sh setup --apply --yes --engines llama-vulkan
```

`setup --plan` prints the same plan as `setup`. Missing tools or a missing discrete Arc card appear as gaps and the command still exits `0`. An unknown, repeated, or invalid flag exits `2` and names that flag. The final line confirms nothing was changed and prints the matching `setup --apply --yes` command.

**What the plan checks and prints:**

- **Host and GPU:** distribution, version, kernel, root status, discrete Arc cards matching `config/cards.json` or `cards.local.json`, whether `A770B_CARD` is set to a known row, `/dev/dri` nodes, and `render`/`video` group ids. When a matched card's VRAM size cannot be verified, the plan notes that setup did not read `nvtop` and prints the next step for that address. If a builder-role card is present, it advises `A770B_CARD` only for builder cards, notes non-builder devices, and omits the set hint only when `A770B_CARD` already names a present builder card. If no builder-role card is present, it advises `A770B_CARD` and `A770B_CARD_ROLE=builder` unless both are already set, or advises adding `A770B_CARD_ROLE=builder` when only the card is set. An unknown PCI id prints the `cards.py propose` command.
- **Host tools and OS packages:** present/missing status and version for each required tool (`uv` must be `0.13.4` or newer). Missing OS tools are printed as text only and **never executed**: a `sudo dnf install` line on Fedora-family hosts, a `sudo apt install` line on Debian-family hosts (noting to add Docker's apt repository first when Docker is missing, per `docs/src/prerequisites.md`), and Fedora package names only on RHEL-like (including Oracle Linux, omitting `moby-engine`) and other distributions with a note that names may differ. `uv` is never in those package lines; when missing or below the `harness/env.sh` floor, the plan points to the `uv` install page in `docs/src/prerequisites.md`.
- **Existing configuration:** checks per-user `builder.env`, project `config/builder.env`, active `builder.<mode>.env` files, `engines.lock.json`, the seat repo, and model directories. Prints which exist and which key names are set in `builder.env` (**never** stored tokens or secret values), whether this host is a new install or an upgraded host (noting on an upgraded host without `A770B_SWITCH` that a different loaded model is replaced without asking and where a new user can add `A770B_SWITCH=ask`), and any unsupported lines as gaps.
- **Engines, OpenCode, and models:** there is no default engine. Without `--engines`, the plan lists every recipe in `config/engines.json` and selects none; any catalog entry without an estimate shows `size: not known`. This project publishes no images: container images are pulled or built on the host from public bases. For OpenCode, it shows whether OpenCode 1 is already selected or what `local-build.sh setup-opencode --yes` would download. Profiled models are suggestions only: the plan prints `local-build.sh models` and `local-build.sh fetch <profile>` and downloads nothing.
- **Planned actions:** a numbered list of what `setup --apply --yes` would write, keep, build, or warm, using the same rules as apply (omitting compose env steps when no chosen engine needs one, and keeping engines already recorded in `engines.lock.json`).

**Flags:**

- `--engines <a,b>`: recipe names from `config/engines.json` to select for `setup --apply --yes`.
- `--models`, `--store`, `--refuse`: colon-separated absolute paths.
- `--download-dir`, `--seat-repo`: one absolute path each.
- `--json`: prints one JSON object with keys `host`, `tools`, `card`, `config`, `engines`, `models`, `opencode`, `choices`, `actions`, and `package_commands`.

### Applying setup (`setup --apply --yes`)

`local-build.sh setup --apply --yes` applies the plan non-interactively. It **never** runs `sudo`, installs OS packages, starts a server, downloads model weights, overwrites existing settings, or writes `A770B_VRAM_CAP_GIB`.

- `--apply` without `--yes` prints the plan and the exact `--apply --yes` command, changes nothing, and exits `2`.
- `--yes` without `--apply`, or `--plan` with `--apply`, exits `2` and names the flags.
- `--json` writes one JSON object (`plan`, `preflight`, `steps`, `remaining`) to stdout and sends child command output to stderr.

**What apply refuses:** preflight checks run read-only and exit `2` before any write if any of these hold:

- The process is running as `root`.
- A tool needed by your chosen steps is missing or too old: `python3`, `uv` (or `uvx` if installed) below `0.13.4`, `curl` when OpenCode needs to be installed, `docker` with `compose` and `buildx` for container engines, or `git` for recipes that clone source.
- `A770B_SEAT` overlaps `A770B_REFUSE` by real path (values are expanded with `A770B_DATA`; relative or unexpanded paths are skipped).
- `A770B_DATA` does not expand to an absolute path, points to a non-directory, or is a dangling symlink (a symlink to an existing directory is accepted).
- Per-user `builder.env`, project `config/builder.env`, or an active `builder.<mode>.env` is not a regular file (or symlink to one), is unreadable, or contains an unsupported line (the error names the file and line number).
- A target file or directory is not writable, or a target that must not be a symlink (`compose/`, the OpenCode directory, a new `builder.env` parent directory, `setup.flock`, or a managed `compose/vllm.env`) is a symlink.
- `A770B_DATA` cannot be quoted in Docker Compose `.env` syntax when writing `compose/vllm.env` (for example, paths with `:`, newlines, or mixed quotes with `$`).
- An existing `$A770B_DATA/setup-manifest.json` is a symlink, not a regular file, or cannot be parsed, or `config/engines.json` / `engines.lock.json` is invalid when `--engines` is given.
- `A770B_CARD` names a known card whose role is not `builder`, and `A770B_CARD_ROLE` is not `builder`. The refusal is the same sentence `harness/env.sh` prints. The plan names that gap and still exits `0`.

**`builder.env` syntax understood by `setup`:** `setup` reads `builder.env` and active `builder.<mode>.env` **without sourcing them**, so no shell code is executed. It accepts blank lines, `#` comments, and plain (`KEY=value`) or `export KEY=value` assignments. Inside values it understands single quotes, double quotes, backslash escapes, earlier assignments in the loaded files, `$VAR`, `${VAR}`, `${VAR:-default}`, `${VAR-default}`, unquoted `~` at the start or after `:`, and empty-value fallbacks (such as an empty `A770B_DATA`). Any other line — or a value with unquoted whitespace, unquoted `;`, `&`, `|`, `$(`, or unescaped `$(` in double quotes — is a gap in the plan and refuses apply with file and line number.

**What apply does:**

1. **Per-user `builder.env`.** Appends shell-quoted keys only when they are unset or empty across per-user `builder.env`, project `config/builder.env`, and active `builder.<mode>.env`. If an active `builder.<mode>.env` sets a key empty, it shadows per-user `builder.env`, so setup leaves it alone and tells you to edit that per-mode file. Setup writes `A770B_PROJECT`. It writes `A770B_SWITCH=ask` on a new install only, never on an upgraded host. When an upgraded host leaves `A770B_SWITCH` unset, the remaining list notes that a different loaded model is replaced without asking and names the `builder.env` file where a new user can add `A770B_SWITCH=ask`. It writes `A770B_CARD` when one discrete Arc card matches a builder row. For path keys, it writes only the flags you passed: `A770B_MODELS`, `A770B_MODEL_STORE`, `A770B_DOWNLOAD_DIR`, `A770B_REFUSE`, and `A770B_SEAT`. Passing `--models` without `--download-dir` also sets `A770B_DOWNLOAD_DIR` to the first `--models` directory, unless `A770B_MODELS` is already kept or `A770B_MODELS` in the environment excludes it. New files are mode `0600`. Existing files are backed up beside the target before appending, keeping original bytes, permissions, and symlinks. `A770B_VRAM_CAP_GIB` is never written; measure it with `nvtop -s`.
2. **Compose `.env` files and vLLM by-path directory.** Written only for container recipes named in `--engines` (Strata needs none). New files fill in this host's DRM by-path nodes and `render`/`video` group ids (plus resolved card and render nodes for SGLang) and comment out `A770B_*_IMAGE` so `engines.lock.json` supplies the built image. Existing compose `.env` files are untouched, except a setup-managed `compose/vllm.env` whose `A770B_BY_PATH_DIR` is empty: setup creates `$A770B_DATA/dri-by-path` with only the builder card's two links (`../card0` and `../renderD128`), backs up `compose/vllm.env` if rewriting it, preserves its mode, and quotes `A770B_BY_PATH_DIR` in Compose `.env` syntax. Any non-empty `A770B_BY_PATH_DIR` or a pre-existing directory with other entries is left alone. If a kept file's `A770B_DRM_CARD` or `A770B_DRM_RENDER` by-path node differs from the configured card (or, for SGLang, a resolved `A770B_SGLANG_CARD_NODE` or `A770B_SGLANG_RENDER_NODE` differs), the file stays unchanged and the step line and one remaining item per file name every differing line's current and expected values.
3. **Engines, OpenCode, and `uv` cache.** Runs `engine build <recipe> --yes` for each chosen supported engine not already recorded as `tested` or `latest` in `engines.lock.json` (bring-your-own recipes remain manual). Installs OpenCode `1.19.6` via `setup-opencode --yes` only when no OpenCode 1 binary is selected. Warms `A770B_UV_CACHE` with `harness/warm_cache.sh` (a relative or unexpanded `A770B_UV_CACHE` is warmed without being recorded in the manifest). Prints remaining manual items at the end (such as `A770B_VRAM_CAP_GIB`, `A770B_REFUSE`, seat clone, missing host/compose steps, Strata/SGLang follow-ups, `local-build.sh models`, `local-build.sh fetch <profile>`, and `local-build.sh check <profile>`).

**Manifest, locking, and interruptions:** concurrent runs wait on `$A770B_DATA/setup.flock` with a notice and re-read config under the lock. Each created file, directory, symlink, and backup is recorded in `$A770B_DATA/setup-manifest.json`. Added keys, built engines, the OpenCode directory, and the tracked `uv` cache are recorded there too. Runs merge that record. A resource that already existed is not listed as created. That includes a symlinked data directory and its target. Setup records a sha256 for each file it writes. It refreshes that hash only when the bytes before the rewrite still match. If those bytes differ, the hash is removed and uninstall keeps the file. A file with no hash never gains one from a rewrite. An older manifest without hashes still loads. Uninstall removes a recorded file only when its recorded hash still matches. It leaves an engine sidecar in place while an engine is recorded. A recorded file that is already gone is dropped from the record. It removes a recorded directory only when that directory is empty once deeper paths in the same run are gone. An empty shared parent is removed after those paths. A non-empty shared parent is dropped from the record instead. A directory setup created under its own a770-builder folder is not a shared parent. A step failure exits `1`, and `Ctrl-C` exits non-zero without a traceback, after naming what stopped, what already changed, and the command to re-run.

## Uninstall

`local-build.sh uninstall` reads `$A770B_DATA/setup-manifest.json`. It prints what it would remove and what it would keep. It changes nothing and exits `2`.

`local-build.sh uninstall --yes` removes only recorded items that still match and sit in a directory setup writes. The heading is `uninstalled`. Those directories are the data directory, `${XDG_CONFIG_HOME:-~/.config}/a770-builder`, the project's `compose/` directory, and the recorded OpenCode and `uv` cache directories. Anything else is kept and named. A shared parent setup created outside those folders, such as `~/.config` or `~/.local/share`, is removed after the other removals when it is empty, and that removal is listed. When it is not empty it is dropped from the record. It is not named, and it does not keep the record. A directory setup created under its own a770-builder folder, including the OpenCode folders under `XDG_DATA_HOME`, is not a shared parent. It stays in the record while it exists.

A file goes only when its recorded hash still matches. A recorded directory goes when it is empty after this run removes what it holds. Deepest paths go first, and the plan without `--yes` names the same paths. The `uv` cache and the OpenCode directory that setup created go with their contents when the real path is strictly inside the data directory. A symlink is not followed. Otherwise that directory is kept and named. An OpenCode install outside the data directory is kept, and it is not listed as removed. The record stays only while those folders exist. A changed file, a file with no recorded hash, and every backup stay, and each one is named. A kept file whose bytes cannot be matched says its contents are not what setup alone wrote. A kept backup says it is a copy from before setup changed that file. A recorded file that is already gone is dropped from the record, whether or not a hash was stored. Uninstall does not say sha256.

Lines are removed only from a file named `builder.env` or `builder.<mode>.env`, and only while each line still matches. Engines and container images stay. While an engine is recorded, uninstall keeps `engines.lock.json`, its backup, its lock, and any other engine sidecar setup recorded, and lists them with the engines. Model weights are not removed.

Unset or empty `A770B_MODELS` names `$HOME/LLM/tested` as a model directory when that directory exists. A configured models directory is named when it exists. A model directory that is not there does not refuse or keep a path. With the data directory at `$HOME/LLM` and no `tested` directory, uninstall removes what setup recorded. An unset download directory names the first models directory when that directory exists, which is where a later fetch writes. `A770B_MODEL_STORE` is named when it is set and the directory exists.

A symlink above those write directories does not block uninstall. A symlink below them refuses the run, so a parent swapped for a symlink cannot lead a removal elsewhere. A config directory that is now a symlink is kept and named, and that does not refuse the run. Each refusal states the next step.

At the end, uninstall says what is left and why, and that statement matches the disk. With `--yes`, a path is listed under removed only when this run deleted it and it is gone afterwards. A directory that stayed is listed as kept with the true reason, or not listed. The closing sentence about the record matches whether the record file exists. The record file stays while anything setup created is kept. It is not removed while a created directory remains. The kept list is the explanation. Engines, and container images, are each one line. A data directory that holds only the manifest and the lock is not described as full. Uninstall says `nothing to do` only when that run does not change or remove the record. When the record is removed, it says nothing setup created is left, except what the lines above name.

The command refuses while a server of this seat is running, or a run holds the lock. It refuses a container only when docker answers and lists a container of this seat. When the docker program is missing, the docker command is empty, or docker cannot be reached, uninstall prints `containers could not be checked` and continues. Through `local-build.sh`, the docker command defaults to `docker` and the project name defaults to `a770-builder`. A permission error while clearing the uv cache names that error and says to fix the permissions. Setup records one path for a file, so a symlinked config directory does not make an unedited `builder.env` look edited. It refuses a path that is not absolute, or that is the home directory, `/`, or the project directory. When the data directory is inside a model directory, uninstall will not remove files there, and the listed paths stay. A recorded file that overlaps a model directory is refused when the data directory is not inside that model directory. A directory that is a model directory, lies inside one, or is an ancestor of one is not removed, and that does not refuse the run. One that is only a shared parent is left out of the list. Any other such directory is kept and named. No manifest means there is nothing setup recorded, and the command exits `0`. A manifest that cannot be read exits `2`. `Ctrl-C` exits `130` without a traceback.

## First checks

```bash
bash <skill-dir>/scripts/local-build.sh doctor
bash <skill-dir>/scripts/local-build.sh status
```

`doctor` checks every prerequisite without taking the run lock or starting a server. A host gap is a `MISSING` line and the command exits `1`, saying `host not configured`. A profile whose weights are not downloaded is an `info` line (`models not downloaded`) and does not fail the command. Besides the host tools, cache and OpenCode, it checks the envelope and its `.env`, image pinning for each image a profile of this envelope's backend would serve (it reads that profile's `RECIPE` and `VLLM_IMAGE` the way serve does, says when that image is not the one a row with no recipe would use, and does not fail for a recipe unless serve of that row would refuse), that `A770B_GPU_MATCH` matches one device in `nvtop -s`, idle VRAM with the seat's server down (in `inference` mode more than 0.5 GiB in use is `MISSING`), the registry, overrides that invert two profiles, and the required settings and seat. When no compose envelope or backend is named explicitly and `compose/a770-vulkan.env` is absent, `doctor` checks the configured sibling compose envelopes whose `.env` files exist, and it still reports `MISSING compose env` when none is configured. In `display` mode a reading of 0.1 GiB or less adds a hint that `inference` mode would serve the inference registry. A card and mode with no registry file yet shows `MISSING registry`; before its first profile that line is expected (see [profiling.html](profiling.html#submitting-a-profile-for-your-card)). It prints `A770B_MODELS` as the working model directories. When that variable is unset or empty, an `info` line says so and does not fail the command. When `A770B_MODEL_STORE` is set, it prints that path as storage directories searched after the working directories. When it is unset, an `info` line says no storage directory is configured, so weights stored elsewhere look not downloaded. When every host check passed and some profiles still have no weights here, an `info` line names that count and says to run `local-build.sh models` for the next steps. `info   models not downloaded` and `ok   doctor: all checks passed` stay.

`status` prints the skill and checkout versions, whether a server is up and its `/health` reply, the card, mode, registry, VRAM in use against the cap, configured profiles, paths, whether the card lock is held, any active run, and whether the seat is clean. When the seat is a git clone and HEAD resolves, that line also names the short HEAD and the branch, or `detached` when HEAD is not a branch. `status --repo <dir>` checks that directory is a git repository with HEAD. A matching HEAD prints `seat vs repo: matches`. A different HEAD prints `seat vs repo: STALE` and says to ask before refreshing the seat. A seat that is not a git clone prints `seat vs repo: cannot compare` and says it is not a git clone. A git clone that has no commit yet says that the seat has no HEAD. `status --json` prints one JSON object with `card`, `card_mode`, `project`, `data`, `registry`, `server`, `vram`, `locks`, `active_run`, and `seat`, and combines with `--repo <dir>` in either order. A missing directory or an unknown argument exits `2`. When a seat lock or `A770B_SWITCH` is set, those two lines are printed with the lock's source.

## Commands

Invoke commands as `bash <skill-dir>/scripts/local-build.sh <command>`. There is no default profile: `serve` and `bench` take `<profile>`, while `run` needs `--profile <profile>` (or `"profile"` in `--spec`).

| Command | What it does |
|---|---|
| `doctor` | Checks every host, envelope, card, registry and seat prerequisite (see [First checks](#first-checks)). When no compose envelope or backend is named explicitly and `compose/a770-vulkan.env` is absent, it checks the configured sibling envelopes whose `.env` files exist, and it still reports `MISSING compose env` when none is configured. A host gap exits `1`. Weights that are not downloaded are information and exit `0`. `fetch` is the next command only when that profile's artifact is complete enough for `fetch` to plan a download. It prints `A770B_MODELS`. When that variable is unset or empty, an `info` line says so and does not fail the command. It prints `A770B_MODEL_STORE` when that variable is set, and an `info` line when it is unset. When the host checks pass and weights are still absent, it says to run `local-build.sh models`. |
| `status [--repo <dir>] [--json]` | Prints versions, server `/health`, card, VRAM, profiles, locks, active run and seat state, including the seat HEAD and branch when the seat is a git clone. `--repo` compares that HEAD with the named repository and prints `matches` or `STALE`. `--json` emits one structured JSON object with `server`, `vram`, `locks`, `active_run`, and `seat` (combinable with `--repo` in either order). A seat that is not a git clone, and a clone that has no HEAD yet, each print `cannot compare` and say which. When a seat lock or `A770B_SWITCH` is set, prints each with the lock's source. |
| `report [--json]` | Prints the target card and card mode, which serving engines are usable on this host and why not, and the profiles grouped as runnable now, weights present but engine not usable, and weights not present (with the path expected), plus weights under `A770B_MODELS` or `A770B_MODEL_STORE` that no profile names. The models line always includes `store:`, or `store: (not set)` when `A770B_MODEL_STORE` is empty. A runnable weight that is only in storage is marked `(in storage — run swap in for local copy)`. A profile whose engine recipe belongs to another backend says that recipe was ignored and names both backends. A private registry is named by its file name. It reads local files and runs `docker image inspect` only: it starts, writes and downloads nothing and takes no lock, so what only a start can show is left to `doctor` and `serve`. `models` and `menu` use that same per-row check. Each reason is one line. Unset variables of one env file share that line. The env file is the `.env` beside that backend's compose file, the same path `select_serve_envelope` assigns. An `A770B_COMPOSE_ENV_FILE` already set does not replace the other backends. |
| `menu` | Prints JSON for picking a profile. Eligible rows are listed: `ready` (on the live backend) and `also` (needs a backend reload, with its cost) when a server is up, or the cold `slice` when none is. A profile that is loaded but does not clear the task bar stays in that live list and is labelled `loaded, not eligible`. The cold slice stays eligible only. Each row adds `needs` and `state`. Reading and drafting fitness stay `not measured`. A private registry is named by its file name. The live image is read with `docker ps` and, when a container is already up, `docker inspect`. Readiness is the same per-row check as `report`, including a local `docker image inspect`. Nothing is created and no container is started. |
| `models [--json]` | Lists each profile of the active card and mode with a state and `reasons`. The header names the working directories and `store:` (`store: (not set)` when `A770B_MODEL_STORE` is empty). A profiled row adds its recorded window, useful window, 8k decode and prefill, and suite pass count when those figures exist. An unmeasured 8k speed says `8k speed not measured`. A missing decode rate says `8k decode — / prefill` and keeps the prefill rate in tok/s. The suite pass count is printed as `suite` followed by the passes and runs. A useful window under 1,000 tokens is that count, and a longer one stays `useful ~Nk`. The order is `not eligible`, then `does not fit`, then `needs engine`, then `ready`, `needs check`, `in storage`, `downloadable` or `not downloadable`. A row is `ready` only when `report` would call it runnable. The image is still chosen as `env`, then the lock, then the row, then the legacy pin, and a local `docker image inspect` must find it. A Strata config must be one serve accepts, and the device variables serve needs must be set. When docker cannot be asked, the row is not ready. The env file is the `.env` beside that backend's compose file, the same path `select_serve_envelope` assigns. An `A770B_COMPOSE_ENV_FILE` already set does not replace the other backends. Each reason is one line. Unset variables of one env file share that line. A row with no usable engine is `needs engine` even when its weights are absent, and every reason stays. The next command follows the cause: `engine build` only when no image and no build exist; a missing setting names the variable and the file; docker not answering says to start docker; an image that is not local, or one serve refuses, follows that image's source: `env` says to pull it or unset the variable, and a pull is the user's decision; `lock` says `local-build.sh engine build <recipe> --build <active>`; `row` or `legacy` says `engine build <recipe>` or to correct the pin, and names where the pin is. When a setting and the image are both missing, that line names both. A missing device setting stays `needs engine`. A refused Strata config says none applies. A `does not fit` row says none applies and does not suggest `serve`. A check that failed names `engine build <recipe> --build <tested>` or `serve <profile> --override-check`, not `check`. A file outside every configured directory is not called a working directory. Each state's `reasons` name the next command. `A770B_<PROFILE>_MODEL`, when it differs from the row, is labelled and that file is not listed again as `qualify only`. The fit figures are the ones [serve](#required-host-settings) enforces: llama.cpp and Strata use `A770B_VRAM_CAP_GIB` from `harness/serve_compose.sh` (Strata has no image and uses that cap), vLLM uses `0.9 * A770B_CARD_VRAM_TOTAL`, and SGLang uses `A770B_CARD_VRAM_TOTAL`. `ram_gb_extra` is compared with `MemTotal` from `host_memory.read_meminfo`. An estimate only reports and does not refuse the listing. A weight no profile names is `qualify only`, with its path and `qualify start`. A card defined only in `cards.local.json`, with no shipped registry file, lists compatible shipped profiles of the same mode as `qualify only`, including two shipped rows that share a name. The check state is the decision `serve` makes. A cached weight hash is read and a missing one is not computed. `--json` prints the same document. The command creates no directory and starts no container. When a seat lock or `A770B_SWITCH` is set, the listing includes them. |
| `profiles [--name <profile>]` | Prints the active registry, with effective `served_*` overrides, the computed `builder_class` and `comparable_with`, and warnings. |
| `serve <profile> [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` | Takes the card lock, selects the envelope or managed Strata, runs the trust and budget gates, starts or switches the server, enforces the post-load VRAM limit, and writes the serve evidence. A seat lock on another profile is refused before the card lock, and the message names the lock, its source and `--override-lock`. `A770B_SWITCH=ask` needs `--replace` before a different loaded model is stopped. `never` refuses that even with `--replace`. The same profile may restart when the loaded file is the one being started. A build that differs from the row is refused until `--accept-build`, a passing `check`, or `--override-check`. `--override-check` also starts a differing build that was never checked, and says so. `--measure` is the explicit measurement serve used by `qualify` and the kit's reviewer. It is not refused for a differing build. When that skips a refusal, the label says the gate was skipped, and says a failed check was passed over when there is one. |
| `stop` | Takes the card lock, saves the container log to `$A770B_DATA/logs/llamacpp-a770.log`, and stops the managed container or Strata server. While a start is still waiting for its model, it asks that start to end instead (see [Ending a hung load or reply](#ending-a-hung-load-or-reply)). |
| `bench <profile> [--pp <sizes...>] [--override-lock] [--replace] [--dry-run]` | Serves the profile and runs `harness/bench_http.sh` (llama-benchy over HTTP; default prompt sizes 8192, 32768, 65536 and 100000, 128 generated tokens, three runs). The seat lock and `A770B_SWITCH` are the same as `serve`. Needs `tokenizer.json` or `tokenizer_config.json` in `A770B_TOKENIZER_DIR` or the model directory. |
| `use <profile>` or `use --clear` | Locks later `run`, `serve` and `bench` to one profile of the active registry, or clears that lock. `use` alone prints the lock and its source. `use <profile>` and `use --clear` say when `A770B_SEAT_PROFILE` still overrides the file. The file is `${XDG_CONFIG_HOME:-~/.config}/a770-builder/seat-profile`. |
| `run [<seat>] <brief.md> --profile <profile> [--spec <spec.json>] [--timeout <s>] [--base-url <url> --served-model-name <id> [--engine strata]] [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` | Checks the seat and spec, takes the locks, starts, switches or attaches to the server, runs OpenCode in the sandbox, writes the capture and patch, and resets the seat. A seat lock is refused before OpenCode and the worktree once the profile is known. Attaching does not replace a loaded model. The switch policy is the same as `serve`. The build gate is the same as `serve`. OpenCode is selected before the seat is touched, and it is not downloaded. A missing 1.19.6 binary fails first and names `local-build.sh setup-opencode --yes`. `--base-url` attaches and does not apply that gate. `--measure` is the same measurement intent as `serve --measure`. The kit's builder stage passes it. When that skips a refusal, the label says the gate was skipped, and says a failed check was passed over when there is one. |
| `verify <label\|patch> [<seat>] [--test "<cmd>"] [--timeout <s>]` | Applies `<label>.patch` to a clean seat, runs the public and hidden test phases in a fresh sandbox with no model server, bridge or key, writes the verdict, and resets the seat. |
| `stop-run` | Signals the active run, or ends a waiting start. See [Stopping a run](#stopping-a-run). |
| `qualify start\|status\|wait\|result\|export\|stop\|list` | Profiles a model in a detached job ([profiling.html](profiling.html#profiling-with-qualify)). |
| `strata-prep --raw-dir <dir> [--out-dir <dir>] [--config-out <path.strata.json>] [--candidate-out <path.json>] [--ctx <int>] [--kv <type>] [--vram-reserve-mib <int>] [--plan \| --yes]` | Stages tokenizer files, runs the four Strata pack-prep tools, and writes the prepared config and optional candidate manifest. `--plan` prints the plan and exits `0`; omitting `--yes` without `--plan` prints the plan and exits `2`. |
| `engine list [--json]` · `engine build <recipe> [--build tested\|latest\|<id>] [--yes] [--plan] [--sycl-target <t>]` · `engine update <recipe> [--yes] [--plan] [--sycl-target <t>]` | Lists the catalog and the lock, or pulls or builds one recipe ([Engine recipes](#engine-recipes)). |
| `check <profile> [--accept-build]` | On loopback, takes the card lock, then starts the installed build only when this command is the one that starts it, and records pass or fail in `engines.lock.json`. The steps are load, a streamed tool call the model chooses, one sandboxed file, and a content-only depth probe, using the row's sampling and reply budget. When every probe passed and only the lock write failed, that step is `record`. 8k speed is printed and does not fail the check. A failed step is named. `--override-check` is refused here. |
| `fetch <profile> [--yes]` | Prints the size, licence, destination and free space. Without `--yes` that plan is all it does, and it exits `2`. It downloads only with `--yes`. |
| `swap in <profile\|name>` · `swap out <name> --yes` | Copies storage into the working directory when there is room. Removes the working copy only with `--yes`, and only when a different storage copy matches. |
| `reset [<seat>]` | Removes tracked, untracked and ignored changes in the seat (default `A770B_SEAT`), keeping the brief copy; the exception is on [security.html](security.html#after-the-model-has-finished). |
| `setup [--plan \| --apply --yes] [--engines a,b] [--models DIR[:DIR...]] [--store DIR[:DIR...]] [--download-dir DIR] [--refuse PATH[:PATH...]] [--seat-repo DIR] [--json]` | Prints the read-only plan in [Setup plan](#setup-plan), or applies it with `--apply --yes` (never runs `sudo`, never invents `A770B_VRAM_CAP_GIB`, and writes `$A770B_DATA/setup-manifest.json`). `--apply` without `--yes` prints the plan and exits `2`. |
| `uninstall [--yes]` | Prints what setup recorded. Without `--yes` it changes nothing and exits `2`. With `--yes` it removes only recorded items that still match. See [Uninstall](#uninstall). |
| `version` | Prints the skill's and checkout's versions; warns when they differ. |
| `check-update` | Asks `A770B_UPDATE_URL` once. Exit `0` is current, `1` is newer, and `2` is offline. A detached checkout names `git fetch --tags` and `git checkout v<latest>`. A branch names `git pull`. No project checkout does not name git. A checkout names the skill source folder. Without a checkout, that folder is named only when it exists. `npx` follows. |

### Check an installed build

`check <profile>` talks to loopback only. It takes the card lock before it looks for a server, refuses when a server is already up, and names `stop`. It stops the server it started, including when a step fails or the command is signalled. The record in `engines.lock.json` holds pass or fail, the failing step, the VRAM change and the 8k speeds when those timings were present. Speed never fails the check. An unavailable VRAM reading is reported as not measured when `A770B_ALLOW_NO_NVTOP=1`. `serve` and `run` print the same build sentence. It is computed from the lock when the command runs, so a restart does not drop it. `status`, `menu` and `models` use a hash only when one is already cached. The task capture has the same sentence under `## engine`.

What `serve` and `run` do:

| State | What serve and run do | Brief |
|---|---|---|
| Build matches the row | Proceed. A failed check of that same build is labelled and does not refuse. | The build the row was measured on is information and a fallback, never a requirement (R2). |
| Differs, never checked | Refuse. The message names `check`, `qualify start` with this profile's name, `engine build`, `--accept-build`, and `--override-check`. | When the built engine is newer than the profile's, say so, and offer qualify or accept (R7, §4.4). |
| Accepted before a check | Proceed, labelled accepted, not checked. A later failed check still blocks unless `--override-check` is passed. | Acceptance of an engine is separate from the check of one profile (R7, §4.4). |
| Check passed on this build | Proceed, labelled checked on this build, kit not rerun. | A newer build that passes the check counts as profiled, labelled checked, kit not rerun (R4). |
| Check failed on a differing build | Refuse unless `--override-check`. That flag proceeds and says override. `--accept-build` does not clear the failure. | A failed check with an explicit override is the operator's choice: label it, do not block it (R8, I8). |
| Legacy pin | Proceed. Label a pin that does not match the row. | A legacy pin keeps working and is not gated behind check (I1, §4.4). |
| No engine state | Proceed, with no build label. | A row without engine state serves as before (I10). |
| Explicit image override | Proceed, labelled as bypassed. `check` refuses it, because a check records the lock build. | A manual override of the image is labelled and not blocked (R8). |

`qualify` and the profiling kit are not in that table. Measuring a differing build is one of the three offers, so `qualify` passes `serve --measure` and the kit's builder stage passes `run --measure`. Those calls are not refused. When measurement skips a refusal, `serve` and `run` say the gate was skipped, and say a failed check was passed over when there is one. `bench` and the ladder do not go through this command. `status`, `menu` and `models` read the label and do not hash a weight file.

### Choosing a profile

Check `status` or `menu` before `run` or `serve`. Run `models` before `profiles`. `profiles` with no `--name` prints the whole registry. Compare the brief's edit scope and the token size of the files it names against each profile's `use_for`, `useful_ctx` and `speed`, and pick the least costly profile that covers the work. Take a row whose `state` is `ready`. What `ready` requires is the `models` row in [Commands](#commands). The top-level `ready` on `menu` means a server is loaded now. `profiles` adds `builder_class`, `fit`, `sampling` and `comparable_with`; what makes a row builder-class is on [catalogue.html](catalogue.html#the-bar-a-profile-must-clear), and how the useful window is set is on [profiling.html](profiling.html#the-usable-window). A card with no registry file reports `no measured models for card <card> in <mode> mode — climb one with ladder.sh <gguf> --ctx N`.

### How `run` and `serve` manage the server and the seat

- **Locks and a clean seat.** `run` checks the seat and the spec before taking any lock, takes the card lock before the seat's own lock, and refuses a seat with any uncommitted or ignored file (`local-build.sh reset [<seat>]` clears it). It also refuses a seat that holds [OpenCode project configuration](security.html#project-configuration-in-the-seat).
- **Timeouts.** A run has no clock unless `--timeout <seconds>` or a spec `"timeout"` sets one (`--timeout 0` also means none). A profile's `timeout_s` is recorded headroom for callers to compare, never a clock the harness applies. The other waits are covered under [Time limits](#time-limits).
- **Reuse, switching and rollback.** A running server is reused only when it matches the requested profile, model, backend, context, launch arguments, key and pinned image; an SGLang server must also pass the [key check](security.html#the-key-on-sglang). A container started for another profile is restarted, not reused under the old name. Switching is refused while a run is active, or when a non-loopback `A770B_HOST` would change backend. If a reload fails, `serve` tries to restore the previous profile; when that happens during `run`, `run` refuses to dispatch (exit `3`).
- **`AGENTS.md` set aside.** For the run, `run` moves the seat's `AGENTS.md` aside and restores it when OpenCode exits. Left in place, it inflates OpenCode's opening request by tens of thousands of tokens.
- **Reset after the run.** After the capture is written, the seat is reset: every tracked edit, untracked file and ignored file is removed, except the brief copy under `Local_Documentation/briefs/` (and a nested Git repository, see [security.html](security.html#after-the-model-has-finished)). **Never** keep state of your own (such as a hand-made `.env` or `.venv`) in the seat; it does not survive a reset. If the capture fails, the seat is left as it is for inspection.

### Attaching to an existing server

To use a server you manage yourself, pass `--base-url` and `--served-model-name` together:

```bash
bash <skill-dir>/scripts/local-build.sh run [<seat>] <brief.md> --profile <profile> \
  --base-url http://127.0.0.1:<port>/v1 --served-model-name <model-id> [--engine strata]
```

- `--base-url` must be plain `http://<host>:<port>` or `http://<host>:<port>/v1` (no `https`, credentials, extra path, query or fragment).
- **llama.cpp, vLLM or SGLang:** omit `--engine`. The harness checks `GET /health` and reads `GET /v1/models` (with the key when present) for the engine named in `owned_by`.
- **Externally managed Strata (v0.2.16 contract):** pass `--engine strata`; the harness never infers Strata. The URL must use numeric loopback `127.0.0.1`. `harness/strata_attach.py attach` checks with GET requests only that `/health` reports the loaded model and its context, and that `/v1/models` lists it as a text model whose context holds the requested one. It tries anonymous access first and sends the key only on `401` or `403`; in unkeyed mode no key file is created.
  - The requested id must be one loaded row, itself or through `alias_of`, whose `architecture.output_modalities` names `text`, whose `meta.n_ctx` is positive, and which is the model `/health` has loaded. Both answers need a successful HTTP status.
  - A caller window above the usable one, the smaller of `max_context` and `meta.n_ctx`, is refused.
  - `localhost`, `[::1]` and every other host are refused before any request, and the checks read no proxy setting or `curl` configuration.
  - A capture labels the run `engine: strata (attached)`. A stream that reports no usage is recorded as unmeasured, never as zero.

## Writing a brief and run specification

### Brief rules

A brief ([briefs/TEMPLATE.md](https://github.com/KanenasInGreece/a770-builder/blob/main/briefs/TEMPLATE.md)) names the exact files to edit, quotes verbatim text in fenced blocks, and gives an observable stop condition.

- **Point at specific files, never directories.** Every file the model reads lands in the context window and costs prefill time. Ask for line ranges of large files rather than whole files.
- **Name one shell command per line**, and in the test command name only the test files the change touches, never the whole repository suite. The model's shell tool stops commands at 120 seconds by default, and the sandbox has no host services or environment. The full suite is the merger's run on the host after reviewing the patch.

### Run specification (`--spec <spec.json>`)

```json
{
  "profile": "<profile-name>",
  "timeout": 900,
  "card": "Local_Documentation/BUILDER_CARD.md",
  "scope": { "edit": ["<path>", "<path>"] },
  "bash_allow": ["make check"],
  "context": { "definitions_of": ["<path>"] },
  "verify": {
    "test": "<test runner command alone>",
    "hidden": ["<basename under A770B_HIDDEN_ROOT>"]
  },
  "fit": { "task": "code-edit", "estimate_s": 300, "context_tokens": 16000, "thinking": "off" }
}
```

The spec must be a regular UTF-8 JSON file (not a symlink) of at most 65,536 bytes. It is checked against the seat before any lock or server start, then snapshotted, so the caller's file is never re-read. Every key is optional, and an unknown key is refused.

- `profile`: a profile name. `--profile` overrides it.
- `timeout`: integer seconds, 1 to 86400. `--timeout` overrides it.
- `card`: standing instructions replacing the default agent prompt, either a relative path to a regular UTF-8 file inside the seat (not a symlink, not under `.git`) or `{"text": "..."}`, at most 8,000 characters.
- `scope`: `{"edit": [...]}` with 1 to 50 path globs matching `^[A-Za-z0-9._/*-]+$`, with no `..`. `scope.edit` sets which paths the agent's edit tool may change.
- `bash_allow`: up to 20 command patterns of 1 to 80 characters matching `^[A-Za-z0-9 ._/*:-]+$`, not `"*"`, with no leading, trailing or doubled spaces. The first word must be a bare command name that is not on the refused list (shells, interpreters, wrappers, `git`, `rm`, package, network, container and privilege tools), which is in [harness/render_profile.py](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/render_profile.py).
- `context`: `{"definitions_of": [...]}` naming 1 to 8 regular files inside the seat; an index of their definition lines is appended to the brief copy (up to 400 lines per file, 1,200 in all).
- `verify`: an optional `"test"` command used when `--test` is not given, and `"hidden"`, up to 10 plain file names (`^[A-Za-z0-9][A-Za-z0-9._-]*$`) of regular files of at most 64 KiB under `A770B_HIDDEN_ROOT`.
- `fit`: `task`, `estimate_s`, `context_tokens` and `thinking` (`"on"` or `"off"`), checked against the profile's `measured_tasks[task]` before any lock: refused unless that entry passed, the estimate is under its wall time, the context is under `useful_ctx`, and `thinking` matches.

**A specification cannot lower the harness floor.** The sandbox, the unshared network, read-only `.git`, the denial of secret files, and the trailing deny block for Git state commands, container and service tools, privilege tools, package installers and network tools are always rendered after `bash_allow`. The security boundary is the sandbox; see [security.html](security.html).

The capture keeps the snapshot as `$A770B_DATA/results/<label>.spec.json` and what was rendered as `<label>.echo.json`, with the key redacted.

## Capture and verification

### What the capture records

After OpenCode exits, `harness/capture_task.sh` inspects the seat without executing anything the model wrote, and writes to `$A770B_DATA/results/`:

- `<label>.patch`: the full tracked diff, including binary changes, plus every new regular file except the brief copy. A symlink the model made, new or put where a tracked file, directory or link was, is named in the report, not read through, and left out of the patch. A tracked path turned into a link, and every tracked path below a directory turned into one, is therefore absent from the patch, not deleted by it. A repository's own unchanged symlinks are not affected.
- `<label>.task.md`: `git status`, the start of the diff and of each new file, ignored files left behind, the model's own (unverified) test summary, the specification echo, the end of the build log, server-side timings and token counts, and whether the sandbox ran out of memory.
- For managed llama.cpp and vLLM runs, `<label>.counters.json`, the `/metrics` difference across the run.

**Always** judge a delegated run by reading `<label>.task.md` and `<label>.patch` and running `local-build.sh verify <label>` (for kit stages, see [profiling.html](profiling.html#submitting-a-profile-for-your-card)), **never** by OpenCode's exit code or the model's own test summary. **Never** execute a builder's test on the host to establish a pass. Run `verify`, then read the patch and the tests it ran.

### How `verify` runs

```bash
bash <skill-dir>/scripts/local-build.sh verify <label_or_patch> [<seat>] [--test "<cmd>"] [--timeout <seconds>]
```

1. **Preflight.** `verify` removes the previous `<label>.verify.md` and `<label>.verify.json`, then refuses when the patch is missing or empty, the seat is not clean, a hidden test is missing, a symlink or over 64 KiB, the patch does not apply, or it would create or retarget a symlink (judged by applying it to a throwaway copy of the index).
2. **The public phase.** `--test "<cmd>"` wins over the spec's `verify.test`; either runs through `bash -c`. **Never** follow the test runner with `echo` or any command that exits `0` after a failure. With neither, `verify` runs pytest on the `test/*.py` and `tests/*.py` files the patch adds or changes; with none of those and no hidden tests, it refuses.
3. **The hidden phase.** Hidden tests are copied into `tests/_hidden_<name>` after the patch applies (a patched seat that already has that path is refused) and run only if the public phase passed or there was none. They guard against a model that writes tests to its own reading of the brief; a person still reads the patch.
4. **The sandbox.** Each phase runs in a fresh sandbox with no model server, bridge or key. With `--timeout`, both phases share one deadline. Where a transient user scope can be created, each phase runs in one so an out-of-memory kill is recorded; otherwise the result records `oom` as `unknown`.

### Verdict rules

`verify` writes `<label>.verify.md` and `<label>.verify.json` (and a copy of the JSON at `A770B_VERIFY_OUT` when that is set) and resets the seat. The verdict never comes from text the tests printed.

- **`TIMEOUT`** (exit `124`): the `--timeout` deadline expired before or during a phase. A test command that exits `124` on its own is `FAIL`, not `TIMEOUT`.
- **`INFRA_ERROR`**: preflight, setup or report writing failed; the sandbox process was killed by a signal without a timeout; the sandbox exited before the phase started; or the out-of-memory record could not be written. Nothing was graded; fix the cause and run `verify` again.
- **`FAIL`** with reason `oom`: the phase ran out of memory. An exit code of `0` is reported as `137`.
- **`PASS`** (exit `0`) or **`FAIL`** (the command's exit code): the phase ran to completion.
- With both phases configured, `PASS` needs both. If the public phase does not pass, the hidden phase is `not_run` and the verdict is the public phase's.

After `FAIL` or `TIMEOUT`, read the patch and the tests before deciding whether to rerun the brief, give it a different profile, or do the work another way.

## Stopping a run

```bash
bash <skill-dir>/scripts/local-build.sh stop-run
```

`stop-run` signals only a run leader this harness started and verified, and refuses to signal anything it cannot verify. A stopped run is reported as interrupted and is never graded. Wait for the owning `run` to finish, then check its capture and seat status. If the capture failed, keep the seat for inspection before resetting it.

The model's process runs in a process group of its own, under a leader that the harness records. When that leader is killed outright (`SIGKILL`, the out-of-memory killer or a crash), the harness signals the recorded group instead. A few narrow windows stay open, in which no record can end the orphaned process: a kill between starting it and recording it, a record that could not be written, and a reuse of the dead leader's process id while the process still runs. After such a kill, check `status` and the process list before the next run.

**Never** end a run by process name (such as `pkill bwrap` or `killall bwrap`): `bwrap` is also every Flatpak application on the desktop.

## Time limits

A local run fails on the work done, not on elapsed time. Time limits are opt-in: replies, long prompts, model loads, tokenizer counts and `qualify wait` have none unless the caller sets one.

- The environment variables, one per kind of wait, are listed under "Time limits" in [config/builder.env.example](https://github.com/KanenasInGreece/a770-builder/blob/main/config/builder.env.example). A value that is not a number is refused, so a typing error never means "no limit".
- Some limits are flags: `--timeout` on `run`, `verify` and `qualify wait`, and `--post-timeout` and `--abort-timeout` on `strata_attach.py probe`.
- What still ends work without a limit: a server or container that exits, a GPU reset or driver error, the qualification watchdog's rules and the other cases named with them on [profiling.html](profiling.html#before-and-during-the-run), and the short bounds on health, model-list and tool calls. The agent's shell tool inside the sandbox also keeps its own default command limit (see [Brief rules](#brief-rules)).

### Ending a hung load or reply

A hang does not end by itself.

- **A load that never turns ready** while its container or Strata process lives: run `local-build.sh stop` (or `stop-run`). The waiting start holds the card lock; it reads the request, removes what it started and fails. A reload then rolls back to the previous profile, so run `stop` again to take that server down. `stop` exits `3` when the card cannot be called free, for example when the waiting start could not remove what it started. A qualification whose load is ended this way is recorded as stopped.
- **A hung reply:** use `stop-run` for a build, `qualify stop <job>` for a qualification, or interrupt the script that is waiting.

## Configuration

### Load order

All paths and settings are defined in `harness/env.sh` and layered, later winning:

1. defaults in `harness/env.sh`
2. `<project>/config/builder.env`
3. `${XDG_CONFIG_HOME:-~/.config}/a770-builder/builder.env`
4. `<project>/config/builder.<mode>.env`
5. `${XDG_CONFIG_HOME:-~/.config}/a770-builder/builder.<mode>.env`
6. the calling environment

A relative `XDG_CONFIG_HOME` is treated as unset, the same rule as the card loader. `<mode>` is `A770B_CARD_MODE` after the two plain files and the environment are read. **Never** set a different `A770B_CARD_MODE` inside `builder.<mode>.env`; `env.sh` refuses it. Quote values with spaces, and single-quote values containing `!` (for example `A770B_VK_DEVICE_SELECT='8086:e223!'`).

### Required host settings

These have **no default**; `doctor`, `serve` and `run` refuse while one is unset.

- `A770B_CARD`: the one builder card on this host (`a770` or `b70` in [config/cards.json](https://github.com/KanenasInGreece/a770-builder/blob/main/config/cards.json), or `b580` with `A770B_CARD_ROLE=builder`). A card that is not shipped can be added in `${XDG_CONFIG_HOME:-~/.config}/a770-builder/cards.local.json`; a shipped id keeps the shipped record. A relative `XDG_CONFIG_HOME` is ignored. The local card's `vk_device_select` is its own `<pci>!`, and its `oneapi_selector` must not name a shipped PCI id. It supplies the defaults for the device selectors, `A770B_GPU_MATCH` and `A770B_CARD_VRAM_TOTAL`. `python3 harness/cards.py detect` reads a discrete Arc device from sysfs and writes nothing. The size comes from `mem_info_vram_total` or from `nvtop`'s byte total. The PCI BAR is not read and is not a size. A lone `nvtop` row with no bus id is used only when it is the only Intel-named row and no Intel display device sits at `0000:00:02.0`. A device with neither size is unverified. The refusal names the missing `mem_info_vram_total`, a missing `nvtop` bus id or `mem_total`, and that integrated address when it is present. Each unverified shipped card names `set A770B_CARD=<id> for <bdf>`, and adds `A770B_CARD_ROLE=builder` when that card's role is not builder. An unknown PCI id still names `python3 harness/cards.py propose --card <id> --mode inference --total-gib <GiB> --idle-gib <GiB>`. Sysfs shows the vendor, the class and the address without raised privileges. It does not show a dedicated size once `mem_info_vram_total` is absent, and a row with no bus id cannot be tied to one device while that display device is present. More than one sized device needs `--card-bdf`. `python3 harness/cards.py propose` prints a cap for a card that is not shipped and writes nothing. `--mode inference` accepts a display reserve of zero and refuses any other reserve.
- `A770B_VRAM_CAP_GIB`: the measured VRAM cap for the card in the active mode. Measure it before setting it: run `nvtop -s` (on a display card, while something such as a video is drawing it), add up every process on the card that is not the server, and subtract that share, an allowance for growth during prefill, and a reserve from the total. **Never** raise it without a fresh measurement.
  - Enforcement after load: llama.cpp (Vulkan and SYCL) and managed Strata stop the server above the cap (Strata also needs the cap no larger than the card's total); vLLM runs at `--gpu-memory-utilization 0.9` and stops above 0.9 of the card's total; SGLang stops above the card's total.
- `A770B_REFUSE`: colon-separated paths of every live checkout on the machine that the seat must never touch.

### VRAM readings

The start gate, the cap, the free-memory floor and the idle check all take the card's memory from one reader, [harness/vram.py](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/vram.py). `nvtop` must be installed and list exactly one card matching `A770B_GPU_MATCH`.

- When `nvtop -s` gives byte figures for the card, they are used.
- Some cards and drivers (an Arc A770 under `xe`) give only a percentage. Used memory is then the larger of two figures: the resident VRAM that `/proc/<pid>/fdinfo` shows for the processes your user can read (each DRM client once), and `nvtop`'s percentage of the card's total, which also covers the processes you cannot read. `nvtop` truncates that percentage, so one point is added (at most 100): the figure may read up to one point of the card high.
- This fallback needs `A770B_CARD`. The card's PCI id in [config/cards.json](https://github.com/KanenasInGreece/a770-builder/blob/main/config/cards.json) finds the device for the `fdinfo` figure, and its `vram_gib` there is the total. A local card uses the same fields from `cards.local.json`, and its `vram_gib` is that total only when exactly one PCI device carries the id. When `mem_info_vram_total` is present, that value must not be above the file and must not be more than 0.1 GiB below it. When a shipped card's PCI device is present and that card's `gpu_match` is in the `nvtop` name, there is no reading; that case needs `nvtop` byte figures. A shared family name such as `DG2` does not by itself refuse the local card. When no device or more than one carries the id, a shipped card still uses the percentage alone and leaves out `fdinfo`; a local card has no reading. The reader uses the project's own `config/cards.json` plus that local file, and ignores `A770B_CARDS_FILE`. A shipped id is never taken from the local file. `nvtop`'s byte figures stay the device's own totals.
- The reading is unknown when there is no usable percentage, when the `fdinfo` sum exceeds the percentage by more than two points of the card, when `A770B_CARD_VRAM_TOTAL` differs from the card's total, when `nvtop -s` exits non-zero, or when `fdinfo` states the card's memory in a form the reader does not know.
- A figure from the fallback is marked `VRAM source: fdinfo` or `VRAM source: mem_util` in the serve output, `status` and the qualification evidence. An unmarked figure is `nvtop`'s bytes.

With no reading, a server start is refused. `A770B_ALLOW_NO_NVTOP=1` is only for a host that has none, and it leaves the cap unenforced.

### Card, device and safety settings

- `A770B_CARD_MODE`: `display` (default; a card that also drives a display) or `inference` (a card that draws nothing else). It selects `config/registry/<card>.<mode>.json`.
- `A770B_CARD_ROLE`: set `builder` to use a card filed under another role, such as `b580`.
- `A770B_VK_DEVICE_SELECT`: Mesa's Vulkan device selector, `<vendor>:<device>!` from `lspci -nn`. It pins the server by PCI id so a change of boot display cannot move it; the trailing `!` hides other cards.
- `A770B_GPU_MATCH`: a string matching only the builder card in `nvtop -s`.
- `A770B_ONEAPI_DEVICE_SELECTOR`: the Level Zero selector (`level_zero:gpu` by default for containerized SYCL). Do **not** set it to an index globally if you also run containerized SYCL. Managed Strata resolves its selector in order: (1) `A770B_STRATA_ONEAPI_DEVICE_SELECTOR`, (2) an indexed `A770B_ONEAPI_DEVICE_SELECTOR`, (3) `env.ONEAPI_DEVICE_SELECTOR` in the prepared `.strata.json` config.
- `A770B_STRATA_ONEAPI_DEVICE_SELECTOR`: optional single indexed Level Zero selector (e.g. `level_zero:1`) for managed Strata, keeping `A770B_ONEAPI_DEVICE_SELECTOR` at `level_zero:gpu` for containerized SYCL. Falls back to `env.ONEAPI_DEVICE_SELECTOR` in the prepared config when unset.
- `A770B_UBATCH` (default 512) and `A770B_BATCH` (default 2048). Keep `A770B_UBATCH=512` in both modes to stay under the Intel GPU job watchdog; **never** raise it by hand.
- `GGML_VK_DISABLE_COOPMAT` (default `1`): disables Vulkan cooperative-matrix shaders, which freeze the A770. A row's `image_options` can unset it. A value you set yourself still wins.
- `A770B_ALLOW_NO_NVTOP` (default `0`): set `1` only on a card that draws no desktop when `nvtop` is unavailable; it disables VRAM cap enforcement. **Never** set it on a display card.
- `A770B_RESET_PATTERN` (default `'engine reset|timedout'`): the pattern matched in `journalctl -k` for GPU resets.

### Paths, server, key and gates

- `A770B_PROJECT`, `A770B_DATA` (`$HOME/local-ai`), `A770B_SEAT`, `A770B_MODELS` (`$HOME/LLM/tested`, one directory or a colon-separated list), `A770B_MODEL_STORE` (optional storage directories, searched after the working directories), `A770B_HIDDEN_ROOT`, `A770B_UV_CACHE`.
- `A770B_PROFILES_FILE`: the one effective registry. `menu`, `models`, `report`, `profiles` and `python3 harness/profiles.py render --installed --file <path>` read that file. When it is unset, those commands use `config/registry/<card>.<mode>.json`. A file that is not that shipped path is announced by its base name. `render --installed` without `--file` uses the same variable, except `render --installed --root <tree>` which reads that tree's shipped registry and ignores `A770B_PROFILES_FILE`. A file whose card or mode disagrees with `--card` and `--mode` exits `2`.
- `A770B_HOST` (`127.0.0.1`), `A770B_PORT` (`7890`), `A770B_ALIAS` (`local-builder`).
- `A770B_SWITCH`: `ask`, `never` or `allow`. Unset means `allow`, so an upgraded host still replaces a loaded model. `ask` needs `--replace` before a different loaded profile is stopped. `never` refuses that replacement even with `--replace`. The same profile may restart, including when its image or arguments changed, when the file on the card is the file being started. That file is the container bind under `/models` when one mounted file can be identified, otherwise the first line of the serve mark when that path exists. The live sidecar records only the base name, so a matching base name is not that proof. When neither the mount nor the mark resolves, the refusal says the requested file was not compared. A different weights file under that same profile name is a replacement. A failed reload stops the new server before it starts the previous one; the card is then idle, so that start is not a replacement. There is no bypass. A running container whose profile cannot be read counts as a different model. Under `never`, `qualify` and the kit always refuse, including a dry-run, whether or not a model is loaded. The ladder refuses at the start for the same reason. `fetch`, `swap` and a delete still need `--yes`. `allow` and an unset policy do not ask the server what is loaded. A direct `bash harness/serve_compose.sh start` honours an exported `A770B_REPLACE` as the replace flag of that start. `builder.env` cannot set it. `harness/ladder.sh`, `harness/bench_model.sh` and `harness/run_one.sh` drop an inherited `A770B_REPLACE` when they start. The ladder has no `--replace` flag; its task rung passes `--replace` on `local-build.sh` itself. qualify's llama.cpp phase sets `A770B_REPLACE=1` on the one `serve_compose.sh` command. A calling agent must not set or override `A770B_SWITCH` or `A770B_SEAT_PROFILE` in the environment. The environment outranks `builder.env`.
- Seat lock: `local-build.sh use <profile>` writes one active-registry name to `${XDG_CONFIG_HOME:-~/.config}/a770-builder/seat-profile`. `use` prints the lock and its source. `use --clear` removes the file. A relative `XDG_CONFIG_HOME` is ignored. `A770B_SEAT_PROFILE` in the environment, including an empty value, wins and the file is not read; that source is named `environment`. The same variable in `builder.env` also wins, and the source is that file's path. `use <profile>` and `use --clear` say when the setting still overrides the file. A file that is not one registry name refuses `run`, `serve` and `bench` and names `use --clear`. A seat file that exists while `harness/seat_profile.py` cannot be read refuses those commands too, and names a reinstall or `sync_local_build.sh`. `use --clear` needs that reader, so it is not the remedy. Those three commands refuse a different profile before they take the card. `--override-lock` is that override. It does not skip a bad file, and it does not stand in for `--yes`.
- `A770B_API_KEY_FILE` (`${XDG_CONFIG_HOME:-~/.config}/a770-builder/api.key`): created on first `serve`, mode `0600`. Delete it to rotate; the next `serve` makes a new key and restarts the server.
- `A770B_MIN_AVAIL_MB` (default 20000) and `A770B_MIN_VRAM_MB` (default 3000): the budget gate's floors for available host memory and free VRAM. For containers the memory floor is checked before launch and is a page-cache floor, not a budget for weights held in host RAM; managed Strata checks it throughout serving. Before serving a model that keeps weights or experts in host RAM (`--n-cpu-moe`, SGLang tiers, Strata's host mirror), check free memory and keep memory-heavy work off the machine.
- `A770B_FRAMEWORK_PORTS` (ports the server must never bind), `A770B_HEALTH_URL` (read once before a start, for information only), `A770B_BUDGET_GATE` (an external script replacing the built-in gate), `A770B_ABSORB_MAX_S` (see [profiling.html](profiling.html#the-usable-window)).
- `A770B_OUTPUT_TOKENS` (by default half the context, kept between 4,096 and 32,000); the OpenCode, Docker and Compose settings are in [config/builder.env.example](https://github.com/KanenasInGreece/a770-builder/blob/main/config/builder.env.example).

### Per-profile overrides

Each registry profile exports `A770B_<PROFILE>_<FIELD>` defaults (the profile name uppercased, `-` as `_`), such as `MODEL`, `CTX`, `KV`, `EXTRA` and the thinking settings, overridable in `builder.env` or `builder.<mode>.env`; `python3 harness/profiles.py env` prints the full set. An override changes what is served, not what was measured.

**Never** set one profile's `A770B_<PROFILE>_MODEL` to another profile's file: the environment wins over the registry and silently swaps the two (`doctor` fails and `profiles` warns). **Never** add speculative-decoding flags unless that exact method and setting were qualified for the checkpoint, engine build, backend and card (see [profiling.html](profiling.html#speculative-decoding)).

## Getting weights and engines

### Engine recipes

`config/engines.json` names six recipes: `llama-vulkan`, `llama-sycl`, `vllm`, `vllm-exl3`, `sglang` and `strata`. Bringing your own engine stays accepted for every one of them. Which image is served is the order below. Strata has no image variable: after a build you still set the three paths the command prints.

`local-build.sh engine list` reads the catalog and `$A770B_DATA/engines.lock.json`. It pulls nothing. `--json` prints the same inventory. `engine list` shows each recipe's engine, backend, default channel, catalog size estimate, active build, and whether that image or host checkout is present on this machine.

`engine build <recipe>` and `engine update <recipe>` print the plan first. `--plan` stops there and exits 0, and it creates no data directory. Without `--yes` the command prints the same plan and exits 2. Nothing is pulled, cloned, built or downloaded until `--yes`.

`--build` is only on `build`. With no `--build`, llama.cpp uses its catalog `default_channel`, which is `latest`: the current `full-vulkan` or `full-intel` tag, resolved to a digest and then pulled by that digest. Pass `--build tested` for the catalog's tested llama.cpp build (`b12855` on Vulkan, `b11870` on SYCL). vLLM, `vllm-exl3`, `sglang` and `strata` default to `tested`. On stock vLLM, `latest` pulls the `:latest` tag, and any other `--build` value the command accepts, a commit included, is pulled as `intel/llm-scaler-vllm:<value>` with no version check. On llama.cpp, a commit is a source build. A llama.cpp `b<N>` that is not a tested entry is pulled as the catalog tag plus that id (`full-vulkan-b<N>` or `full-intel-b<N>`). Any other llama.cpp value the command accepts is pulled as that tag and is refused unless the binary's build equals it. `vllm-exl3` and `sglang` accept `latest` and a commit as source builds, described with those recipes below. Strata accepts its pinned tested builds (`v0.2.38` by default, or `v0.2.23` from `tested_builds`) and their commits; any other `--build` is refused, and the error names `A770B_STRATA_ROOT`, `A770B_STRATA_PYTHON` and `A770B_STRATA_ENGINE_SHA256` for a checkout you supply yourself. `update` re-resolves the catalog tag from the registry for llama.cpp and stock vLLM. It does not pull the digest stored in the catalog. llama.cpp records the build number the binary prints. Stock vLLM records the catalog tag only when the resolved digest is the stored one. When the tag has moved, the update stops before the pull and does not record the new image as `0.26.0-b2`. The catalog has no vLLM version or commit to compare. Run `engine build vllm --yes` to pull the stored digest, or `engine build vllm --build <tag> --yes` to pull another tag under its own id. `vllm-exl3`, `sglang` and `strata` move to their tested pins. It does nothing when the active build already matches that target and is still present.

`--sycl-target` is accepted on `build` and `update`. Only the `sglang` recipe uses it, as `N108_TARGETS` for `kernels/n107-qsa/csrc/build_sycl.sh`. The default is `A770B_SGLANG_SYCL_TARGET`, or `spir64`. The other offload kernel build stays on `spir64`.

The catalog's size estimates are about 4 GB for `llama-vulkan`, 15 GB for `llama-sycl`, 32 GB for `vllm`, 33 GB for `vllm-exl3`, 35 GB for `sglang` and 1 GB for `strata`. They are estimates in the catalog, not a measured download.

What is fixed before the command runs, and what the command then fetches:

- `llama-vulkan` and `llama-sycl` pull `ghcr.io/ggml-org/llama.cpp` by digest after the tag is resolved. A tested entry that stores a digest is pulled as that digest. A tested entry that stores a tag and no digest is resolved from that tag and then pulled by the digest. A tested entry that stores only a commit is a source build of `ggml-org/llama.cpp` (`https://github.com/ggml-org/llama.cpp.git`) from `.devops/vulkan.Dockerfile` or `.devops/intel.Dockerfile`, with every external base rewritten to a digest. When a pull was asked for a build id, it is recorded only if the binary's build matches that id, and, when the tested entry stores a commit and the binary prints one, only if they match. `latest` asks for no build id and records the build number the binary prints and the digest that was pulled, after the same trust check.
- `vllm` pulls `intel/llm-scaler-vllm`. The tested build uses the digest stored for `0.26.0-b2`.
- `vllm-exl3` clones `0xSero/exl3xpu` (`https://github.com/0xSero/exl3xpu.git`) and builds `docker/Dockerfile`. On every channel the build uses the Dockerfile's own `FROM` lines. One that names `intel/llm-scaler-vllm:0.26.0-b2`, or the bare name, gets the stored digest. Any other tag is resolved to a digest at build time, and a `FROM` that is already pinned is kept. `latest` builds the repository's current HEAD.
- `sglang` clones `sybil-solutions/trellis-serve` and `sybil-solutions/qwen-serve` and builds them on `lmsysorg/sglang` at the stored digest. With `--build latest`, both repositories are cloned at HEAD and the base tag is resolved at build time. The harness writes that Dockerfile; its steps run `apt-get` and `pip`. The image builds `_moe_a8x.so` with `MOE_EXACT=1` for the exact-miss path (`EXL3_EXACT_MISS`). After the plugin copy, one process loads that library through `EXL3_MOE_LIB` and `qsa_row_sycl.so`. On that step it sets `EXL3_NVTIER`, `EXL3_NVTIER_STORE`, `EXL3_NVTIER_LAYERS`, `EXL3_NVTIER_PRIOR`, `EXL3_NVTIER_SVM_PREFETCH`, `EXL3_NVTIER_STAGE`, `EXL3_NVTIER_NO_VICTIM`, `EXL3_NVTIER_ASYNC`, `EXL3_NVTIER_STAGE_PROF`, `EXL3_NVTIER_PREFILL_M`, `EXL3_NVTIER_KERNEL_PREFILL_M`, `EXL3_NVTIER_PROF_EVERY` and `EXL3_NVTIER_FILL_THREADS`, then checks `NvTierAsync.step`. No full build of this recipe has been run.
- `strata` clones `Niko1221/Strata` (`https://github.com/Niko1221/Strata.git`) at the pinned commit for the selected tested build and downloads the matching engine archive. By default it uses `v0.2.38` (`strata-q4-lite-0.1.84-linux-x86_64-sycl.tar.gz`, release `v0.2.34`). `--build v0.2.23` remains selectable from `tested_builds` (`strata-engine-0.1.69-linux-x86_64-sycl.tar.gz`, release `v0.2.22`). When Python's tarfile has no data filter, an archive that contains any symlink or hardlink is refused before anything is written. The message says to use Python 3.12, or 3.8.17 / 3.9.17 / 3.10.12 / 3.11.4 or a later patch release. An archive with no symlink or hardlink is still extracted. With the data filter, a member under an earlier symlink is refused and a link whose target leaves the destination is refused.

The `vllm-exl3` and `sglang` recipes have not had a full build from public sources.

The `strata` recipe has, once, on one host, from the a770-builder 0.6.12 code, built Strata `v0.2.23` (`0.1.69`; now selected with `--build v0.2.23`, since `v0.2.38` is the default). The host was Fedora, with system Python 3.14, uv 0.13.5, and an Arc Pro B70. `engine build strata --yes` into an empty data directory succeeded. It checked out the `v0.2.23` commit. That build's engine archive hash and binary hash matched. The virtualenv requirements installed. The install was about 984 MB on disk. An isolated `local-build.sh engine build strata --yes` run (`v0.2.38` / `strata-q4-lite 0.1.84`) completed into an empty data directory. It checked out commit `91eb3c22e7e3986030e2304a5d6c77d7672c3494`. The engine binary SHA-256 matched `33dc713f059bc32b7d2a37ffab1704a43423322d1a600bc4d65da06eb4d1afd3`, and all four pack-prep tools were present.

The shipped `qwen38-flash-next-iq3s-strata` profile was then served from that install. The three variables the command prints were exported. The run config was written by hand. The pack was already prepared. VRAM after load was 26.97 GiB, read from `local-build.sh status` while serving. The row says 26.98. A small file-writing brief ran, and `verify` passed.

llama-benchy ran 3 times at each prompt size, and each run generated 128 tokens. Decode was 30.3 tok/s at 8,192 prompt tokens and 29.9 tok/s at 32,768. The row says 30.3 and 29.9. Prefill was 1,727 tok/s and 1,824 tok/s. The row says 869 and 1,627. Why prefill differs, most at 8,192 tokens, is not known.

Still untested: `engine update`, another distribution, this profile's kit run, and an end-to-end real-weight `strata-prep --yes` run (only `--plan` on real weights and mocked `--yes` unit tests have run so far).

Image builds are tagged `a770-builder/<recipe>:<build id>` and recorded by image id. The Strata tree is `$A770B_DATA/engines/strata/<version>/` (`src`, `venv`, `engine`). A SGLang build also copies `/opt/sglang-overlay` to `$A770B_DATA/engines/sglang/<build id>/` and writes `overlay.env` there. Nothing reads `overlay.env` for you: copy its lines into the SGLang env file. It does not set `A770B_SGLANG_PACK` or `A770B_SGLANG_TCACHE`. Source checkouts used for an image build are temporary and are removed. The lock is `$A770B_DATA/engines.lock.json`, written only after the checks in [security.html](security.html#engine-builds). A write that replaces an existing file copies those previous bytes to `engines.lock.json.bak`. The first write, when there is no file yet, copies the new document there instead. A lock that fails to parse is not rewritten.

A serve picks a container image in this order: the image variable in the environment, the lock's active build for the recipe, the row's `vllm_image` when the backend is vLLM, then the same variable in the compose env file beside the envelope. An image variable set in `builder.env` is exported into the environment and beats the lock. One you exported before the harness starts still wins over `builder.env`. A pin in the compose env file loses to a lock build, and that change is made with no notice. The variables are `A770B_LLAMA_IMAGE` for Vulkan and SYCL, `A770B_VLLM_IMAGE` for vLLM, and `A770B_SGLANG_IMAGE` for SGLang. Strata is not chosen this way. A row's `engine_tested.recipe` selects the lock entry when that recipe's catalog backend is the backend being served. A recipe whose catalog backend is different is ignored: the serve uses what a row with no recipe would use, a vLLM row that still names `vllm_image` stays off the stock `vllm` lock, and the notice names the row recipe and both backends. A missing lock is not an error; the next source is used. A lock that does not parse, that fails validation, or that is a symlink, stops the serve only when no image variable is set and a recipe applies, because the environment is read first. `engine list` stops on that lock. `engine build` and `engine update` stop on it when they run with `--yes`; `--plan`, and a run without `--yes`, do not read it. Restore it with `cp $A770B_DATA/engines.lock.json.bak $A770B_DATA/engines.lock.json`, or build the recipe again. Do not delete the lock to get past the error.

What `qualify export` copies from a row, and the shape of `artifact`, `engine_tested` and `image_options`, is in [kit/PROFILE.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/PROFILE.md) and [profiling.html](profiling.html#exporting-a-row).

### Downloading and placing weights

Each profile's file and source are in its registry row (`model`, `source`) and on [catalogue.html](catalogue.html). A GGUF quant label names only the weight encoding; activations stay at the engine's working precision unless the checkpoint quantises them. `fetch <profile>` prints the byte size, the licence, the destination and the free space. It downloads only with `--yes`, into dot-prefixed temporary files, and keeps a file only when its sha256 matches the row. A directory is published by one rename after every file is verified. A token already on the machine is used and is not printed. A redirect to another host is followed without that token, the token is not placed in a URL, and a redirect that is not https is refused. A row without the artifact fields it needs is refused, and the message names the missing fields. `swap in <profile|name>` copies a storage file into the first working directory when there is room. A directory that already exists is compared file by file: missing files are copied and a differing file is not overwritten. A file that differs, on its own or inside a directory, is left in place and `swap in` exits 2. `fetch` will not add files through a destination directory that is a symlink. Remove that link and run `fetch` again with `--yes`. `swap out <name> --yes` removes the working copy only when a different storage copy has the same sha256 and the file is not being served. Two mounts of one network or fuse export count as one copy. nfs and nfs4 are one filesystem, including when one export is nested inside the other, and the same is true of cifs and smb3. CIFS and SMB compare the whole location without regard to case: host, share, and the path below the share. An NFS path stays case-sensitive. A host named once by address and once by name cannot be detected. An unreadable live Strata snapshot refuses the removal, and a missing snapshot or config path is named. A Strata `.strata.json` is not copied; regenerate it on this host so its paths match. Download public weights into a directory named by `A770B_MODELS` or `A770B_MODEL_STORE`:

```bash
uvx --from huggingface_hub hf download <org>/<repo> [<filename>] --local-dir ~/LLM/tested
```

`A770B_MODELS` is one working directory, or several separated by colons. A single value is that same directory. A file in a subdirectory is found by its file name, four directories down, which covers `snapshots/<rev>/file`. A name that already contains a slash, such as `Qwen/Qwen3-32B`, is that path under the directory: llama.cpp passes the last component, and vLLM passes the path under the mount.

The container mounts only the one configured directory that holds the model, at `/models`, not the other directories in the list. A working directory or a storage directory on a local disk is relabelled with the SELinux `:z` suffix when it is that mount. nfs, nfs4, cifs, smb3, 9p and fuse are mounted `ro` without `:z`, because those filesystems cannot relabel a file. The same `ro` is used when one of those filesystems is mounted inside the directory, so a relabel of the parent does not reach it. A symlink below the mounted directory whose target leaves that directory is refused, and the message names the fix. A symlink that is a parent of the directory is not an escape. A symlink that points at a file in another configured directory is skipped, and the copy in that directory is used. An absolute model path is still accepted. When that path, as written, is under a configured directory, that directory is the mount, and a symlink below it whose target leaves it is refused. When it is a file outside the lists, that file is the mount, read-only, with `:z` when the filesystem can relabel the file. `models` and `report` call that file outside every configured directory. They do not call it a working directory. A split GGUF mounts each shard file the same way, and the other shards are added by a compose override. The parent directory is not mounted. When it is a directory outside the lists, that directory is the mount. It is not relabelled when it is the home directory, when it contains the home directory, or when another filesystem is mounted inside it. The sandbox never mounts these directories. For `bench` and the ladder, keep `tokenizer.json` or `tokenizer_config.json` beside the weights or in `A770B_TOKENIZER_DIR`.

`A770B_MODEL_SHA256` is an optional colon-separated list of 64-character sha256 hex digests. When it is set, a copy whose weight hash matches is preferred over an earlier directory. A value that is not those digests is ignored, and the message says to unset it or correct it. One bad value does not fail every lookup. `--sha256` on the resolver does the same match for that one command, and a bad `--sha256` fails that command.

### Containerized backends

`serve` picks the envelope from the profile's `backend` and pairs it with the `.env` beside it. `select_serve_envelope` sets `A770B_COMPOSE_ENV_FILE` to that sibling for the backend it is serving. `models`, `menu` and `report` read that same sibling. A value already in the environment does not replace the other backends' files:

| Backend | Envelope | Env file | Engine |
|---|---|---|---|
| `vulkan` | `compose/a770-vulkan.yaml` | `compose/a770-vulkan.env` | llama.cpp, `full-vulkan` image |
| `sycl` | `compose/a770-sycl.yaml` | `compose/a770-sycl.env` | llama.cpp, `full-intel` image, after oneAPI setup |
| `vllm` | `compose/vllm.yaml` | `compose/vllm.env` | `vllm serve`, after oneAPI setup |
| `sglang` | `compose/b70-sglang.yaml` | `compose/b70-sglang.env` | `sglang.launch_server`, started through `harness/sglang_launch.py` ([the key](security.html#the-key-on-sglang)) |

1. **Find the card's DRM nodes and the host group ids.** **Never** assume `/dev/dri/card0` or `/dev/dri/renderD128` (the numbers move between boots), and **never** pass all of `/dev/dri` into a container (that exposes other GPUs):

   ```bash
   lspci -nn | grep -i vga
   ls -l /dev/dri/by-path/
   getent group render; getent group video
   ```

2. **Fill in the env file**: `A770B_DRM_CARD`, `A770B_DRM_RENDER`, `A770B_RENDER_GID` and `A770B_VIDEO_GID`.
   - **vLLM:** also set `A770B_BY_PATH_DIR`. **Never** point it at `/dev/dri/by-path` on a host with more than one GPU; point it at a directory holding only the builder card's two `pci-<bdf>-card` and `pci-<bdf>-render` links.
   - **SGLang:** set `A770B_SGLANG_CARD_NODE` and `A770B_SGLANG_RENDER_NODE` to what `readlink -f` prints for the two by-path nodes (remapping onto `card0`/`renderD128` is refused), fill in the host paths, and keep `EXL3_NVTIER_NO_VICTIM=0` (serve refuses `1`).
   - **Parsers (vLLM and SGLang):** name the tool parser, and the reasoning parser where reasoning is on, explicitly (`^[a-z0-9_]+$`). **Never** set a parser or reasoning mode to `auto`; it is refused, because a log line naming a parser does not turn it on.
3. **Build or pull the image and pin it** by digest or image id, or use [Engine recipes](#engine-recipes). For llama.cpp use `full-vulkan` or `full-intel`, **never** `server-*` (no `llama-bench`). Before every start or bench, the trust gate refuses known compromised base images and scans the image it is about to start; where an `.env.example` gives a `docker build -f compose/refresh-ca.Dockerfile ...` command, run it and pin the result (see [security.html](security.html)). What then wins over a pin in that env file is the order under [Engine recipes](#engine-recipes).
4. **Start and stop only through `local-build.sh serve <profile>` and `local-build.sh stop`.** **Never** run a bare `docker compose up` (or `--no-recreate`): it skips the profile's arguments, the trust gate, the budget gate, the VRAM check and the record of what is served.

### Managed native Strata (`engine: strata`)

Managed Strata runs an audited Strata terminal checkout: v0.2.23 (commit `4560d03793482ef367294cfbd86a4df8d5679e72`) or v0.2.38 (commit `91eb3c22e7e3986030e2304a5d6c77d7672c3494`), both requiring a clean checkout on the host.

1. **Prepare the runtime and the JSON config.** `engine build strata` can install the pinned checkout and then prints the three variables; it does not export them, and serve does not read the lock for them. Set `A770B_STRATA_ROOT` (the clean checkout), `A770B_STRATA_PYTHON` (its prepared Python) and `A770B_STRATA_ENGINE_SHA256` (the engine binary's SHA-256). What that build has not done is under [Engine recipes](#engine-recipes). Use `local-build.sh strata-prep --raw-dir <dir> --plan` to preview pack preparation with zero writes. Add `--yes` to stage `tokenizer-compat/` and `generation_config.json`, run the four tools under `<A770B_STRATA_ROOT>/terminal/tools/`, and write the `.strata.json` config. It uses the engine binary from `engines.lock.json` or `<A770B_STRATA_ROOT>/../engine/strata`. If the lock's checkout disagrees with `A770B_STRATA_ROOT`, `strata-prep` warns and uses the sibling engine binary, or refuses if missing. It passes `--compat-bf16` to `iq_pack.py` and `Q4S_ROT=0` to `qwen4_strata_to_gguf.py`. Pass `--vram-reserve-mib <int>` to override the default `3600` MiB reserve. Shipped configs use `3600` or `5120` depending on headroom. Pass `--candidate-out <path.json>` to emit a ready candidate manifest for `qualify start`. The tokenizer directory needs both `vocab.json` (for Strata) and `tokenizer.json` (for the harness). When a pack's `tokenizer/tokenizer.json` is a Strata stub (`"model": "<string>"`), set optional `eval_tokenizer` to the absolute path of the full Hugging Face tokenizer directory for `bench` and `qualify` (or pass `--tokenizer` / set `A770B_TOKENIZER_DIR`); falling back to a stub is refused. The config (the profile's `model`, or `A770B_STRATA_CONFIG` with `A770B_STRATA_CTX` for the temporary `strata-candidate` profile) sets `backend` (`intel` or `sycl`), `parallel` 1, absolute `exe`, `cwd` and `tokenizer`, `model_name`, and an `args` array holding every engine flag. Flags that select devices, slots, batches, splits or serving modes, and loop flags (`--loop`, `--loop-adapter`, `--loop-passes`, `--loop-coda`, `--loop-file`, `--loop-direct-t1`), are refused; keep replicas, splitting, fallback, vision, MCP, before-load commands, `vram_elastic`, `mtp`, `qwen4_mtp*`, `qwen4_draft_vocab`, `qwen4_loop`, and `loop_direct_t1` disabled (`qwen4_mtp_mode` accepts `"off"`). `args` must state the VRAM reserve as `--vram-reserve-mib <MiB>`. Pin every draft file (`--draft-model`, `--mtp-draft-vocab`, `--mtp`, or an MTP directory's `draft_vocab.bin`) by absolute path and SHA-256 in `draft_asset_sha256`.
2. **What the harness holds the engine to.** At start and on reuse it compares the running engine's command line with the config: the executable, every configured flag and value, and no `--vram-reserve-mib`, `--kv-resident`, draft/MTP (`--mtp`, `--mtp-draft-vocab`, `--draft-model`, `--draft-conf`), or loop (`--loop`, `--loop-adapter`, `--loop-passes`, `--loop-coda`, `--loop-file`, `--loop-direct-t1`) flag the config does not state. A mismatch stops a fresh start; a reused instance is refused and left running. Other flags the terminal adds are recorded in the launch evidence as `engine_args_added`. A config that would make the terminal start a different, model-specific engine in place of a generic `strata` executable is refused. The harness stops the terminal from raising the conversation-cache budget above the engine's own limit; the engine's automatic cache stays on and uses host memory.
3. **Loopback and one device.** Set `A770B_HOST=127.0.0.1` and clear any ambient `ZE_*`, `UR_*` and SYCL device filter variables. Pin the single Level Zero device matching the card's PCI id (`level_zero:<index>`) via `A770B_STRATA_ONEAPI_DEVICE_SELECTOR` (preferred so `A770B_ONEAPI_DEVICE_SELECTOR` can stay `level_zero:gpu` for containerized SYCL), via `A770B_ONEAPI_DEVICE_SELECTOR=level_zero:<index>`, or via `env.ONEAPI_DEVICE_SELECTOR` in the prepared config when neither pins an index. `harness/serve_strata.sh gate [<config>]` reads `<config>` or falls back to `A770B_STRATA_CONFIG`.
4. **One GPU server at a time.** Stop a running builder container before starting managed Strata, and stop Strata before starting a container.

The harness starts the terminal as `python -s -m serve.server` with `--offline`, gives it its own home, settings, profiles and state directories, and switches off saved presets and downloads. The launch evidence records the source revision and the SHA-256 of the engine, tokenizer and config; the server and engine logs are separate. `serve` reuses a running instance only when it is the harness's own launch and matches, and `stop` ends it through the recorded process identity. Note the model artifacts and their checkpoint or revision with your measurements.

## Reading logs and diagnosing slow runs

### Where to look

`<label>.task.md` keeps request timings and token counts only. Device and kernel lines are in the container log (`docker logs`, or `$A770B_DATA/logs/llamacpp-a770.log` after `stop`), in `$A770B_DATA/results/serve-<profile>-<stamp>.evidence.json`, in the Strata server and engine logs under `$A770B_DATA/logs/`, and in llama-bench output from `bash harness/serve_compose.sh bench -- -m /models/<file.gguf> -ngl 99 -c <ctx> -n 128` (run with the server stopped).

Run device diagnostics with the resolved builder environment and the same pinned image as the profile. To list the devices that image sees, run llama-bench through the same script, which applies the image trust check first (with the server stopped; name the envelope of the backend you mean):

```bash
A770B_COMPOSE_FILE="$PWD/compose/a770-vulkan.yaml" bash harness/serve_compose.sh bench -- --list-devices
A770B_COMPOSE_FILE="$PWD/compose/a770-sycl.yaml" bash harness/serve_compose.sh bench -- --list-devices
```

Confirm that the device list names the intended card before benchmarking.

### What llama.cpp logs say on Intel Arc

- **Device list:** `Vulkan0` or `SYCL0` must name the builder card. If the list is empty or names the desktop GPU, stop: the DRM nodes or `A770B_VK_DEVICE_SELECT` are wrong.
- **Vulkan banner (llama-bench):** `matrix cores: none` and `int dot: 1` are normal on Intel Arc with Mesa. `int dot: 1` means the capability exists, not that a file used it; `fp4: 0` means no native fp4, so `Q4_*` files stay weight-only.
- **SYCL:** there is no `matrix cores:` line. The CPU backend library always loads beside the GPU one; that is not CPU fallback. At `-lv 4` (the default on every managed start), the log names the GPU on its `SYCL0` line, and llama-bench JSON reports `"backends": "SYCL"` and `"n_gpu_layers"`.
- **Offload and host buffers:** llama.cpp on Intel Arc does not print `falling back to CPU`, `FlashInfer`, `CUTLASS` or `Marlin`; do not look for them. Partial offload shows as `offloaded N/M layers to GPU` with N below M. `*_Host ... buffer size` lines (`ram_gb_extra`) are normal host buffers. `model has unused tensor ...` means the file has heads the engine does not use, such as an MTP head.

### What vLLM logs say on Intel Arc

vLLM's Intel XPU build runs on Xe2 cards and refuses Xe1 (A770). It names the kernel it selected:

| Log line | Meaning |
|---|---|
| `Using XPUwNa16LinearKernel` / `int4_gemm_w4a16` | The native XPU W4A16 kernel for this checkpoint. |
| `Using gptq_gemm` | The working Intel XPU GPTQ / AutoRound W4A16 path. |
| `Please switch to gptq_marlin` | A CUDA warning. Marlin is NVIDIA-only; do **not** chase a Marlin flag or file. |
| `gptq_marlin_repack`, or `vllm._C` missing during kernel setup | The checkpoint selected a CUDA kernel: wrong file or `--quantization`. |
| `Failed to import from vllm._C` at import | Expected on the Intel XPU image. |

GGUF files are not supported on vLLM XPU.

### What to do when a run is slow

A slow run is usually the wrong file or backend for the card, not the wrong model family. In order:

1. Confirm the device and backend lines above.
2. Confirm the weights are on the GPU: VRAM after load in `status` or `nvtop -s`, and `offloaded N/M layers to GPU` with N equal to M.
3. Look for a kernel miss: decode in a CPU-like range while VRAM is full. Try the same file on the other llama.cpp backend at the same prompt depth. **Never** run `llama-server -ngl 0` on a large model on the host as a CPU test.
4. Try a checkpoint with a native kernel on that card, such as AutoRound W4A16 on vLLM on Xe2.
5. Check prompt size and flash attention. Point briefs at files, not directories. If long prefill slows sharply or `journalctl -k` shows a GPU engine reset, measure the model with `-fa off` and an `f16` V cache (see [profiling.html](profiling.html#the-speed-screen)).

## What the harness touches on the host

The harness runs as you, outside the sandbox, starts one model server on the loopback port, and writes under `A770B_DATA` and `A770B_API_KEY_FILE`. Host paths, mounts, network access and your security duties are on [security.html](security.html).
