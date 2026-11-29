# Security

This page says what the sandbox gives the local model, what the harness does on your host, and what you must do yourself. The model writes code nobody has reviewed yet, on the same machine as your credentials and your live checkouts, so its boundary is a kernel one rather than an instruction in a prompt. Installing and configuring is on [running.html](running.html); the packages the sandbox needs are on [prerequisites.html](prerequisites.html).

## The sandbox

Builds and `verify` phases run inside `bubblewrap`, set up by [harness/sandbox_run.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/sandbox_run.sh). Before anything is mounted, the script judges the working tree by the harness's path policy: it refuses to run while `A770B_REFUSE` is empty, and refuses a tree that is, contains or lies inside a protected checkout, an agent home, `~/.config`, `~/.ssh`, the harness's own project or its logs, results, hidden tests and cache. It also refuses a missing tree or client configuration, or a missing `bwrap`, `socat`, `uv` or `setpriv`.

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

## After the model has finished

- The capture reads the seat with Git commands that ignore global and system configuration and switch off hooks, LFS filters, pagers, credential helpers, external diff programs and textconv. It executes nothing the model wrote.
- The host never follows a symlink the model left.
- The reset removes tracked, untracked and ignored changes, keeping only the harness's own brief copies.
- `verify` applies the patch to a clean seat and runs the tests in a fresh sandbox. A passing verdict covers those checks, not whether they cover the brief.

## The model server and its key

- Container servers publish their port on `127.0.0.1` only, and are given the builder card's two device nodes rather than all of `/dev/dri`.
- The llama.cpp, vLLM and managed Strata servers are started with an API key from `A770B_API_KEY_FILE`. The harness creates the file readable by you alone (mode `0600`).
- A build's client configuration carries the key, so the model inside a build can read it. For a server the harness manages, it opens only that server. Delete the file to rotate it; the next `serve` makes a new one.

## Image trust checks

Before a container server starts or a benchmark runs in its image, the harness refuses published images that are known to trust the compromised emSign ECC Root CA - G3 root, scans the image it is about to start in a container with no network, and starts the same image id it scanned. [compose/refresh-ca.Dockerfile](https://github.com/KanenasInGreece/a770-builder/blob/main/compose/refresh-ca.Dockerfile) builds a refreshed image. The harness also refuses to start when `uv` or `uvx` on `PATH` is older than 0.13.4.

## What the harness touches on the host

The harness runs as you, outside the sandbox.

- **Files.** It reads model files under `A770B_MODELS` and hidden tests under `A770B_HIDDEN_ROOT`, writes under `A770B_DATA` (results, logs, the rendered configuration, caches and qualification jobs), creates the API key file, and installs the pinned OpenCode under `A770B_OPENCODE_HOME` when needed. It resets the seat you name.
- **Processes.** It starts and stops its own server containers through `docker`, or the managed Strata process on the host, and creates transient user scopes and units through systemd.
- **System information.** It reads the kernel log for GPU resets, `nvtop` for VRAM, and where `nvtop` gives only a percentage, the `fdinfo` of processes you can read.
- **Network.** It talks to the model server, and downloads the pinned OpenCode release when none suitable is on `PATH`. `uv` and `uvx` fetch the Python packages the host-side tools need (benchmark client, tokenizer library, warmed cache), and a tokenizer is fetched when you name a Hugging Face id. `check-update` asks for the latest version only when you run it. `A770B_HEALTH_URL`, when set, is read once before a server starts; `A770B_FRAMEWORK_PORTS` names ports the server must never bind.

## What you must do yourself

- Set `A770B_REFUSE` to every live checkout on the machine. The guard knows only the trees you list.
- Keep the seat a standalone clone, never a linked worktree or a live checkout.
- Use one operator account. `docker` is root-equivalent; do not add a service user or a second account to it.
- Judge a run by its capture and `verify`, never by its exit code or the model's own summary, and read the patch before merging it.
- Never run a test file the model wrote on the host to see whether it passes.
- Leave `SANDBOX` unset. `SANDBOX=0` runs the client unconfined and exists for testing the harness.
- Keep host `uv`, and every image you serve, current with the trust checks above.
- Keep keys, tokens and host-specific `.env` files out of commits.

## Reporting a problem

Open a private vulnerability report through the repository's Security tab on GitHub, naming the script or mount concerned and how you reproduced it. See [SECURITY.md](https://github.com/KanenasInGreece/a770-builder/blob/main/SECURITY.md).
