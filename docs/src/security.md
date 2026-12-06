# Security

This page says what the sandbox gives the local model, what the harness does on your host, and what you must do yourself. The model writes code nobody has reviewed yet, on the same machine as your credentials and your live checkouts, so its boundary is a kernel one rather than an instruction in a prompt. Installing and configuring is on [running.html](running.html); the packages the sandbox needs are on [prerequisites.html](prerequisites.html).

## The sandbox

Builds and `verify` phases run inside `bubblewrap`, set up by [harness/sandbox_run.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/sandbox_run.sh). Before anything is mounted, the script judges the working tree by the harness's path policy: it refuses to run while `A770B_REFUSE` is empty, and refuses a tree that is, contains or lies inside a protected checkout, an agent home, `~/.config`, `~/.ssh`, the harness's own project or its logs, results, hidden tests and cache. It also refuses a missing tree or client configuration, or a missing `bwrap`, `socat`, `uv` or `setpriv`. For a model run it also refuses a seat that holds [project configuration](#project-configuration-in-the-seat).

`check` runs the model's one-file reply with `sandbox_run.sh --code-only`. That path does not install OpenCode, does not download, and has no network. Only the temporary directory is writable. The default sandbox path selects a local OpenCode 1 and does not download one.

### What is mounted

The sandbox has a private, empty home directory held in memory, private `/tmp` and `/run`, and its own `/proc` and `/dev`. Beyond those, it sees:

| Path inside | Access | What it is |
|---|---|---|
| `/usr`, `/etc` | read-only | The host's system directories. |
| The seat | read and write | The one tree of yours the model can change. |
| The seat's `.git` | read-only | The model reads history and status and can write nothing there. |
| The OpenCode binary directory | read-only | The coding client. |
| The rendered client configuration | read-only | The OpenCode configuration the harness renders; your global one is not mounted. |
| `A770B_OPENCODE_MODELS`, when the file exists | read-only | The client's model list, so none is fetched. |
| `uv` and its managed Python versions, when present | read-only | The test runner and interpreters. |
| The warmed `uv` cache | read-only | Copied to a private cache at start, so a run cannot change the one later runs use. |
| The model server's bridge socket, builds only | socket | The route to the model server. |

The client's data directory starts empty for each run, and the environment is cleared and rebuilt from a short fixed list, so your shell's variables do not reach the model.

### Network and processes

- The network namespace is unshared: the sandbox has loopback only, with no LAN and no internet.
- During a build, a bridge forwards a loopback port inside the sandbox, through a Unix socket, to the configured model server address and nowhere else. For SGLang, vLLM and Strata the host end of the bridge also records the token counts of each response.
- `verify` runs with no bridge, and its client configuration holds a placeholder instead of the key.
- Process, hostname and IPC namespaces are unshared and the sandbox gets a new session. It is set to die with its parent, and so is the bridge.
- The harness's lock descriptors are closed, so they do not cross into the sandbox.
- Where a transient user scope can be created, the sandbox runs in one under `a770b-sandbox.slice`, so an out-of-memory kill is recorded; the harness sets no memory, CPU or task limit on it. Where it cannot, the script says `isolation=none`; the `bubblewrap` boundary above is the same.

### The client's own rules

Inside the sandbox, the rendered configuration denies shell commands by default and allows a list, turns off MCP, web fetch and skills, and denies its file-read tool `.env` and key files. A run specification can add command patterns, never remove one, and the harness's deny rules are rendered after them ([running.html](running.html#run-specification---spec-specjson)). These rules are a second layer: the boundary is the sandbox.

A tool call that OpenCode sees reaching outside the seat is refused (`external_directory` is `deny`): the model is told so and the run continues, and OpenCode's own saved tool output stays readable. This is the client's check on the paths in a call; a program the model runs is held by the sandbox alone.

### Project configuration in the seat

OpenCode reads `opencode.json`, `opencode.jsonc` and `.opencode` in the seat root as project configuration, over the rendered configuration, so they can grant permissions and load plugins and tools.

- While one of the three exists there, as a file, directory or symlink, tracked or not, `run`, `build_local.sh`, `sandbox_run.sh` for a model run, `run_one.sh` and `measure_overhead.sh` refuse (exit `2`) before they start anything. `verify` starts no OpenCode and does not require its binary, so it does not refuse them.
- The reset removes an untracked one. A tracked one has to leave the repository the seat is cloned from.
- A repository's `AGENTS.md` is not affected.
- A managed configuration under `/etc/opencode` on the host would override the rendered one too, in the sandbox as well, since `/etc` is mounted there. Only root can write it, and the harness does not look for it.
- The names are those OpenCode 1.19.6 reads; another release has to be checked again.

## After the model has finished

- The capture reads the seat with Git commands that ignore global and system configuration and switch off hooks, LFS filters, pagers, credential helpers, external diff programs and textconv. It executes nothing the model wrote.
- The host does not read through a symlink the model left. The patch leaves it out, and `verify` refuses a patch that would create or retarget one ([running.html](running.html#what-the-capture-records)).
- The reset removes tracked, untracked and ignored changes, keeping only the harness's own brief copies. An untracked directory that is itself a Git repository is left, except under the three [project configuration](#project-configuration-in-the-seat) names; the seat then reads as dirty and the next run refuses it.
- `verify` applies the patch to a clean seat and runs the tests in a fresh sandbox. A passing verdict covers those checks, not whether they cover the brief.
- A hidden test guards against mistakes, not against a hostile patch: it is copied in only after the patch applies, but the patched code can then read it and print it into the verify file.

## The model server and its key

- Container servers publish their port on `127.0.0.1` only, and are given the builder card's two device nodes rather than all of `/dev/dri`.
- The llama.cpp, vLLM, SGLang and managed Strata servers the harness starts take an API key from `A770B_API_KEY_FILE`. The harness creates the file readable by you alone (mode `0600`).
- The harness does not put the key on a command line, which other users of the host can read: servers read the mounted key file, and the harness's clients and its configuration renderer take it from a file, a header file or their environment.
- A build's client configuration carries the key, so the model inside a build can read it. For a server the harness manages, it opens only that server. Delete the file to rotate it; the next `serve` makes a new one.

### The key on SGLang

SGLang takes the key only as a flag and may log its arguments. The container therefore runs [harness/sglang_launch.py](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/sglang_launch.py), which adds `--api-key` inside the interpreter, runs the server as its child and replaces the key in the container's stdout and stderr with `[api key redacted]`. A file SGLang writes itself into a mounted directory is not rewritten.

- The key must be 8 or more characters of letters, digits and `._~+/=-`.
- `--api-key` or `--admin-api-key`, or a shortening of either such as `--api` or `--admin`, in `--extra` or a profile's `extra` stops the server at launch.
- Whether you supplied the image or `engine build sglang` built it, once the server is healthy [harness/sglang_key_check.py](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/sglang_key_check.py) asks it: chat completions without a key or with a wrong one must be refused, `/generate` without a key must be refused or absent, `/server_info` and `/get_server_info` must not hand out the key, the key must open `/v1/models`, and no process command line may carry it. Otherwise the container is stopped and the start fails (exit `3`).
- A running SGLang server is reused only if it passes the same check. The check is made then and at start, not continuously.
- It samples the routes named above and no others. SGLang may answer its health and metrics routes without a key; this has not been verified on a real image, none being present when the check was written.
- A server you started yourself and attach to is not checked.

## Qualification jobs

A detached [qualification job](profiling.html#profiling-with-qualify) runs with no one watching it.

- Its job directory is mode `0700` and its files `0600`. The runner refuses a symlink in the job path and at the files it writes there, checking each path and its parent before it opens it.
- `--api-key` in `--extra` or in a profile's `extra` is refused. Authentication stays in the harness's key file, and the runner puts no key on a command line, in `job.json`, in the report or in the launch arguments.
- The runner does not record its environment. It does record what it was given, such as the hook paths and the profiles file.
- `qualify stop` signals a running runner only when its process id, start time and command line match the job.
- The `A770B_QUALIFY_PRE` and `A770B_QUALIFY_POST` hooks run as you, outside the sandbox.

## Image trust checks

Before a container server starts or a benchmark runs in its image, the harness refuses published images that are known to trust the compromised emSign ECC Root CA - G3 root, scans the image it is about to start in a container with no network, and starts the same image id it scanned. [compose/refresh-ca.Dockerfile](https://github.com/KanenasInGreece/a770-builder/blob/main/compose/refresh-ca.Dockerfile) builds a refreshed image. It needs a certifi that `/opt/venv/bin/python3` or `/root/.venv/bin/python3` can import or, where neither of those is executable, one that `/usr/local/bin/python3` or `/usr/bin/python3` can import. Only a virtualenv that has pip gets newer pip and certifi packages; elsewhere the build cleans the trust bundles and leaves the package versions alone. The harness also refuses to start when `uv` or `uvx` on `PATH` is older than 0.13.4. What a refreshed image still trusts, and the versions to keep on the host, are in [SECURITY.md](https://github.com/KanenasInGreece/a770-builder/blob/main/SECURITY.md#what-you-must-do-yourself).

## Engine builds

`local-build.sh engine build` and `engine update` are the commands that fetch an engine. The operating steps are on [running.html](running.html#engine-recipes). This section is what those commands check, and what they do not.

With `--yes` they reach the network. Image pulls are `docker pull` of `<repo>@sha256:<64 hex>` only. A tag is turned into that digest first, through the local builder or the registry's manifest request, and the pull then uses the digest. There is no signature or provenance check on an image: a tag becomes whatever digest the registry returns at that moment, the default tested Vulkan build `b12855` stores a tag and no digest, and the llama.cpp check reads that image's own `--version`. The shipped catalog names each repository as `org/repo`, which becomes `https://github.com/<org>/<repo>.git`. `ssh://`, `git://` and `ext::` are refused. A `file://` URL or an absolute path is accepted. The checkout is kept only when `HEAD` starts with the requested commit. There is no signature check on that commit. Strata also downloads the engine archive URL in the catalog over HTTPS, stops past 1 GiB, and compares the file's SHA-256 and the unpacked engine binary's SHA-256 with the two values stored beside that URL. When Python's tarfile has no data filter, an archive that contains any symlink or hardlink is refused before anything is written. The message says to use Python 3.12, or 3.8.17 / 3.9.17 / 3.10.12 / 3.11.4 or a later patch release. An archive with no symlink or hardlink is still extracted. With the data filter, a member under an earlier symlink is refused and a link whose target leaves the destination is refused. The Python requirements in that checkout are then installed with `uv pip` when `uv` is on `PATH`, or else with that virtualenv's pip, on the host, as you, not in a container, and those packages are not checked by hash. The pip fallback is refused before it installs when that pip is older than 26.2.2, including a pre-release such as 26.2.2rc1, and vendors `pip/_vendor/certifi/cacert.pem`. The message says to install uv 0.13.4 or newer. A distribution pip that has no vendored bundle is still used.

A source build runs the Dockerfile's own steps in a container. The harness rewrites an external `FROM` and `COPY --from` to a digest, and it refuses an unpinned `# syntax=` line or an unpinned `RUN --mount` `from=`. It does not review the other instructions. `docker build` is not passed `--network=none`, so a `RUN` step can fetch. The harness writes the SGLang Dockerfile. That file copies the cloned trees and then runs the upstream build scripts from those trees, `apt-get`, and `pip install --no-deps onednn==2026.0.0 onednn-devel==2026.0.0`, with no hash on that pip install. The other source recipes run the upstream Dockerfile after the pin rewrite. The `vllm-exl3` and `sglang` catalog fields that name a prebuilt image are not read, and those images are not pulled.

An image is recorded in `engines.lock.json` only after the same certificate trust gate a serve uses. The gate runs the image with no network. When it passes, the image is tagged and then recorded. When it fails with the marker for the compromised emSign root, a refreshed image is built and scanned again, and the final tag is applied only after that second scan passes. Any other gate failure stops the command and does not record the image. Strata has no image, so it does not take this scan. It is recorded after the two SHA-256 checks, a clean checkout, and an offline `import sys` of the new virtualenv. The old Strata directory stays until that record is written.

None of this checks that the engine runs a model or that a weight file matches a row. A full build of `sglang` or `vllm-exl3` from these public sources has not been completed. One `strata` build has. The record is on [running.html](running.html#engine-recipes).

## What the harness touches on the host

The harness runs as you, outside the sandbox.

- **Files.** It reads model files under the directories in `A770B_MODELS` and `A770B_MODEL_STORE`, and hidden tests under `A770B_HIDDEN_ROOT`, writes under `A770B_DATA` (results, logs, the rendered configuration, caches and qualification jobs), creates the API key file, and installs the pinned OpenCode under `A770B_OPENCODE_HOME` only when you run `local-build.sh setup-opencode --yes`. It resets the seat you name. A container mounts only the one configured directory that holds the model it is serving. That directory is relabelled with `:z` when it is on a local disk, including a storage directory. nfs, nfs4, cifs, smb3, 9p, fuse, and a mount of one of those inside the directory, omit `:z`. An explicit file outside those directories is mounted as that file, read-only, with `:z` when the filesystem can relabel the file. A split GGUF mounts each shard file, and no parent directory. An explicit directory is mounted as that directory, without `:z` when it is the home directory, when it contains the home directory, or when another filesystem is mounted inside it. A symlink below a configured directory whose target leaves it is refused, including when the path passed to the mount is the absolute path the resolver returned. A parent symlink of the directory is not.
- **Processes.** It starts and stops its own server containers through `docker`, or the managed Strata process on the host, and creates transient user scopes and units through systemd.
- **System information.** It reads the kernel log for GPU resets, `nvtop` for VRAM, and where `nvtop` gives only a percentage, the `fdinfo` of processes you can read.
- **Network.** It talks to the model server. A run does not download OpenCode. `local-build.sh setup-opencode --yes` downloads the pinned release. `A770B_OPENCODE_FETCH` does not install anything. `uv` and `uvx` fetch the Python packages the host-side tools need (benchmark client, tokenizer library, warmed cache), and a tokenizer is fetched when you name a Hugging Face id. `check-update` asks for the latest version only when you run it. `engine build` and `engine update` fetch what [Engine builds](#engine-builds) names, and only after `--yes`. `fetch` downloads a profile's weights only after `--yes`. A token already on the machine is sent as a header and is not printed. `A770B_HEALTH_URL`, when set, is read once before a server starts; `A770B_FRAMEWORK_PORTS` names ports the server must never bind.

## What you must do yourself

- Set `A770B_REFUSE` to every live checkout on the machine. The guard knows only the trees you list.
- Keep the seat a standalone clone, never a linked worktree or a live checkout.
- Use one operator account. `docker` is root-equivalent; do not add a service user or a second account to it.
- Judge a run by its capture and `verify`, never by its exit code or the model's own summary, and read the patch before merging it.
- Never run a test file the model wrote on the host to see whether it passes.
- Leave `SANDBOX` unset. `SANDBOX=0` runs the client unconfined and exists for testing the harness. An unconfined run (`SANDBOX=0`, or `measure_overhead.sh`) drops `OPENCODE_PERMISSION`, `OPENCODE_CONFIG_CONTENT` and `OPENCODE_CONFIG_DIR`, but still reads your own OpenCode configuration. An unconfined start sets `OPENCODE_DISABLE_MODELS_FETCH=1` and `OPENCODE_DISABLE_AUTOUPDATE=1`, and the rendered profile sets `autoupdate` to false, so the client does not fetch a model catalogue or replace the pinned binary.
- Keep host `uv`, and every image you serve, current with the trust checks above.
- Keep keys, tokens and host-specific `.env` files out of commits.

## Reporting a problem

Open a private vulnerability report through the repository's Security tab on GitHub, naming the script or mount concerned and how you reproduced it. See [SECURITY.md](https://github.com/KanenasInGreece/a770-builder/blob/main/SECURITY.md).
