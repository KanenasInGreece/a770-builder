# `local-build.sh` Command Reference

Run every command as `bash <skill-dir>/scripts/local-build.sh <command>`.
Each `<profile>` argument is explicit. Pass `<profile>` to `serve`, `bench`, and `check`, and pass `--profile <profile>` (or `"profile"` in `--spec`) to `run`.

## Commands

| Command | What it does |
|---|---|
| `doctor` | Checks host tools, card, compose envelopes, registry, and seat. Host gaps exit `1`; missing weights report `info` and exit `0`. |
| `status [--repo <dir>] [--json]` | Prints server state, `/health`, VRAM against cap, locks, active run, seat HEAD, and branch. `--repo` compares seat HEAD to `<dir>`. `--json` emits one structured JSON object. |
| `report [--json]` | Groups usable engines, runnable profiles, missing weights, and unprofiled weights. Starts and writes nothing. |
| `menu` | Lists eligible profiles as JSON with `needs` and `state`. Creates nothing. |
| `models [--json]` | Lists every profile's `state`, `reasons`, `store:`, window, and 8k speed. Run before `profiles`. |
| `profiles [--name <profile>]` | Prints one registry row with `use_for` and warnings. Pass `--name` to keep output short. |
| `setup [--plan \| --apply --yes] [--engines a,b] [--models DIR[:DIR...]] [--store DIR[:DIR...]] [--download-dir DIR] [--refuse PATH[:PATH...]] [--seat-repo DIR] [--json]` | `setup` and `--plan` print a read-only plan (`0`). `--apply --yes` writes config, writes `compose/*.env` for chosen container engines (`llama-vulkan`, `llama-sycl`, `vllm`, `vllm-exl3`, `sglang`), builds chosen engines, installs OpenCode 1.19.6 when needed, and warms the `uv` cache. |
| `uninstall [--yes]` | Prints recorded setup items to remove or keep (`2`, or `0` if empty). `--yes` removes matching setup-owned items. |
| `run [<seat>] <brief.md> --profile <profile> [--spec <spec.json>] [--timeout <s>] [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` | Starts or reuses the profile server, runs OpenCode inside bubblewrap, writes the capture and patch, and resets the seat. Checks the seat lock once the profile is known. |
| `run ... --base-url http://127.0.0.1:<port>/v1 --served-model-name <id> [--engine strata]` | Runs against an externally managed server. Starts and stops nothing. Pass `--profile`. |
| `verify <label_or_patch> [<seat>] [--test "<cmd>"] [--timeout <s>]` | Applies the patch to a clean seat and runs tests inside a fresh sandbox with no model server. |
| `serve <profile> [--accept-build] [--override-check] [--override-lock] [--replace] [--measure]` | Starts or switches to `<profile>`. Under `A770B_SWITCH=ask`, pass `--replace` to switch models. A differing build passes after `check`, `--accept-build`, or `--override-check`. |
| `stop` | Stops the managed server or waiting start safely. |
| `bench <profile> [--pp <sizes>] [--override-lock] [--replace] [--dry-run]` | Serves `<profile>` and measures speed with `llama-benchy`. `--dry-run` prints the command line. |
| `use [<profile> \| --clear]` | Shows, sets, or clears the seat lock and prints its source. |
| `stop-run` | Ends the active run safely by its recorded PID. |
| `reset [<seat>]` | Clears uncommitted and ignored files in `<seat>`. |
| `qualify start\|status\|wait\|result\|export\|stop\|list` | Runs detached model qualification jobs. See [qualify.md](qualify.md). |
| `strata-prep --raw-dir <dir> [--out-dir <dir>] [--config-out <path.strata.json>] [--candidate-out <path.json>] [--ctx <int>] [--kv <type>] [--vram-reserve-mib <int>] [--plan \| --yes]` | Previews (`--plan`, exit `0`) or runs (`--yes`) Strata pack preparation and writes `.strata.json` plus optional candidate manifest. See [qualify.md](qualify.md). |
| `engine list [--json]` | Lists catalog recipes and recorded builds in `engines.lock.json`. |
| `engine build <recipe> [--build tested\|latest\|<id>] [--yes] [--plan] [--sycl-target <t>]` | Prints a build plan (`--plan`, exit `0`; omitted `--yes`, exit `2`) or pulls/builds `<recipe>` (`--yes`). Llama.cpp defaults to `latest`; other recipes default to `tested`. Run `setup --apply --yes --engines <recipe>` after a container build to update `compose/*.env`. |
| `engine update <recipe> [--yes] [--plan] [--sycl-target <t>]` | Prints an update plan or updates `<recipe>` to the latest catalog revision. |
| `check <profile> [--accept-build]` | Runs load, tool call, sandboxed edit, depth probe, and 8k speed check, then records pass or fail in `engines.lock.json`. |
| `fetch <profile> [--yes]` | Prints download size, licence, and destination (`2`). Downloads after `--yes`. |
| `setup-opencode [--yes]` | Prints the pinned OpenCode 1.19.6 archive, URL, and target (`2`). Installs after `--yes`. |
| `swap in <profile\|name>` | Copies weights from storage (`A770B_MODEL_STORE`) into the first working directory when room fits. |
| `swap out <name> --yes` | Removes the working copy after confirming storage holds a matching copy. |
| `version` (or `--version`) | Prints skill release, project checkout version, and kit version. |
| `check-update` | Queries GitHub once for a newer release and prints update instructions. |

