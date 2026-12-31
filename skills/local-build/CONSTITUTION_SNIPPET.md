<!-- local-build:begin -->
## Local builder seat — `/local-build`
A local model on this host's Intel Arc GPU handles bounded coding edits, test suites from specs, and large file reads.
It also stands in during online rate limits and qualifies local models unattended.
Load `local-build` from your skill directory before you call `local-build.sh`.
Check state first with `local-build.sh status --repo <repo> --json`, `local-build.sh models`, `local-build.sh menu`, and `local-build.sh report`.
<!-- local-build:installed:begin -->
<!-- local-build:installed:end -->
Delegate with a warm server: `serve <profile>`, then `run [<seat>] <brief.md> --profile <profile> [--spec <spec.json>]` and `verify <label>`.
Prepare packs with `strata-prep --raw-dir <dir> --plan` and qualify with `qualify start --engine <llama|llama.cpp|vllm|sglang|strata> --model <name> --dry-run`.
Judge each result by `$A770B_DATA/results/<label>.task.md` and `verify <label>`.
Use a standalone Git clone for the seat, keep `builder.env` limits and `A770B_SWITCH` / `A770B_SEAT_PROFILE` unset in the calling environment, redirect `opencode run < /dev/null` on non-TTY shells, and stop runs with `local-build.sh stop-run`.
<!-- local-build:end -->