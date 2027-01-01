# a770-builder

`a770-builder` turns a local Intel Arc GPU into a sandboxed coding seat for AI agents.
It also provides a profiling kit to measure local models and inference engines.

The project supports Intel Arc GPUs across card generations, whether a card draws a display or runs headless.
The name honors the Arc A770 card that started the project.
Its goal is to ship repeatable, measured profiles for each card and card mode.

This tool fits developers who run coding agents on a Linux workstation with one host operator.
Online models can fail, hit rate limits, or spend quota on bounded tasks.
Bounded tasks include editing named files, writing tests from a spec, and reading large files.
A local GPU helps when measurements show real fit, speed, and coding quality on that card.

This repository is part of a coding toolchain, not a chat interface or container distribution.
For a standalone server stack, consider [`intel-b70-ai-toolboxes`](https://github.com/kyuz0/intel-b70-ai-toolboxes).
`a770-builder` starts after the runtime exists.
It measures the model on your GPU and runs coding tasks inside a sandboxed clone.
It does not touch live checkouts that you protect, and it expects one operator per host.

The project supports llama.cpp (Vulkan and SYCL), vLLM, SGLang, and Strata.
Each engine uses different kernels and works best on specific cards and weight formats.
The harness sits between your coding agent, the model server, and the disk.
The `local-build` skill gives your agent safe commands for that harness.

## Getting started

You need Linux, an Intel Arc GPU, Docker with `docker` group access, Node.js for `npx`, and a skill-capable coding agent.
Install the skill with this command:

```bash
npx skills add KanenasInGreece/a770-builder --skill local-build -g --copy
```

Tell your agent: "Set up the local builder."
The agent clones the project, checks your host, and shows a setup plan.
It asks before downloads, builds, config edits, or deletions.
It prints missing system package commands for you to install.
It does not run `sudo`.
To undo setup, ask the agent to remove it all.
`uninstall` removes unchanged files written by setup and lists everything else for your review.

## Delegated changes

A coding agent delegates a bounded edit by writing a brief and selecting a measured profile.
A profile binds one model artifact, engine, backend, launch config, memory fit, useful prompt window, speed, and coding result.
Model names alone do not show how a checkpoint behaves on a given card.
Quantization, engine kernels, and runtime flags change memory use, speed, and accuracy.

Follow this warm workflow for multi-task sessions:

1. Check live state with `local-build.sh status --repo <repo> --json`.
2. List available models with `local-build.sh models` and `local-build.sh menu`.
3. Read `docs/src/catalogue.md` for operating notes and ruled-out settings.
4. Pick a `ready` row whose useful window fits the brief.
5. Start the server once with `local-build.sh serve <profile>`.
6. Run each brief with `local-build.sh run <brief.md> --profile <profile>`.
7. Confirm each patch with `local-build.sh verify <label>`.
8. Compare target and seat `HEAD` commits before patch application.
9. Show the captured patch and ask the user before `git apply`.
10. Stop the server with `local-build.sh stop`.
11. Ask the user, then run `local-build.sh swap out <name> --yes` to free disk space.

Reusing one loaded server avoids repeated model loads between briefs.
`run` also accepts `--spec <spec.json>` to restrict editable files, allow extra commands, index definition lines, or name checks.
The harness can also attach to a separately managed server on loopback.

```text
your coding agent ── context, judgment, plan
      │  local-build skill (brief in, capture out)
      ▼
builder harness ── guard · run lock · budget gate · capture · verify
      │
      ├── bubblewrap sandbox ── opencode ── seat (standalone Git clone)
      │                          │ loopback bridge (only network)
      └── model server ──────────┘── engine selected by profile
```

The harness sets the clone's top-level `AGENTS.md` aside for the run to keep opening prompts compact.
It writes client config, copies the brief into the clone, and starts OpenCode inside bubblewrap.
Bubblewrap mounts selected host paths read-only and gives the model a writable clone and private temporary directory.
It mounts the clone's Git metadata read-only to prevent hook or config changes.
A loopback bridge connects the sandbox only to the model server.
The sandbox carries the server API key only when the backend requires one.
Path protection depends on every live checkout you list in `A770B_REFUSE`.

After the model finishes, the harness restores `AGENTS.md` and saves the report, timings, and patch.
It captures results without running model-written code on the host.
A successful capture resets the seat clone, clearing tracked, untracked, and ignored edits.
A failed capture leaves the seat intact for inspection.

Verify every model test claim directly.
`verify` applies the patch to a clean seat and copies in any hidden tests from `--spec`.
It runs the selected checks inside a fresh sandbox with no network bridge and no server key.
By default, `verify` runs Python test files under `tests/` touched by the patch, or your `--test` command.
A human or calling agent still reviews the patch before merging.
The harness never merges code automatically.

## Profiling and pack preparation

The harness ships a detached qualification workflow to measure new models and prepare registry rows.
Run `local-build.sh strata-prep --raw-dir <dir> --plan` to preview Strata pack conversion with zero writes.
Add `--yes` after approval to stage tokenizer files, run the four Strata tools, and write the `.strata.json` config.
Add `--candidate-out <path.json>` to emit a candidate manifest for qualification.

Run `local-build.sh qualify start` with a registry profile, `--candidate <manifest.json>`, a local `.strata.json` with `--ctx`, or a bare GGUF.
On the default single pass, profile, candidate, and `.strata.json` runs reuse one healthy server from `memory` into `suite`.
Bare GGUF runs stop before `suite`.
Monitor detached jobs with `qualify status [job] [--json]`, `qualify list`, and `qualify wait <job>`.
The runner assigns `pass` when all non-skipped checks pass with no missing statistics, and `needs-review` otherwise.
Run `qualify export <job> --out <file>` to write a candidate row and a `<out>.todo.md` checklist outside the project.
For Q4S Strata runs, `<out>.todo.md` records observed OS page-cache memory beside `ram_gb_extra`.
Review all evidence and human fields before you submit a row to `config/registry/`.

## Credits

- [llama.cpp](https://github.com/ggml-org/llama.cpp) — serves GGUF models on Intel Arc GPUs via Vulkan and SYCL.
- [llama-benchy](https://github.com/eugr/llama-benchy) — measures prefill and decode speeds over HTTP across prompt depths.
- [vLLM](https://github.com/vllm-project/vllm) — serves quantized checkpoints on supported Intel XPU cards.
- [Intel LLM Scaler](https://github.com/intel/llm-scaler) — Intel XPU container runtime used for vLLM.
- [SGLang](https://github.com/sgl-project/sglang) — serves checkpoints and expert-offloaded models on Intel XPU cards.
- [Strata](https://github.com/Niko1221/Strata) — Intel SYCL engine for tiered execution and source of sparse attention used in [qwen38-flash-next-b70-offload](https://github.com/sybil-solutions/qwen38-flash-next-b70-offload).
- [ArcAngel](https://github.com/alpha2beta/arcangel) (MIT) — Inkling 2 Mini engine for Intel Arc, measured for comparison.
- [intel-b70-inkling2-mini-vllm](https://github.com/Danmoreng/intel-b70-inkling2-mini-vllm) (MIT) — vLLM recipe for Inkling 2 Mini on B70, measured for comparison.
- [bubblewrap](https://github.com/containers/bubblewrap) — unprivileged sandbox for build and verification runs.
- [opencode](https://github.com/anomalyco/opencode) — coding client run inside the sandbox.
- [Aider polyglot benchmark](https://github.com/Aider-AI/polyglot-benchmark) — supplies three [Exercism](https://github.com/exercism) reference exercises (MIT) with hidden variants, including [Catch2](https://github.com/catchorg/Catch2) and 4clojure ([4ever-clojure](https://github.com/oxalorg/4ever-clojure)).
- [Shared Memory](https://github.com/KanenasInGreece/Shared_Memory) (Apache-2.0) and [Shared Memory Monitor](https://github.com/KanenasInGreece/Shared_Memory_Monitor) (MIT) — supply seeded kit files.

## Documentation

Read the project site for current profiles, guides, and operator rules:

- [catalogue.html](https://kanenasingreece.github.io/a770-builder/catalogue.html) — measured profiles, engines, and backends.
- [profiling.html](https://kanenasingreece.github.io/a770-builder/profiling.html) — qualifying models and submitting rows.
- [kit-tests.html](https://kanenasingreece.github.io/a770-builder/kit-tests.html) — packaged coding suite and exercises.
- [running.html](https://kanenasingreece.github.io/a770-builder/running.html) — setup, configuration, and daily operation.
- [security.html](https://kanenasingreece.github.io/a770-builder/security.html) — boundaries, host touches, and operator duties.
- [prerequisites.html](https://kanenasingreece.github.io/a770-builder/prerequisites.html) — operating-system packages installed by the user.

## License

This project uses the MIT License (see `LICENSE`).
Third-party notices live in `kit/SOURCES.md`, `kit/reference/SOURCES.md`, and `kit/NOTICE`.
