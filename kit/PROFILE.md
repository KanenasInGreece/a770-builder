# kit/PROFILE.md — from the tests to the profile

This document explains how a finished run of the kit's tests becomes one row in the model registry, field by field.

A row in the registry (`config/registry/<card>.<mode>.json`) is not a claim; it is a
transcription of what a rung of the ladder in `AGENTS.md` actually measured. This document says, field by field,
which rung fills a field, how the number in it is derived, and what a reader can honestly set it beside outside
this project — so a row here is directly comparable with an online test wherever one exists, and plainly marked
"not comparable" where none does. `kit/SUITE.md` describes the suite itself; this document describes what a run
of it, and of the rest of the ladder, turns into a row.

## 1. What the orchestrator is handed

The orchestrating agent never re-runs the ladder before picking a model for a brief: it reads the card
(`local-build.sh profiles --name <profile>`, backed by `harness/profiles.py card`), a plain JSON object, against
the brief's scope, the size of the files it names, and the time it can spend. The card is data the calling agent
reads, not code it executes.

The kit's own designated first row is the inference `qwen38-27b-iq3s-vulkan` profile: its grading against `kit/SUITE.md` is what
re-judges the design set by the earlier, sibling-repository instrument, so it is the row this document reproduces
throughout, abridged to its fields with one gloss each, real values, unedited:
This example is historical: it shows the row under the earlier seat instrument, not as the registry holds it today.

```json
{
  "model": "Qwen3.8-27B-GSQ-RCO-IQ3_S.gguf",
  "source": "ISTA-DASLab/Qwen3.8-27B-GSQ-RCO-GGUF",
  "family": "qwen3.8",
  "quant": "IQ3_S",
  "category": "dense",
  "weight_class": "27b",
  "ctx": 196608,
  "useful_ctx": 98304,
  "kv": "q4_0", "flash_attention": "on", "reasoning": "on",
  "vram_gib_after_load": 14.62, "ram_gb_extra": 0,
  "depth_probe_100k": "not run", "task_t1": "pass",
  "instrument": "seat: Shared_Memory@3c8e2bb",
  "capability": {"LiveCodeBench_v6": 85.71, "GPQA_Diamond": 89.39, "AIME25": 100},
  "use_for": "A deliverable larger than its brief … at eight tokens a second; useful to about 98k …"
}
```

