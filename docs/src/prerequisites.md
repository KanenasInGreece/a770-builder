# Operating-system prerequisites

Everything on this page is an operating-system package or host setting that you install and configure yourself. **The `local-build` skill and this repository do not ship, install or manage them.** A run does not download OpenCode. `local-build.sh setup-opencode --yes` installs the pinned release; `local-build.sh engine build` downloads engines when you pass `--yes` ([security.html](security.html#engine-builds)). `local-build.sh fetch <profile> --yes` downloads that profile's weights. See [Tools that do not come from the distribution](#tools-that-do-not-come-from-the-distribution). Python packages, such as the benchmark client, are fetched by `uv`.

This is an overview of what must be present to run the skill or the kit. Installing and configuring the skill itself is on [running.html](running.html); the packaged coding suite is on [kit-tests.html](kit-tests.html); measuring a model is on [profiling.html](profiling.html).

## Reference systems

The package names below were seen on two reference systems:

- **Fedora 44**, kernel 7.3.6, SELinux enforcing, Intel `xe` driver. Docker came from the Fedora repositories.
- **Ubuntu 26.04**, kernel 7.0.0, Intel `xe` driver, with `kernel.apparmor_restrict_unprivileged_userns=1`. Docker came from Docker's own apt repository, and an Intel graphics PPA (`ppa:kobuk-team/intel-graphics-testing`) was enabled.

A version given here is the one **seen on the reference system**. It is not a minimum. The only version requirements stated as such are the ones the code enforces: `uv` (0.13.4 or newer), OpenCode, and, when a Strata install falls back from `uv` to pip, pip 26.2.2 or newer if that pip vendors its own certificate bundle. A pre-release of 26.2.2, such as 26.2.2rc1, is older than 26.2.2.

## Run delegated work with the skill

You need this section, the [GPU driver](#intel-gpu-driver-and-user-space), [Docker](#docker-and-compose) and the [user and host settings](#users-and-host-settings).

| Need | Why | Fedora 44 package (seen) | Ubuntu 26.04 package (seen) |
|---|---|---|---|
| `python3` | The registry, the client configuration and the run capture are Python; nothing works without it. | `python3` 3.14.10 | `python3` 3.14.3 |
| `git` | The seat is a Git clone, and reset and capture read it with Git. A source image build also needs it: `engine build` of a pinned commit, and the `vllm-exl3` and `sglang` recipes. | `git-core` 2.56.1 | `git` 2.53.0 |
| `curl` | Probes and benchmarks the server. `setup-opencode --yes` uses it to download the pinned OpenCode. | `curl` 8.18.0 | `curl` 8.18.0 |
| `bwrap` | Is the sandbox; `run` and `verify` refuse without it. | `bubblewrap` 0.12.0 | `bubblewrap` 0.11.1 |
| `socat` | Bridges the sandbox, which has no network, to the model server. | `socat` 1.8.1.3 | `socat` 1.8.1.1 |
| `flock` | Takes the card and seat locks that keep two runs apart. | `util-linux-core` 2.41.6 | `util-linux` 2.41.3 |
| `setpriv` | Ends the sandbox and its bridge when their parent dies; the sandbox refuses to start without it. `doctor` does not check it. | `util-linux` | `util-linux` 2.41.3 |
| `timeout`, `sort` | Bound host calls and compare the `uv` version. | `coreutils` 9.10 | preinstalled (`rust-coreutils` 0.10.0 seen) |
| `nvtop` | Reads the card's VRAM for the start gate and the cap; a server start is refused without readings (see [the nvtop limit](#nvtop-and-cards-without-memory-readings)). | `nvtop` 3.4.0 | `nvtop` 3.2.0 |
| `lspci` | You use it to find the card's PCI id for `A770B_VK_DEVICE_SELECT`; no start script runs it. | `pciutils` 3.15.0 | `pciutils` 3.14.0 |
| `journalctl`, `systemd-run`, `systemctl` (optional) | Count GPU resets in the kernel log and track sandbox out-of-memory kills; without a user manager the sandbox warns and runs without that tracking. | `systemd` 259.10 | `systemd` 259.9 |

The scripts also call `ps` (to verify a run before stopping it), `pgrep` (to notice a `llama-server` running outside the harness; without it that check finds nothing), `awk` (to read free host memory) and `ss` (to find the process behind a port). They are normally part of the base system. Check with `command -v ps pgrep awk ss`.

Install the distribution packages:

```bash
# Fedora 44
sudo dnf install git-core curl python3 bubblewrap socat util-linux util-linux-core coreutils nvtop pciutils

# Ubuntu 26.04
sudo apt install git curl python3 bubblewrap socat util-linux nvtop pciutils
```

### Tools that do not come from the distribution

- **`uv`, 0.13.4 or newer** (0.13.5 seen on both reference systems). The sandboxed tests run through it offline, and benchmarks use its `uvx`. The harness refuses to start with an older `uv` or `uvx`, whose certificate bundle trusts a compromised root. Follow the [uv installation page](https://docs.astral.sh/uv/getting-started/installation/).
- **OpenCode 1**, the coding client that runs inside the sandbox; 1.19.6 is the qualified release (1.19.6 seen on the Fedora system, 1.19.4 on the Ubuntu one). The harness requires a 1.x binary whose `run --help` lists `--dir`. An empty `A770B_OPENCODE_BIN` uses `PATH`, then the harness install. When neither is OpenCode 1, a run fails offline and names `local-build.sh setup-opencode --yes`. That command installs the pinned 1.19.6 archive on x86_64 and aarch64, and only with `--yes`. `A770B_OPENCODE_FETCH` does not install anything. To install it yourself, see the [OpenCode documentation](https://opencode.ai/docs/).

After installing `uv`, fill the offline cache once with `bash harness/warm_cache.sh`; the sandbox has no network, so its tests fail on a package that is not cached.

## Run the kit suite

In addition to the packages above, the kit's graders build and test code inside the sandbox. The sandbox sees system directories only (`/usr`, `/usr/local/bin`), so a compiler or Node installed under your home directory is invisible to it.

| Need | Why | Fedora 44 package (seen) | Ubuntu 26.04 package (seen) |
|---|---|---|---|
| `node`, system-wide | Grades the JavaScript front-end stage and the JavaScript reference exercise. | see below | `nodejs` 22.22.1 |
| `cmake` (with `ctest`) | Builds the C++ reference exercise; the kit self-test looks for both commands. | `cmake` 4.3.0 | `cmake` 4.2.3 |
| `make` | Builds the C++ optimisation stage. | `make` 4.4.1 | `make` 4.4.1 |
| `g++` | Compiles the C++ stage and exercise. | `gcc-c++` 16.2.1 | `g++` 15.2.0 |
| `rg` (recommended) | The sandboxed model is allowed to search with it; without it those commands fail. | `ripgrep` 15.2.0 | `ripgrep` 15.1.0 |

```bash
# Fedora 44
sudo dnf install cmake make gcc-c++ ripgrep

# Ubuntu 26.04
sudo apt install nodejs cmake make g++ ripgrep
```

**Node on Fedora.** The Node used day to day on the Fedora reference system came from a version manager (24.15.0), which the sandbox cannot see. Install a system-wide Node from the Fedora repositories or from the [Node.js download page](https://nodejs.org/en/download), and check that `/usr/bin/node --version` or `/usr/local/bin/node --version` answers. No Node version is enforced.

## Qualify a model

`local-build.sh qualify` needs everything for the skill, the kit and the engine you are measuring, plus:

- **`uvx` and network access on the host**: the speed rung runs `llama-benchy` through `uvx`, which fetches the package; without it that measurement fails.
- **`systemd-run` and `systemctl --user`**: the job runs as a systemd user unit so that it continues after the caller exits. Where the user manager is not reachable it runs as a detached process (`setsid`, `nohup`) instead.
- **User lingering**: systemd stops a user's manager, and the units under it, when the user's last session ends unless lingering is enabled. A long job started over SSH or from a session you log out of would then be stopped. `doctor` and `qualify` do not check this setting. Both reference systems had it enabled.

```bash
loginctl show-user "$USER" -p Linger     # Linger=yes is what you want
loginctl enable-linger "$USER"
```

## Inference engines

### llama.cpp, vLLM and SGLang containers

Every managed llama.cpp, vLLM and SGLang server runs in a container. The image carries the engine and its Vulkan or oneAPI / Level Zero user-space, so the host needs the [kernel driver and firmware](#intel-gpu-driver-and-user-space), [Docker with compose](#docker-and-compose) and the device groups. Images are pulled or built separately; see [running.html](running.html). The SGLang envelope in `compose/b70-sglang.yaml` also asks for CPUs 8-23, a 40 GB memory limit and 8 GB of shared memory; adjust it if your host cannot provide them.

### Managed Strata on the host

Strata runs directly on the host, so the host's user-space is what it uses.

| Need | Why | Fedora 44 package (seen) | Ubuntu 26.04 package (seen) |
|---|---|---|---|
| Level Zero loader | The harness loads `libze_loader.so.1` to check that the selector picks the configured card; start fails without it. | `oneapi-level-zero` 1.33.1 | `libze1` 1.34.0 (PPA) |
| Level Zero GPU driver | Lets the loader see the card; start requires exactly one Level Zero GPU driver. | `intel-level-zero` 26.35.39758.21 | `libze-intel-gpu1` 26.44.40734.10 (PPA) |
| Compute runtime, graphics compiler, memory library | Compile and run the engine's GPU kernels. Which of these your engine build links against is that build's requirement. | `intel-compute-runtime` 26.35.39758.21, `intel-igc` 2.41.16, `intel-gmmlib` 22.10.2 | `libigc2` 2.43.10 |
| OpenCL driver | Part of Intel's compute user-space; no harness script calls it. Install it if your engine build asks for it. | `intel-opencl` 26.35.39758.21 | `intel-opencl-icd` 26.44.40734.10 (PPA) |
| `git` | The harness checks that the Strata source is a clean checkout of the pinned revision. | `git-core` | `git` |
| `nvtop` | Start requires exactly one matching card in `nvtop -s`, even with `A770B_ALLOW_NO_NVTOP=1`. | `nvtop` | `nvtop` |

The Level Zero packages above stay host packages. `local-build.sh engine build strata` can clone the pinned terminal, check the engine archive and binary, and create the virtualenv under `A770B_DATA` ([running.html](running.html#engine-recipes)). That step runs `python3 -m venv` with the harness's own Python. On Debian and Ubuntu the `venv` module is the `python3-venv` package. That package was not checked on a host. You can still point `A770B_STRATA_ROOT`, `A770B_STRATA_PYTHON` and `A770B_STRATA_ENGINE_SHA256` at a checkout you prepared. One build of that recipe from public sources is recorded on [running.html](running.html#engine-recipes). The prepared config is still yours; the [Strata Intel Arc guide](https://github.com/Niko1221/Strata/blob/4560d03793482ef367294cfbd86a4df8d5679e72/docs/INTEL_ARC.md) is the upstream note for it.

## Intel GPU driver and user-space

**Kernel driver and firmware.** The card is driven by the kernel's `xe` or `i915` module (`xe` on both reference systems); without a driver there is no `/dev/dri/renderD*` node for any engine to open. The firmware packages supply what the driver loads onto the card.

| Need | Fedora 44 package (seen) | Ubuntu 26.04 package (seen) |
|---|---|---|
| GPU firmware | `intel-gpu-firmware`, `linux-firmware` (20261124) | `linux-firmware-intel-graphics` (20260319) |

Check the driver in use with `lspci -nnk | grep -A3 -i -E 'vga|display'` and the device nodes with `ls -l /dev/dri/ /dev/dri/by-path/`.

**User-space.** Containers carry their own. On the host, the Level Zero and compute packages in the [Strata table](#managed-strata-on-the-host) are needed for managed Strata. Nothing in the harness uses the host's Vulkan: the managed llama.cpp Vulkan server uses the copy inside its image. The Vulkan loader and Mesa driver are optional, for Vulkan programs you run on the host yourself.

| Need | Why | Fedora 44 package (seen) | Ubuntu 26.04 package (seen) |
|---|---|---|---|
| Vulkan loader (optional) | Lets a host program find a Vulkan driver. | `vulkan-loader` 1.4.341.0 | `libvulkan1` 1.4.341.0 |
| Mesa Vulkan driver (optional) | Is the Intel Vulkan driver such a program uses. | `mesa-vulkan-drivers` 26.2.7 | `mesa-vulkan-drivers` 26.0.8 |
| `clinfo` (optional) | Shows whether OpenCL sees the card, for troubleshooting. | `clinfo` | `clinfo` |

```bash
# Fedora 44
sudo dnf install intel-gpu-firmware linux-firmware
# optional: Vulkan on the host
sudo dnf install vulkan-loader mesa-vulkan-drivers
# managed Strata
sudo dnf install oneapi-level-zero intel-level-zero intel-compute-runtime intel-igc intel-gmmlib intel-opencl

# Ubuntu 26.04
sudo apt install linux-firmware-intel-graphics
# optional: Vulkan on the host
sudo apt install libvulkan1 mesa-vulkan-drivers
# managed Strata
sudo apt install libze1 libze-intel-gpu1 libigc2 intel-opencl-icd
```

The Ubuntu versions marked PPA came from the Intel graphics PPA named under [Reference systems](#reference-systems). Whether the Ubuntu archive alone provides a working set of these has not been checked.

## Docker and compose

The harness starts, inspects and stops every container server with `docker` and `docker compose`; without them no managed container server can start. The sandbox itself never gets the Docker socket.

| Need | Why | Fedora 44 package (seen) | Ubuntu 26.04 package (seen) |
|---|---|---|---|
| Daemon | Runs the server containers. | `moby-engine` 29.9.3 | `docker-ce` 29.10.1 (Docker's repository) |
| `docker` command | Is what the scripts call. | `docker-cli` 29.9.3 | `docker-ce-cli` 29.10.1 (Docker's repository) |
| Compose plugin | Reads the files in `compose/`; `doctor` reports it missing. | `docker-compose` 5.7.1 | `docker-compose-plugin` 5.8.1 (Docker's repository) |

```bash
# Fedora 44 (Fedora repositories)
sudo dnf install moby-engine docker-cli docker-compose

# Ubuntu 26.04: first add Docker's apt repository, then
sudo apt install docker-ce docker-ce-cli docker-compose-plugin

sudo systemctl enable --now docker
```

For Docker's repository, follow [Install Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu/).

## Users and host settings

### User groups

| Group | Why |
|---|---|
| `docker` | Lets the scripts call Docker without root; without it they cannot start a server. |
| `render` | Opens `/dev/dri/renderD*`; the containers are also given this group's id to reach the card. |
| `video` | Opens `/dev/dri/card*`; the containers are given this group's id too. |

```bash
sudo usermod -aG docker,render,video "$USER"   # then log out and in again
id -nG
getent group render video                      # the ids that go in the compose .env file
```

`docker` is root-equivalent. Read [security.html](security.html) before adding an account, and use one operator account only.

### Reading the kernel log

GPU reset checks run `journalctl -k` as your user and treat unreadable output as no resets. Run `journalctl -k -n 5`: if it prints no kernel lines, give your account permission to read the system journal (the command's own message names the groups).

### Unprivileged user namespaces (Ubuntu)

`bwrap` creates user and network namespaces without root. Ubuntu restricts this through AppArmor; the reference system had the restriction on and the `bwrap-userns-restrict` profile present in `/etc/apparmor.d`. `doctor` only checks that `bwrap` is on `PATH`, so test that it works:

```bash
sysctl kernel.apparmor_restrict_unprivileged_userns
bwrap --ro-bind / / --proc /proc --dev /dev --unshare-pid --unshare-net true && echo "bwrap works"
```

If the second command succeeds, nothing needs changing. If it fails with a permission error, check that your distribution's AppArmor profile for `bwrap` is installed and loaded (`sudo aa-status`).

### SELinux (Fedora)

The reference system ran with SELinux enforcing. The llama.cpp and vLLM compose files mount the models and the API key with the `z` option, which relabels those host files so that a container may read them. A model directory on a local disk, including a storage directory that is the one being served, is relabelled that way. nfs, nfs4, cifs, smb3, 9p and fuse omit `z`, and so does a directory that has one of those mounts inside it. An explicit file outside the configured directories is mounted as that file, with `z` when the filesystem can relabel it. A directory that is the home directory, that contains the home directory, or that has another filesystem mounted inside it, is mounted without `z`. The SGLang file turns label separation off for its container instead. If a container is denied access to a mounted file, check the mode with `getenforce` and look for the denial in `journalctl -k` or the audit log.

## nvtop and cards without memory readings

The harness needs `nvtop -s` to list your card. Run it and look for numbers in `mem_total`, `mem_used` and `mem_free`, or at least a percentage in `mem_util`: where `nvtop` reports only a percentage, the harness reads the memory another way, described with its conditions on [running.html](running.html#vram-readings). If neither gives a reading there is nothing to enforce the VRAM cap with: a server start is refused, and `doctor` can report `MISSING mode: VRAM reading unavailable`.

`A770B_ALLOW_NO_NVTOP=1` starts a container server without readings and **leaves the VRAM cap unenforced**. Use it only on a card that draws no desktop. Managed Strata still requires `nvtop` to match exactly one card.

## Verify

From the checkout, after configuring the skill as on [running.html](running.html#install):

```bash
bash skills/local-build/scripts/local-build.sh doctor
bash harness/warm_cache.sh
bash tests/kit_selftest.sh
```

- `doctor` prints one `ok`, `WARN`, `MISSING` or `info` line per check. A host gap exits `1` and says `host not configured`. A profile whose weights are not downloaded is an `info` line and does not fail the command. It does not check `setpriv`, the kit's compilers and Node, whether `bwrap` can create namespaces, lingering or kernel-log access.
- The kit self-test runs the kit's graders inside the real sandbox, without a model server. It checks the toolchain (`node`, `cmake`, `make`, `g++`, `ctest`) and the graders. A line starting `skip:` means it did not run, even though it exits `0`.