Long-running commands (`fetch --yes`, `swap in`, `check`, `serve` of a large model, `engine build --yes`, `setup --apply --yes`) take minutes. Run them in the background and wait for completion.

## State to Next Command

Choose a row whose `state` is `ready`, and follow the `Next:` line from `models`. `menu` reports top-level `state` as `ready` (server loaded) or `cold` (idle); check each row's own `state` field.

| Row `state` | Next step |
|---|---|
| `ready` | Run `serve <profile>` or `run <brief.md> --profile <profile>` (ask first before replacing another loaded model). |
| `in storage` | Run `swap in <profile>` when local disk has room. |
| `downloadable` | Check the `store:` line in `models`. If `store: (not set)` and weights may live in storage, ask before setting `A770B_MODEL_STORE`. Otherwise run `fetch <profile>` (plan), then `fetch <profile> --yes` after a yes. |
| `needs engine` | Run `engine build <recipe> --plan`, then offer `--yes`, updating the pin named in `Next:`, or choosing another `ready` profile. |
| `needs check` | Follow `Next:` (`check <profile>`, or after a failed check the tested build or `serve <profile> --override-check`). |
| `does not fit` | Stop and report the memory mismatch to the user. Choose a smaller profile or quantization. |
| `not eligible` | Read `reasons` for the failed gate and pick an eligible row. |
| `qualify only` | Run `qualify start` after a yes (see [qualify.md](qualify.md)). |
| empty `menu` | Read `note` in the JSON output and report the gap to the user. |

Rough token estimate: ~4 characters per token for English prose, fewer for code. Keep prompts within the row's `useful_ctx`.

## Approvals

### Act Immediately

- Read-only inspection: `models`, `menu`, `report`, `status`, `status --repo <dir> --json`, `doctor`, `profiles --name <profile>`, `fetch` (plan), `engine build <recipe> --plan`, `strata-prep --plan`, `setup` / `setup --plan`, `uninstall` (plan), `qualify status`, `qualify list`, `qualify result`.
- `run` against the currently loaded profile when the seat lock allows it.
- `serve <profile>` for a `ready` row when the card is idle (`menu` top-level `state` is `cold`).
- `swap in <profile>` to copy local storage weights into the working directory.

### Ask the User First

- Downloads, clones, pulls, builds, or installs: `fetch --yes`, `engine build --yes`, `engine update --yes`, `setup-opencode --yes`, `setup --apply --yes`, `strata-prep --yes`, cloning the project or seat repo.
- Removals: `uninstall --yes`, `swap out <name> --yes`.
- Model replacement: replacing a loaded model (with or without `--replace`, since unset `A770B_SWITCH` allows replacement).
- Long GPU runs: `qualify start`.
- Config or limit changes: `A770B_VRAM_CAP_GIB`, ubatch, `builder.env`, compose `.env` files, `use`, `A770B_SWITCH`, `A770B_SEAT_PROFILE`, `--override-lock`, `--override-check`, `--accept-build`.
- Patch application: show the captured patch and ask before running `git -C <repo> apply <patch>`.