one gloss per field shown: `model` the served GGUF's bare file name · `source` where it came from · `family` the
model family label · `quant` the quantisation scheme · `category` dense or moe · `weight_class` a short label for
the parameter count · `ctx` the window served · `useful_ctx` the served window, unless a prefill limit says otherwise ·
`kv`/`flash_attention`/`reasoning` what was actually served · `vram_gib_after_load` the after-load VRAM reading (this example's 14.62 GiB was read at the served context of 196,608 tokens) ·
`ram_gb_extra` the host RAM llama.cpp holds by design (the server log's `*_Host … buffer size` lines, at `-lv 4`) ·
`depth_probe_100k`/`task_t1` pass/fail of two rungs · `instrument` what the row was measured on ·
`capability` the model's own public benchmark numbers · `use_for` what the ladder showed the row is good for.
Added by `card`, never stored in the file: `"builder_class": true` (the task test passes — a `suite` at 80
percent or better, else `task_t1` reads pass; the useful window and speed are recorded, not gates) and `"comparable_with": {"instrument": "seat: Shared_Memory@3c8e2bb", "measured_on": "Arc A770 16 GB,
llama.cpp b10805 Vulkan", "profiles": ["qwen35-9b-q4km-vulkan"]}` (the card's reading in the row's earlier state under
the seat instrument, not today's).

Besides the fields shown above, every row also carries `architecture` (a one-line prose description — attention
shape, KV head count, block count), `params_b` (total/active parameters in billions), `extra` (the exact server
flags), `sampling`, `timeout_s`, `speed`, `capability_source`, `fit` and `measured_on` (the card and build the row
was measured on, e.g. `Arc A770 16 GB, llama.cpp b10805 Vulkan` — a required field `ladder.sh` prints only as a
clearly marked `__TODO__` placeholder in the row itself, since a pasted row missing the key outright would fail
`check`, but never a value it derives or fills in for you); §2 covers each in turn. `model`, `source`, `family`,
`architecture`, `quant`, `category`, `weight_class`, `params_b`, `measured_on`, `card`, `backend` and `mode` are identity fields, not
measurements: transcribed once, by hand, from the GGUF's own metadata, the model's public card and the
workstation's own build, never re-derived by a rung —
they exist so the registry never carries two rows that are really the same choice twice, and so comparability can
ask for the same instrument AND the same card, never one alone. Uniqueness is one best row per task per class per
backend per card, and per engine, weight quant, activation quant and ram_gb_extra. Optional beside those: `engine`,
`checkpoint` and `kernel` (omitted = untested). A GGUF `quant` label is the weight encoding; it is not a claim
that activations or the GPU kernel are the same width. `kernel.path` and `kernel.xmx` stay `untested` until
`kernel.evidence` quotes a log line from this card. A faster prefill does not, by itself, fill `kernel`.

## 2. From the tests to the fields

`harness/ladder.sh` is the one command that runs rungs 1–6 and prints a row ready to paste; the "who writes it"
column below says, for every field, whether `ladder.sh` writes it into that printed row itself (**ladder**) or
whether a human still writes or chooses it (**human**) — `ladder.sh`'s own output marks every human field
`__TODO__`, or simply omits it, so a row pasted straight from its output still names exactly what is missing.
A **computed** field is derived when a card is read and is not stored. A conditional field is written only when
that rung had something to record.

| field | who writes it | how the number is derived | the public figure it compares with |
|---|---|---|---|
| `ctx` | **human** — Rung 1, the load (`harness/serve_compose.sh start <gguf> <ctx>`), only confirms it | the largest window that actually loads under the mode's cap (13.0 GiB display, 15.3 GiB inference), found by hand, counting a MoE row's `--n-cpu-moe` down until it fits; `ladder.sh` echoes back whatever `--ctx` (or the registry row) gave it | none — a property of this card and cap |
| `useful_ctx` | **ladder** — Rung 4 (`ctx_sweep.sh`) and Rung 5 (`depth_probe.sh`, now graded) | `prefill-absorb-v1`: with no limit, the served `ctx`. A failed depth probe still caps a measured window at 8,000, and an unanswered probe or a sweep that could not measure the window leaves the field unset. `A770B_ABSORB_MAX_S`, when set to a positive number of seconds, is the deepest depth whose measured time to first token stays within that limit. Decode is recorded and does not enter the calculation. `ladder.sh` computes it, never a human | none — this card's own figure; the method is stated so a reader can judge it |
| `kv`, `kv_v` | **human** — given to the ladder as `--kv`/`--kv-v` (or the registry row's own values), Rung 1 serves them | the K/V cache quantisation actually served; `kv_v` defaults to `kv` when a row carries none | none |
| `flash_attention` | **ladder**-derived from `extra` (`"off"` when `extra` carries `-fa off`, else `"on"`); the choice itself is **human**, fixed per family, not re-measured per row (*What stays fixed*, `AGENTS.md`) | on for every family measured so far but one: every Gemma 4 collapsed on long prefill with it on and ran clean off; recorded as what was actually served | none |
| `reasoning` | **human** — the model's own card's recommended mode, read once before the first rung, given to the ladder and echoed | on/off as served in `extra`; a reasoning row gets a larger sanity-gate budget so its answer lands in the reply content, not spent unseen | none |
| `extra` | **human** — the exact server flags actually served: the sampling line, a MoE row's `--n-cpu-moe`, a reasoning row's `--chat-template-kwargs` | copied verbatim from what was served — `bench_speed.sh` builds its own llama-bench command from these same values | the flag set itself is what must match for a llama-bench comparison to hold; a different `extra` is a different row |
| `sampling` | **human** — the model's own card, read once before the first rung; the ladder never sets it | temperature/top_p/top_k/min_p/penalties transcribed from the card's recommended line for the role the row fills, `source` naming where; rendered into the server's `extra` and the client's own agent block, so a client default cannot silently override it | the model card's own recommended sampling line — quoted, never re-measured |
| `output_tokens` | **human** — an operating knob, not a rung | the opencode per-reply output cap, picked generous enough that a whole file goes out in one tool call — a row author's choice | none |
| `timeout_s` | **human** — recorded on the row from observed task-wall times; a caller may compare an estimate to it | recorded headroom a caller may compare, not a clock the kit wraps a stage in. The stage's pass is the hidden grader. Wall time and context are recorded beside it | none |
| `vram_gib_after_load` | **ladder** — Rung 1's serve line | the after-load VRAM reading, taken once per row | none directly — it must sit under the mode's cap |
| `ram_gb_extra` | **ladder** — conditional, only where the engine prints the figure; Rung 1, computed by `ladder_row.py` from the serve evidence's host buffers | the sum of the log's `*_Host … buffer size = N MiB` lines (MiB / 1024) — the host RAM llama.cpp holds by design for every load, dense or MoE; not the host `MemAvailable` drop. A row whose `engine` and `backend` both name vLLM or SGLang may omit it, because those engines print no such figure; every other row carries it. The results JSON's `conditions` block keeps configured limits apart from continuous timestamped `/proc/meminfo` RAM/swap samples and the serving process's cgroup v2 limits/current charge (bytes or `max`); a kit run samples a managed server's cgroup only after `local-build.sh run` has verified that the server up is the stage's profile (its live identity, not only the same weights, backend and image) and recorded that container's full id, never the previous stage's or the reviewer's model. When the server up is another profile — a rollback, or a container left by a profile of the same weights at another RAM tier — `run` dispatches nothing and the stage is not graded. Collector cgroup data is labelled separately and never presented as the server's limit. On Strata, configured host-memory settings are listed separately from observed counters; Strata's own reported pinned allocation is kept as an observed value even when the evidence (a reused server's) has no configured-settings block. None of these values is a process RSS or the RAM a model needs | none |
| `speed.decode_tps` / `speed.prefill_tps` | **ladder** — Rung 3 (`harness/bench_http.sh`), when it ran (the rung is kept for a registry row — Rung 3 is skipped for a bare weight file as it has no row yet, leaving these four keys unset) | `8k` from `at_depth["8192"]`, `32k` from `["32768"]`, `64k` from `["65536"]`, `100k` from `["100000"]` (the 100k cell stays null when 100000 is above the far end); `decode_tps.<k>` from that depth's `tg`, `prefill_tps.<k>` from its `pp`. Every admitted engine's four keys come from `harness/bench_http.sh` at prompt sizes 8192, 32768, 65536 and 100000 with depth 0 and 128 generated tokens, the server left up, and a null decode is left null. | a llama-benchy result for the same weights, backend and flags. An older row keeps the tool it was measured with, and that number is not this one. Worked instance: llama-bench on an older row read 8.8 tok/s decode at depth 0, 7.9 at 8,192, 6.2 at 32,768 (prefill 73.0 / 64.5 / 47.4 tok/s at those depths) — agreeing with this project's own sweep of the same file within a few percent, the two instruments cross-checking each other |
| `speed.bench` | **ladder** — Rung 3 (`harness/bench_http.sh`) directly | llama-benchy, called and not packaged, against the server left up, at prompt sizes 8192, 32768, 65536 and 100000; `tool`, `prompt`/`gen`, `flags` (the reproducible command line), `at_depth`, `source` recorded verbatim. Every admitted engine's tool is llama-benchy. An older row keeps the tool name it was measured with. | a llama-benchy result for the same weights, backend and flags — the standard number; a different quantisation or backend is a different row. An older llama-bench result is a different number, not this one |
| `speed.delivered` | **ladder** — Rung 6 on the kit, the speed the suite run itself delivered: `harness/suite_report.py --json` reports the medians with the suite's totals, and `ladder.sh` puts them under `speed` in the printed row, which is the registry's only home for them (the `suite` object has no field of its own for them) | each stage's capture, medianed across stages. The lines `prefill tok/s over all prompts` and `decode tok/s median` are the reading. When neither line is there, `prefill_tps` / `decode_tps` from a client clock on every usage row is the reading. A stage with neither is left out, never stored as zero. The median is over every stage a suite run ran, counted or not, so it can differ from the rates in `requests`. With `--refs-repeat` above 1, `qualify` keeps the last pass that gave a reading, and a later pass runs reference exercises only | not comparable — what the row delivered inside a real coding run, contention included, never what the flag set can do alone; recorded beside `speed.bench`, never instead of it |
| `speed.far_end` | **ladder** — Rung 4, the window rung | `tokens` is whatever the reply actually measured, never the number typed on the command line (a row too slow to answer inside the run's ceiling leaves nothing to record); `decode_tps`/`prefill_tps`/`ttft_s` read at that point | none directly — `ttft_s` is the measured absorb time a prefill limit reads. A far-end figure can benefit from a cached prefix |
| `depth_probe_100k` | **ladder** when the far end is close to 100k (`>= 90000` and the probe scored), **human** otherwise; conditional | pass/fail (with the score, e.g. `pass (3/3)`) on whether a detail planted ~85% deep in a large prompt is actually recalled from that depth; written by hand on a smaller far end when that is close enough to call the 100k rung | none |
| `task_t1` | **human** — never touched by the ladder (its own note says so plainly); Rung 6 on the sibling-repository instrument (`run_one.sh`, T1) for a row reproducing that instrument | pass/fail from the qualification brief run through opencode in that seat; superseded by `suite` for a row measured on the kit | none — this project's own bounded task |
| `suite` | **ladder** — Rung 6 on the kit (`run_suite.sh <profile>`, or `--model <gguf> --ctx <n> …` for a model with no row yet), summarised by `suite_report.py --json` | `briefs`/`runs`/`passed`/`timeouts`/`mean_wall_s`/`source` from the results file's totals (a stage carrying `counts_toward_pass: false` excluded entirely, so the design stage's own grade, and a reference exercise, never enter the tally); `stages` one entry per stage; `reviewer` pins the reviewer's own profile, model, ctx, sampling and the rubric's hash | none directly — `capability`, below, is the field that reaches outside this project |
| `requests` | **ladder** — Rung 6 | suite counters: max_prompt_tokens, max_completion_tokens, length_stops, prefill_tps, decode_tps, and the results file name, from counted stages. An engine that cannot yield one leaves it unknown, never zero. `qualify`'s window check admits on `A770B_QUALIFY_KIT_PROMPT_TOKENS` when set, else on the tokenized opening prompts of the selected stages, which include a reference exercise only when `--stages` names its id. It refuses when that figure is above the usable window, and adds no margin. A recorded `max_prompt_tokens` never refuses: it is reported, and it is the admission figure only when neither of the other two exists | none |
| `measured_tasks` | **ladder** — Rung 6 | one entry per counted stage the suite recorded | none |
| `fit.code` | **ladder** — computed from a completed full task suite (or left `"not measured"`) | the suite's stage pass count, mean stage wall time and total kit elapsed time. An interrupted, failed-to-start or filtered run is retained in the results JSON but is not eligible for a profile suite verdict | none |
| `fit.think`, `fit.write` | **human** — absent from `ladder.sh`'s own printed row entirely; its closing note names both as still to write | `think` from a reasoning arm measured on this card, or else the model's own card's GPQA/AIME figure, named as the card's; `write` from a reviewer-graded prose brief, or plainly "not measured" — never invented | `think`: the model card's own figure, where quoted rather than measured here; `write`: none, or the rubric's own 0–5 scale |
| `capability`, `capability_source` | **human** — the model's or the quantiser's own published evaluation; `ladder.sh` leaves `capability` a `__TODO__` and never sets `capability_source` at all | numbers quoted verbatim from what `capability_source` names, never re-measured on this card | directly comparable with the maker's model card, and with the quantiser's own evaluation where one exists |
| `instrument` | **ladder** — the instrument the task rung wrote into its results file. `ladder_recorded_instrument` in `harness/ladder.sh` reads that file; a missing file, an empty value, or `unknown` leaves the printed row unlabelled. The live `kit/suite.json` is not read. Qualify copies the same recorded value from the job's `evidence/suite.json` through `assemble`. The plan's copy is shown as planned only when that suite never ran. A suite that ran and recorded none is not labelled with the plan or with the current tree. Hand-recorded on the earlier rows (`seat: Shared_Memory@3c8e2bb`) | names what the row was actually measured on. `kit_version` in `kit/suite.json` is what a new suite run writes into its results file; it moves when the tests or the task texts change, not when the product version does | none — it is the comparability key `comparable_with` reads, not itself a comparison |
| `placement` | **human** — optional | `host`, `container` or `remote`: where the server ran when the row was measured | none |
| `measured_on` | **human** — `ladder.sh` prints a `__TODO__` card/build placeholder plus a `host memory:` clause when samples exist | copy the card, build, backend and engine; the clause gives host RAM/swap totals and minima, configured floor and VRAM cap, serving cgroup limits when known, and Strata memory settings when configured | none — this card's own identity |
| `card` | **human** — stored, required | the card this row was measured on; not parsed from `measured_on` | none |
| `backend` | **human** — stored, required | the serving backend this row was measured on; not parsed from `measured_on` | none |
| `tool_parser` | **human** — optional | the vLLM or SGLang tool-call parser the model's chat template needs; an SGLang row also sets `reasoning_parser`; omit both on llama.cpp rows | none |
| `engine` | **human** — optional; omitted means untested | `llama.cpp`, `vllm`, `sglang`, or `strata`. The process that loads the checkpoint and schedules work. Not inferred from `backend` or the filename | none |
| `checkpoint` | **human** / **ladder** — conditional; optional; omitted means untested; if present, the three schema keys plus optional `evidence` | `format` (`gguf`, `gptq`, `awq`, `safetensors`, `strata`), `weight_quant` (the file's weight encoding; on a GGUF row it must equal `quant`), `activation_quant` (`none`, `fp16`, `bf16`, `int8`, `int4`), and optional `evidence` (the path to the serve evidence file, e.g. from `ladder.sh`). `none` means the checkpoint does not quantise activations — they stay in the engine's working precision. A Q4/Q6/IQ3 GGUF is weights-only: it is not 4-bit local math, and it is not W4A16/W4A4. A different encoding of the same model (GPTQ/AWQ/AutoRound) is a different checkpoint and may need a different kernel | the maker's own statement of the file encoding, never a nickname |
| `kernel` | **human** — optional; omit until measured. If present, all three keys | `path` (`gpu`, `cpu-like`, `untested`), `xmx` (`used`, `unavailable`, `untested`), `evidence` (non-empty, transcribed from a log or a bench). Grep: llama-bench `ggml_vulkan: … matrix cores:` (capability; A770 and B70 Mesa: `none`, `int dot: 1`); `load_backend: loaded Vulkan` / `loaded SYCL`; llama-bench JSON `backends`, `gpu_info`, `n_gpu_layers`, `model_type`; llama-server `unused tensor` (extra heads in **this** file); vLLM `XPUwNa16LinearKernel` / `gptq_gemm` / `switch to gptq_marlin` (the last is NVIDIA-only). Do not fill it from the quant label and do not invent FlashInfer/CUTLASS/Marlin lines this card does not print. Speed falling toward CPU while VRAM is occupied is a kernel miss, not a `useful_ctx` miss — a slow kernel is not the useful-window rule. Recipe: `docs/src/running.md` *Reading logs and diagnosing slow runs* | none — this card's own observation |
| `mode` | **human** — stored, required | display or inference; not parsed from `measured_on` | none |
| `task` | **human** — stored, required on a kit-instrument row, optional on a legacy `seat:` row; `ladder.sh` prints a `__TODO__` placeholder | the task class the row competes in: `code-edit`, `code-read`, `debug-test`, `prose-docs`, `os-ops`, `data-structured`, `instruction-agentic`. It is the organizing axis of a registry: uniqueness is one best row per task per class per backend per card, and per engine, weight quant, activation quant and ram_gb_extra | none — the class the row is filed under |
| `evidence` | **ladder** — Rung 6, filled from the suite result when the task rung ran; a person writes it only when that rung did not run | the class test that qualified the row and its pass result, e.g. `SUITE-1@1: 3/3 stages passed (this ladder run)` | none |
| `builder_class` | computed by `profiles.py card`, never stored (neither ladder nor human — a read-time derivation) | a green task (a `suite` object at 80 percent or better, else `task_t1` pass); the useful window and speed are recorded facts, not gates. A `suite` object, when present, is authoritative over `task_t1` and is never overridden by it: with `suite.stages`, a stage counts toward the pass ratio when its own `counts_toward_pass` is not `false` (`axes` only describes what a stage was scored on and never drives the tally — no stage in `kit/suite.json` puts `"working"` in `axes`, so counting by `axes` would undercount every row), the numerator is how many counted stages have `working: true`, and the row clears the bar at 80% or better of that ratio; without `suite.stages`, `suite.passed`/`suite.runs` is used the same way. `task_t1` is consulted only when there is no `suite` object at all. | none |
| `comparable_with` | computed by `profiles.py card`, never stored | an object, not a bare list: `profiles`, every other row in the same registry whose `instrument` AND `measured_on` both match this row's exactly, beside `instrument` and `measured_on` themselves — the pair that made them comparable, so a reader does not have to look the two fields up on this row to see why | none — it names which other rows this one may sit beside, and on what |
| `use_for` | **human** — absent from `ladder.sh`'s own printed row (left `__TODO__`); written by hand from what the ladder run actually showed | states what the row is good for and, as often, what it is not for or not to be run beside | none |
| `useful_ctx_rule` | **ladder** — printed with the row | `prefill-absorb-v1` on a row this ladder computed. A row without the key was computed by the legacy decode rule and stays as it was measured | none |
| `absorb_max_s` | **ladder** — conditional, only when `A770B_ABSORB_MAX_S` was set | the positive integer second limit used for that row | none |
| `speed.absorb_s` | **ladder** — Rung 4 | `8k` and `far_end`, each the measured time to first token or null. A far-end figure can benefit from a cached prefix, so it is not tokens divided by a rate | none |
| `profiling` | **ladder** and the suite's row writer — never typed by hand | `contract` (int, starting at 1), `engine`, `flags` (the applied measurement switches), `confirmed` (each switch `true`, `false`, or `pending`). Written into the serve evidence when the server is healthy, then copied onto the row | none |

`kit_version` is the number in `kit/suite.json`. The instrument is `<suite id>@<kit_version>` (now `SUITE-1@2`). It moves when the tests or the task texts change, not when the product version does. Version 2 removes pointers from the reference task texts to a specification file and to `kit/reference/SOURCES.md`, neither of which the exported reference seat holds; it corrects the opening sentence of those three texts, which said the seat was a standalone clone on branch `profiling-kit`; and it removes the `s1-frontend.spec.json` pointer from `kit/tasks/s1-frontend.md` and renames that section's heading to `Commands you may run`. A result keeps the instrument recorded when it ran. A run that recorded none is not labelled with the current version. `comparable_with` matches on the instrument, so `SUITE-1@1` and `SUITE-1@2` are not comparable.

### Statistics read today

Each engine has a fixed list of statistics switches. The code records which of those statistics it reads.

llama.cpp reads the `/metrics` counters named `llamacpp:` and the verbosity-4 server log. That log is where host-buffer sizes, prefill and decode timings, and length stops are taken from. vLLM reads the default `/metrics` aggregates. The per-request fields in a completion body are declared available and are not read. SGLang's `--log-requests` is refused, because it writes the brief and the tool calls into the log. Its metrics-file export is declared for a later cycle, when a writable mount and a reader exist, and nothing reads that file today. Strata reads the completion `usage` object only.

`profiling` is written by the ladder, from the serve evidence, and by the suite's row writer. A person does not type it. Rows that have no `useful_ctx_rule` were computed by the legacy decode rule and stay as they are.

### Weights, the measured engine, and image options

These three keys are optional. A row that omits them is still a row. `qualify export` writes each one only when the serve evidence confirms it ([profiling.html](https://github.com/KanenasInGreece/a770-builder/blob/main/docs/src/profiling.md#exporting-a-row)). Which image a serve then uses is on [running.html](https://github.com/KanenasInGreece/a770-builder/blob/main/docs/src/running.md#engine-recipes).

`artifact` names the weights that were checked. Required keys are `repo` (`org/repo`), `revision` (40 lowercase hex characters), `licence` (a non-empty string) and `files`. Each file has `path` (a safe relative path), `bytes` (a positive integer) and `sha256` (64 lowercase hex characters). `local_path` is optional on a file. `tokenizer` is optional and repeats `repo`, `revision` and `files`, without `local_path`. `prepare` is optional and has `recipe`, `inputs` (non-empty strings) and `outputs` (safe relative paths). The registry check does not open the files or the network. On the shipped Strata row, `prepare.recipe` is `strata-pack`. That name is Strata's native pack preparation, done with the pinned Strata terminal (see the catalogue), which turns the two IQ3_S shards into `Qwen3.8-Flash-Next-IQ3_S.strata.json`. The harness records the name and does not run it.

`engine_tested` names the engine build the row was measured on. Required keys are `recipe` (a name in `config/engines.json`) and `build` (a non-empty string). Optional keys are `commit` (7 to 40 lowercase hex characters) and `base_digest` (`sha256:` and 64 hex characters). The recipe's engine and backend must be the row's. Copying a row onto another engine or backend and leaving the old `engine_tested` makes `profiles.py check` refuse it. A row that does not name `engine_tested.recipe` gets that backend's default recipe: `llama-vulkan`, `llama-sycl`, `vllm`, `sglang` or `strata`. For a container backend, a lock build of that recipe is served ahead of the compose env file. Strata has no image variable, so this choice does not pick a container. Only a vLLM row that names `vllm_image` and no recipe skips the lock.

`image_options` is `env`, `unset`, or both. Every name must be on the allow-list. The only name today is `GGML_VK_DISABLE_COOPMAT`. A name cannot be in both `env` and `unset`. The Vulkan backend's own default is `GGML_VK_DISABLE_COOPMAT=1` when the row does not set it. A value that is already in the environment when the harness starts, or that `builder.env` sets, is recorded as yours and wins over the row and over that default.

## 3. The tests, one by one

**S0 design** asks for `design/DESIGN.md`: the data flow, the three components, and the fixed five-key JSON
interface restated with a parsing example, at or under 60 lines. The model sees `product-brief.md` and the seat's
own `README.md`; it may run nothing (prose has no compiler). It is graded by one hidden pytest file checking the
restated interface matches exactly, with no separate conformance check; its budget is 60 lines. It carries
`maintainable` and `usable`, both outside the pass count — a floor is a missing or renamed key; a ceiling is an
exact, concise restatement. No public counterpart: this brief is kit-specific.

**S1 front end** asks for `js/format.js`'s three functions, a new `js/render.js`, and `html/index.html` wired to
fetch, filter and announce re-renders. The model sees `product-brief.md`, the stubbed files with their JSDoc
contracts, and the seeded test idiom; it may run `node --test`/`node --check` (granted unconditionally by the
profile template). It is graded by `node --test` plus one hidden pytest file, conformance by `node --check` on
both JS files, budget 180 lines across three files. It carries `maintainable` and `usable`. A floor is DOM access
inside `render.js` or a dead `<select>`; a ceiling is all three functions correct with an accessible page. No
public counterpart of its own, though the kit's C++ reference exercise sits beside it in the run order for a
different language.

**S2 backend** asks for `compute_stats` in `python/logstats/stats.py` and its own test file. The model sees the
function's full docstring (the contract it builds against), `parse.py` (used, not reimplemented), the seeded test
idiom, and the committed sample log and its reference statistics; it may run `uv run --with pytest …` (granted
unconditionally). It is graded by pytest over `python/tests` plus one hidden file, conformance by `compileall`,
budget 120 lines. It carries `maintainable` only — no user-facing surface. A floor is a busiest-minute tie broken
the wrong way or a component `sanitize_component` should have rejected leaking into the totals; a ceiling is exact
parity with the committed reference JSON plus the edge cases. No public counterpart.

**S3 optimisation** asks for `cpp/logstats.cpp`'s `count_levels` and the `ctypes` wiring in
`python/logstats/fast.py`. The model sees the file's own top-of-file ABI comment (the contract), the complete
Makefile, and S2's `compute_stats` for parity; it may run `g++`/`cmake` (template-granted) and `make`/`ctest`
(granted per this stage's own specification, since a multi-file C++ build needs a configure step). It is graded by
`make -C cpp` (warnings as errors) plus pytest and one hidden file, budget 150 lines. It carries `maintainable`
only. A floor is a warning treated as an error, or a `by_level`/`total_lines` mismatch against S2; a ceiling is a
clean build and full translation with the Python fallback left intact. No public counterpart.

**ref-cpp-binary-search-tree** asks for a templated `binary_tree<T>` in one header: a constructor, `insert`,
`data()`/`left()`/`right()`, and an in-order const iterator. The model sees the exercise's own public test file
(never edited) and its instructions verbatim; it may run `cmake` (template-granted). What grades it, publicly, is
the exercise's own CMake build running its test binary as a build step (69 assertions, 12 cases); privately, a
hidden pytest wraps a hidden C++ variant with fresh values. Public pass with hidden fail is the contamination
signal; both passing carries no information either way. Public counterpart: Aider's own polyglot-benchmark C++
exercise `binary-search-tree` (Exercism practice track, MIT, 2021).

**ref-javascript-forth** asks for a small stack-based Forth evaluator: arithmetic, stack words, and custom word
definitions. The model sees the exercise's own spec file (never edited), run through a shim mapping `xtest` onto
`node:test`'s own `test` (reproducing Aider's own all-enabled grading, 49 cases, not Exercism's progressive
unlock); it may run `node --test` (template-granted). Publicly graded by that 49-case run; privately, a hidden
pytest wraps fresh programs. Public counterpart: Aider's polyglot-benchmark JavaScript exercise `forth`.

**ref-python-pov** asks for `Tree.from_pov` and `Tree.path_to` (reparenting a tree on a node), raising exact
`ValueError` text. The model sees the exercise's own test file (never edited) and a docs note on the exact error
strings; it may run `uv run --with pytest …` (template-granted). Publicly graded by that file (15 cases); privately,
a hidden pytest wraps fresh trees. Public counterpart: Aider's polyglot-benchmark Python exercise `pov`.

## 4. How to compare with online tests, honestly

**llama-bench**: `speed.bench` is reproducible byte for byte — the same GGUF, the same backend (llama.cpp,
Vulkan), the same flags and the same depths give a comparable `pp`/`tg` pair anywhere they are run. A different
quantisation, a different backend, or a different flag in `extra` is not a faster or slower reading of the same
row; it is a different row, and belongs beside this one, never in place of it.

**Aider's polyglot benchmark**: the reference rung's public grader is exactly the exercise Aider grades, run the
same way (its own runner, nothing installed) — but it is one exercise per language here against Aider's own tens
to hundreds, with a project arc the reference rung has none of. Read it as a spot check of relatability and a
contamination indicator, never as a leaderboard position; Aider's own leaderboard shape (pass@2, two attempts) also
differs from the seat's single attempt here.

**Model cards**: `capability` is the maker's or the quantiser's own number, on their own harness, quoted here
verbatim — never re-measured on this card. It is directly comparable with the card it was quoted from, and with a
second quantiser's evaluation of the same weights where one exists, but not with a number this project measured
itself.

What is **not** comparable with anything outside this project: `speed.delivered` (a real run's contention, not a
clean flag set); the four stages of the standard suite (`kit/SUITE.md` has no public counterpart at all); and the
reviewer's rubric scores (one rubric, one reviewer profile, pinned per run — a different reviewer is a different
instrument).

## 5. Reading a row

This reading is historical: it describes the §1 example, not the row the registry holds today.

Read the card in §1 plainly: this row builds under its own served line at 8.8 tokens a second at the mouth of the
window and 6.2 by 32k, holds a useful 98,304 tokens by the legacy four-tokens-a-second rule, clears `builder_class` on
`task_t1` alone (no `suite` object yet — this is the sibling-repository instrument, not a kit measurement), and its
`capability`/`capability_source` say its LiveCodeBench and AIME numbers match its BF16 original on the quantiser's
own card. Its `use_for` follows from exactly that: a deliverable larger than its brief, at eight tokens a second,
useful to about 98k before the read gets slow — never a claim invented past what the fields above actually hold.

A green field-by-field card is not the whole story, and reading a row means reading a stage's own grade before
trusting it. The kit's own standard suite has been run on this card against the model file the shipped `qwen35-9b-q4km-vulkan`
profile serves, which is not a reading of that row: the row was measured on the sibling-repository instrument and
carries its own task result, while this is the same file put through the kit. Every stage that counts toward the
pass ratio ran. The backend stage passed, the front end and the C++ optimisation failed, so the file stands at one
of three counted stages passed; the design note passed as well and is scored outside the count, as it is for every
row. One of three is a complete pass ratio, and a failing one: it does not clear the standard suite's bar. The run
was cut short before the three reference exercises, which are the contamination check and never enter the ratio,
so what is missing from the record is that check and not the quality score. The honest reading of a result like
that is not "close" or "nearly working". A card's `use_for` must say exactly that, never dressed up as a pass
because the other rungs read well. A row is only ever as strong as its worst rung, and the suite exists precisely
so that rung cannot be skipped or softened in the write-up.

## A managed Strata candidate

Prepare the runtime, Intel engine, tokenizer and per-window config in the
[managed Strata operating notes](../docs/src/running.md#managed-native-strata-engine-strata).
Set `A770B_STRATA_CONFIG` and `A770B_STRATA_CTX` for the temporary `strata-candidate` profile.
Run `bash harness/ladder.sh strata-candidate` for load, HTTP speed, context, depth, and kit measurements,
or `bash harness/run_suite.sh strata-candidate --stages s1-frontend` for a focused kit stage.
The managed capture labels usage `strata (managed)`. Keep the launch evidence, prepared config identity
and measured card and host settings with any candidate row.

## An attached Strata candidate

Run a kit stage against an externally managed Strata endpoint on `127.0.0.1`.

```sh
bash harness/run_suite.sh --engine strata --base-url http://127.0.0.1:PORT/v1 \
  --served-model-name ID --ctx N --stages s1-frontend
```

The kit uses the same `run` and `verify` workflow it uses for other engines. Attach checks that Strata v0.2.16
reports the requested text model loaded and that `--ctx` fits its advertised window. The kit detects authentication
by checking anonymous access before sending a key. The direct `strata_attach.py attach` and `probe` commands accept `--auth`. In unkeyed mode Strata
ignores OpenCode's placeholder bearer and the harness skips key-file creation. The usage tap records streamed
counts when present and marks missing usage as unmeasured. The capture identifies the engine as `strata (attached)`.

The optional probe takes `--checkpoint` and `--tokenizer` and checks tool calls, token counts and post-disconnect
availability. OpenCode 1.18.35 completed the attachment workflow against a deterministic fixture. The managed
B70 trial used the same health and model checks against Strata v0.2.17. Live external attachment remains
unverified. A kit run uses the same OpenCode 1 gate and does not install OpenCode. A missing binary names `local-build.sh setup-opencode --yes`. See [the operating notes](../docs/src/running.md#attaching-to-an-existing-server).
