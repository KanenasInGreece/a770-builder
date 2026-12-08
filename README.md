# a770-builder

`a770-builder` turns a local Intel Arc GPU into a sandboxed coding seat for AI coding agents, and ships the profiling kit that measures which models and inference engines earn a place on that card.

Despite the name—a tribute to the Arc A770 that started it—this is an Intel Arc GPU project across cards and generations, whether a card also drives a display or is dedicated to inference. Its aim is to provide useful, measured profiles for every Intel card available to its operator, and a repeatable way for others in the Intel GPU community to measure and submit their own card combinations.

This is for a developer running a coding agent on a Linux workstation with an Intel Arc GPU, a compatible model server, and one account responsible for the card. Online models go down, rate-limit, and spend quotas on bounded work: making a well-specified change to named files, writing tests from a specification, or reading a large file that would crowd the caller's context window. Offloading that work to a local GPU helps only if you know how a model behaves on long prompts, where a checkpoint that fits in memory can still lose details, slow down, reset the driver, or fail a coding brief.

It is one part of an AI-assisted development toolchain and fits any agentic workflow, not a chat interface or a container distribution. If all you want is a working inference endpoint, pre-built Intel GPU containers such as [`intel-b70-ai-toolboxes`](https://github.com/kyuz0/intel-b70-ai-toolboxes) are a shorter route: they isolate the GPU software stack and stop once the server is listening. This project starts one step later: assuming a runtime is available, your own or one that `local-build.sh engine build` pulls or builds, it measures what a model and engine deliver on that card and gives the local model a sandboxed working copy without touching the live checkouts you list. It is not for open-ended design, editing a live checkout directly, or sharing a card across accounts on one host.

The profiler measures how a model fits on the card, handles long prompts, and performs on coding tasks, and records what it could not measure. Hidden variations check whether a solution also works on unfamiliar inputs, and the operator reviews the evidence before adding a profile. Multiple inference engines are supported because each offers its own strengths and not every engine works on every Intel card: kernels for newer cards may refuse older hardware, backends differ in speed on the same checkpoint, and some models need specific quantization kernels or tiered device-and-host execution. The harness mediates between the agent, the server, and the disk; the `local-build` skill exposes it to the agent.

## Getting started

You need Linux, an Intel Arc GPU and a coding agent that loads skills. Install the skill:

```bash
npx skills add KanenasInGreece/a770-builder --skill local-build -g --copy
```

Then tell your agent: "Set up the local builder." It fetches the project, checks the machine and shows you a plan.
It asks before it downloads, builds or deletes anything, and before it changes your settings. It never runs `sudo`:
missing system packages are printed for you to install. To undo it, ask the agent to remove it all.
It removes the files setup wrote that you have not changed, and lists what stays, such as the project, engines,
images and models, for you to delete.

## A delegated change, from brief to verification

A coding agent needs a parser to handle blank lines instead of failing, and wants a regression test alongside the fix. It writes a brief naming the parser, the test file, and the expected result, then uses the `local-build` skill to delegate the work.

Rather than naming a model, the agent chooses a profile. A model name says little about how a checkpoint behaves on a card: quantization, engine choice, and launch settings alter memory fit, speed, and quality. A context window that loads is not always useful—responses can grow too slow or lose details well before the advertised limit—and coding ability must be measured on real tasks, not assumed. A profile binds the model artifact, engine, backend, launch settings, memory use, useful prompt length, speed, and coding results into one record of what was measured.

The agent checks which model is loaded via `status` or `menu`, then runs `models` before `profiles`. `menu` is the compact view grouped by the live backend. `profiles` without a name prints the whole registry. Each profile describes the work it suits. Where measured, coding results, useful prompt length, speed on long inputs, and memory use show whether switching models is worthwhile. Both the parser and its test file fit comfortably within a smaller profile's useful window, and that profile is already loaded and has passed the kit's coding tasks, so the agent chooses it.

The agent calls `run` with the brief and profile (plus an optional specification to set which paths the agent's edit tool may change, permit extra commands, prepare definition summaries, or name verification checks). Serving a model alone only answers prompts; pointing a coding client directly at a server can let it edit the current directory with full user access. Here, the operator lists the live checkouts to protect and provides a separate standalone Git clone. The harness checks that this clone is clean and outside protected paths, and starts, switches, or reuses the selected server, checking memory limits where available, confirming the live server matches the profile, and attempting rollback on a failed switch. It can also use a separately managed server.

```text
your coding agent ── the context, the judgement, the plan
      │  local-build skill (a brief in, a capture out)
      ▼
builder harness ── guard · run lock · budget gate · capture · verify
      │
      ├── bubblewrap sandbox ── opencode ── the seat (a standalone clone of the repository)
      │                          │ loopback bridge, the only network
      └── the model server ────────┘── the runtime the profile selects
```

The harness sets the clone's top-level `AGENTS.md` aside for the run, which keeps the client's opening request small, renders the client configuration, prepares the brief in the clone, and runs OpenCode in bubblewrap. Bubblewrap is used because the model writes unreviewed code and runs shell commands. It mounts selected host paths read-only, gives the client writable project files and private temporary space, and mounts the clone's Git metadata read-only, so the model cannot add hooks or change the repository's Git configuration; the harness's own Git commands on the clone also switch off the programs such configuration could start. A local bridge connects the client only to the model server, and the client receives that server's API key when required. This boundary has limits: the key is present inside the build sandbox (for a server the harness manages, it opens only that server), and path protection depends on the operator listing every live checkout to refuse.

Inside the sandbox, the model updates the parser to skip blank lines, adds the regression test, and runs the tests. Afterward, the harness restores `AGENTS.md` and captures a report, available server timings, and a patch without executing model-written code on the host. After a successful capture, the harness resets the clone, removing tracked, untracked, and ignored changes while keeping its brief copy; if capture fails, it leaves the work available for inspection.

What the model reported about its tests is only a claim. The caller runs `verify` to apply the captured parser patch to a clean clone, copy in any hidden tests from the specification, and run the selected checks—by default, the Python test files under `tests/` that the patch touches, or a specified command—in a fresh sandbox without the bridge or key, then reset the clone. A passing verdict covers those checks, not whether they cover the brief. The calling agent or a human still reads the patch and decides whether the change is worth merging; nothing is merged for them.

## Credits

- [llama.cpp](https://github.com/ggml-org/llama.cpp) — serves GGUF models on Intel Arc GPUs via Vulkan and SYCL.
- [llama-benchy](https://github.com/eugr/llama-benchy) — called over HTTP to benchmark prefill and decode speeds across prompt depths.
- [vLLM](https://github.com/vllm-project/vllm) — serves quantized checkpoints on supported Intel XPU cards.
- [Intel LLM Scaler](https://github.com/intel/llm-scaler) — Intel XPU container runtime used for vLLM.
- [SGLang](https://github.com/sgl-project/sglang) — serves checkpoints and expert-offloaded models on Intel XPU cards.
- [Strata](https://github.com/Niko1221/Strata) — Intel SYCL engine for tiered device-and-host execution and source of the sparse attention adapted in [qwen38-flash-next-b70-offload](https://github.com/sybil-solutions/qwen38-flash-next-b70-offload), whose serving recipe is used for SGLang offload profiling.
- [ArcAngel](https://github.com/alpha2beta/arcangel) (MIT) — Inkling 2 Mini engine for Intel Arc, measured for comparison; the harness does not serve it.
- [intel-b70-inkling2-mini-vllm](https://github.com/Danmoreng/intel-b70-inkling2-mini-vllm) (MIT) — vLLM recipe for Inkling 2 Mini on the B70, measured for comparison; the harness does not serve it.
- [bubblewrap](https://github.com/containers/bubblewrap) — unprivileged sandbox for build and verification runs.
- [opencode](https://github.com/anomalyco/opencode) — coding client run inside the sandbox.
- [Aider polyglot benchmark](https://github.com/Aider-AI/polyglot-benchmark) — supplies three [Exercism](https://github.com/exercism) reference exercises (MIT) paired with hidden variants; the C++ exercise includes [Catch2](https://github.com/catchorg/Catch2) (Boost Software License), and the Python exercise credits 4clojure ([4ever-clojure](https://github.com/oxalorg/4ever-clojure)).
- [Shared Memory](https://github.com/KanenasInGreece/Shared_Memory) (Apache-2.0) and [Shared Memory Monitor](https://github.com/KanenasInGreece/Shared_Memory_Monitor) (MIT) — supply seeded files in the kit's project tree.

## Documentation

Details that change with new cards, models, and releases live on the project site:

- [catalogue.html](https://kanenasingreece.github.io/a770-builder/catalogue.html) — measured profiles, engines, and backends.
- [profiling.html](https://kanenasingreece.github.io/a770-builder/profiling.html) — choosing and measuring a model, and submitting a profile.
- [kit-tests.html](https://kanenasingreece.github.io/a770-builder/kit-tests.html) — the packaged coding suite and reference exercises.
- [running.html](https://kanenasingreece.github.io/a770-builder/running.html) — installation, configuration, and day-to-day operation.
- [security.html](https://kanenasingreece.github.io/a770-builder/security.html) — what is protected, what is touched on the host, and operator duties.
- [prerequisites.html](https://kanenasingreece.github.io/a770-builder/prerequisites.html) — operating-system packages you install yourself; they are not part of the skill.

## License

Released under the MIT License (see `LICENSE`), with third-party notices in `kit/SOURCES.md`, `kit/reference/SOURCES.md`, and `kit/NOTICE`.
