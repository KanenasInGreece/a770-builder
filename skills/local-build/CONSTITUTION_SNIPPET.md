<!-- local-build:begin -->
## Local builder seat — `/local-build`
A LOCAL model on this machine's Intel Arc card does bounded, well-specified work you choose to delegate (a small change to named
files, tests from a specification, the read of a file your window cannot hold) and stands in when the online seats are
down or rate-limited. The same skill profiles models and reports what the card can run. Load the `local-build` skill from
YOUR OWN skill directory before using it. `local-build.sh models` shows what is ready, in storage, or missing an
engine on this host. `local-build.sh menu` gives the eligible JSON list. `local-build.sh report` groups usable
engines and weights.
<!-- local-build:installed:begin -->
<!-- local-build:installed:end -->
Delegate: `bash <your-skill-dir>/local-build/scripts/local-build.sh run [<seat>] <brief.md> [--profile <name>] [--spec <spec.json>]`
(the profile comes from `--profile` or `"profile"` in the spec).
Profile unattended: `bash <your-skill-dir>/local-build/scripts/local-build.sh qualify start --engine <llama|llama.cpp|vllm|sglang|strata> --model <name>`,
then `qualify result <job>` and `qualify export <job>`.
Judge a delegated result by the capture (`$A770B_DATA/results/<label>.task.md`, by default under `~/local-ai`) and by
`verify <label>`, never by an exit code. A run is never failed for taking long; a time limit exists only if the caller sets one.
Hard rules: a STANDALONE CLONE only, never a live checkout or a linked worktree · the VRAM cap and ubatch are the card
mode's (`A770B_CARD_MODE`), never raised by hand · speculative decoding only as qualified per model artifact, engine
build, backend and card · every `opencode run` from a non-TTY shell takes `< /dev/null` and uses OpenCode 1.19.6 (a run
never downloads it; a missing OpenCode 1 fails offline and names `local-build.sh setup-opencode --yes`) · end a run with
`local-build.sh stop-run`, never by process name.
<!-- local-build:end -->
