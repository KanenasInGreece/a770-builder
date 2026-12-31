<!-- local-build:begin -->
## Local builder seat — `/local-build`
A local model on this host's Intel Arc GPU handles bounded coding edits, tests from specs, and large file reads.
It also stands in during online rate limits and qualifies models unattended.
Load `local-build` from your skill directory before calling `local-build.sh`.
Check state first with `local-build.sh status --repo <repo> --json`, `local-build.sh models`, `local-build.sh menu`, and `local-build.sh report`.
<!-- local-build:installed:begin -->
<!-- local-build:installed:end -->
Delegate: `serve <profile>` (on an idle card), then `run [<seat>] <brief.md> --profile <profile> [--spec <spec.json>]` and `verify <label> [<seat>]`.
Prepare packs with `strata-prep --raw-dir <dir> --plan` and qualify with `qualify start --engine <llama|llama.cpp|vllm|sglang|strata> --model <name> --dry-run`.
Hard rules:
- Use a dedicated, disposable standalone Git clone for the seat — never the user's working checkout or a linked worktree; every `run`, `verify`, and `reset` deletes uncommitted and ignored files there.
- Keep the VRAM cap and ubatch that `builder.env` sets; never raise them by hand, and ask the user before changing them.
- Leave `A770B_SWITCH` and `A770B_SEAT_PROFILE` unset in the calling environment.
- Use speculative decoding only as qualified per model artifact, engine build, backend, and card.
- Judge each result by `<data>/results/<label>.task.md` and `verify <label>` (where `<data>` is `data` from `status --json`), never by an exit code.
- Redirect `opencode run < /dev/null` on non-TTY shells (OpenCode 1.19.6 is required and never auto-downloaded by a run).
- End a run with `local-build.sh stop-run`, never by process name.
- Ask the user first for downloads, builds, removals, replacing a loaded model (with or without `--replace`), `qualify start`, limit or config edits, `A770B_SWITCH` or `A770B_SEAT_PROFILE` changes, override flags, and applying patches.
<!-- local-build:end -->