# First-time setup and removal

For an agent configuring `local-build` on an unconfigured host, or removing what `setup` wrote. Run every command as `bash <skill-dir>/scripts/local-build.sh <command>`.

## Setup order

1. **Check the host:** run `local-build.sh doctor`. `doctor` prints `MISSING` lines and exits `1` (`host not configured`) for ordinary gaps too (such as an uncloned seat or a busy card), so a `MISSING` line alone does not mean the host is unconfigured—fix it by following the line itself rather than running setup. Run setup only when the user asks for it or when the host was never set up (`models` prints `card: (not set)`, `status` prints `no builder card set (A770B_CARD)`, or a command stops with `project not found`). Missing weights alone are `info` and exit `0`. If `doctor` or `setup` reports missing OS packages, print those install commands for the user to run; never install packages with `sudo` (an agent does not escalate host privileges). For `uv` (`0.13.4` or newer) and host prerequisites, point to `<project>/docs/src/prerequisites.md`.
2. **Print the setup plan:** run `local-build.sh setup` (same as `local-build.sh setup --plan`). It is read-only, writes nothing, and exits `0` even when tools or cards are missing. Because `setup` does not source `harness/env.sh`, it works before `uv` or `builder.env` exists.
3. **Show the plan and get a yes:** present the printed plan to the user, highlighting downloads, builds and sizes—engines have no default and show catalog estimates or `size: not known`, OpenCode `1.19.6` shows `size: not known`, and warming the `uv` cache fetches `pytest` and `pytest-asyncio`. Ask the user to confirm and choose flags: `--engines <a,b>`, `--models DIR[:DIR...]`, `--store DIR[:DIR...]`, `--download-dir DIR`, `--refuse PATH[:PATH...]`, `--seat-repo DIR`.
4. **Apply the plan:** after a yes, run `local-build.sh setup --apply --yes` with the user's flags (`--apply` without `--yes` only prints the plan and exits `2`; preflight refusals exit `2` before any write; a step failure exits `1`). Have the user finish any `remaining:` manual items printed at the end—measure `A770B_VRAM_CAP_GIB` with `nvtop -s`, set `A770B_REFUSE` if unset, and clone a standalone seat repo if absent.
5. **If setup could not choose the card:** run `local-build.sh models`. If it still prints `card: (not set)`, setup could not pick a builder card and deferred card-dependent files (such as `compose/*.env` and `$A770B_DATA/dri-by-path`). Ask the user which card is the builder (the setup plan lists the matched rows with their PCI ids and BDF addresses), then edit `builder.env` (or the per-mode `builder.<mode>.env` if a `remaining:` line names it):
   - Set `A770B_CARD` as the `remaining:` line directs (for example `a770` or `b70` from `config/cards.json`; add `A770B_CARD_ROLE=builder` for a card filed under another role such as `b580`; for an unknown PCI id, follow the printed `python3 harness/cards.py propose ...` command and add the card in `${XDG_CONFIG_HOME:-~/.config}/a770-builder/cards.local.json`).
   - Set `A770B_CARD_MODE` to `display` (default, a card that also drives a display) or `inference` (a card that draws nothing else); it selects `config/registry/<card>.<mode>.json`.
   - Measure `A770B_VRAM_CAP_GIB` on the card with `nvtop -s` (on a display card, while something such as a video is drawing it: add up every process on the card that is not the server, and subtract that share, an allowance for growth during prefill, and a reserve from the total; never raise it without a fresh measurement) and set it in `builder.env` (see `config/builder.env.example`).
   - Re-run `local-build.sh setup --apply --yes` with the same flags so the files that depend on the card are written, then run `local-build.sh models` and confirm it now names the card before going on.
6. **Get a model and verify:** run `local-build.sh models`. For a `downloadable` profile, run `local-build.sh fetch <profile>` (read-only plan, exits `2`), show size, licence and destination, and run `local-build.sh fetch <profile> --yes` only after a yes. For `in storage`, run `local-build.sh swap in <profile>` (local copy, no download). Then run `local-build.sh check <profile>` to verify the engine build and `local-build.sh doctor` to confirm the host passes.

## What setup writes and never does

- **Writes:**
  - Creates or appends missing keys to `${XDG_CONFIG_HOME:-~/.config}/a770-builder/builder.env` (`A770B_PROJECT`, `A770B_CARD` when one discrete Arc builder card matches, `A770B_SWITCH=ask` on a new install only, and passed path flags; backs up an existing file first).
  - Creates missing `compose/*.env` files for chosen container engines (with host DRM nodes, group ids and commented-out image vars), plus `$A770B_DATA/dri-by-path` for a setup-managed `compose/vllm.env`.
  - Runs `local-build.sh engine build <recipe> --yes` for chosen supported engines not already in `engines.lock.json`.
  - Installs OpenCode `1.19.6` via `local-build.sh setup-opencode --yes` when no OpenCode 1 binary is selected.
  - Warms `A770B_UV_CACHE` with `bash harness/warm_cache.sh`.
  - Records every created resource in `$A770B_DATA/setup-manifest.json`.
- **Never does:** never runs `sudo` or installs OS packages; never starts a server; never downloads model weights; never overwrites existing settings; never writes `A770B_VRAM_CAP_GIB` (must be measured on the card); never writes `A770B_SWITCH=ask` on an upgraded host; never picks a default engine.

## Removing setup

1. Run `local-build.sh uninstall`. Without `--yes`, it reads `$A770B_DATA/setup-manifest.json`, prints the plan (`would remove:` and `kept:`), changes nothing, and exits `2` (or exits `0` with `nothing setup recorded` if no manifest exists).
2. Show the plan to the user. Run `local-build.sh uninstall --yes` only after a yes. It refuses (exit `2`) while a server of this seat is running (`local-build.sh stop` first) or a run holds the lock (`local-build.sh stop-run` or wait).
- **Removes:** recorded files whose contents still match what setup wrote, matching appended lines in `builder.env` or `builder.<mode>.env`, matching recorded symlinks, recorded directories that are empty once deeper removals finish, and setup-created `uv` cache or OpenCode directories strictly inside `$A770B_DATA` (symlinks are never followed).
- **Keeps:** edited files, backups, engines, container images, `engines.lock.*` sidecars while any engine is recorded, model weights and model directories, non-empty directories, and cache or OpenCode directories outside `$A770B_DATA`. The manifest stays while any setup-created item is kept.
