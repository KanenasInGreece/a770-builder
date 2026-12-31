# Choosing and measuring a model

This page is for an operator who has an Intel Arc card running the seat (see [running.html](running.html)) and wants to know whether a model earns a profile on it, or wants to measure a card the registry does not cover yet. Measured results are on [catalogue.html](catalogue.html); the packaged coding tests are on [kit-tests.html](kit-tests.html). The step-by-step guide for an agent doing this work is [AGENTS.md](https://github.com/KanenasInGreece/a770-builder/blob/main/AGENTS.md), and the field-by-field reference for a registry row is [kit/PROFILE.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/PROFILE.md).

## Judge a candidate before downloading

A qualification costs hours of card time. Rule a candidate out on paper first.

- **Check whether it was measured already.** The [catalogue's rejected table](catalogue.html#rejected-models-and-settings) lists every model and setting ruled out, with its reason, engine, harness evidence and re-test status; the [measurement record](measurements.html) holds the details and the trials with no ruling. Do not measure a rejected model again without a new reason, such as a harness or engine change after the rejection that bears on its reason.
- **Treat a new checkpoint as a new model.** A different quantisation, encoding (GGUF, GPTQ, AWQ, AutoRound) or engine is a different row, and may need a different kernel on this card. A GGUF quant label names only the weight encoding: a `Q4_K_M` file does not run 4-bit math.
- **Confirm a kernel exists** for that encoding on your card's generation before spending a ladder. A slow run is usually the wrong file or backend, not the wrong model; [running.html](running.html#reading-logs-and-diagnosing-slow-runs) shows what the engine logs say.
- **For a card with no registry rows**, follow the anchor-and-compare method in [AGENTS.md](https://github.com/KanenasInGreece/a770-builder/blob/main/AGENTS.md#profiling-a-card-the-registry-does-not-know): pick the closest measured row as a baseline (never copy its numbers), size the quantisation to the VRAM you have, prefer the card's native formats, and run one approximation benchmark before choosing what to climb.
- **Account for host memory.** A mixture-of-experts file served with experts in system memory (`--n-cpu-moe N`) holds gigabytes of RAM beyond the card. The only host-memory check before a load is the `A770B_MIN_AVAIL_MB` page-cache floor, which cannot refuse a load whose weights will not fit in RAM. Check free memory first, and keep builds and other memory-heavy work off the machine while it runs.
- **Read the model's own card** for its recommended sampling line, its reasoning mode and its published benchmark numbers. Those go into the row as quoted values, never re-measured.

## Getting and storing weights

Download and placement are covered in [running.html](running.html#downloading-and-placing-weights). Two points matter for profiling:

- The speed, window and depth measurements need `tokenizer.json` or `tokenizer_config.json` in the model's directory or in `A770B_TOKENIZER_DIR`. Without one the ladder stops at rung 2. For a bare GGUF, `qualify` takes it only from `--tokenizer` or `A770B_TOKENIZER_DIR` and refuses to start without one.
- Check free disk space before downloading. The sandboxed model never sees the weights directory, so weights can stay on a read-only share the server can read.

## The speed screen

Before the full qualification, take one llama-benchy reading of the candidate. llama-benchy is called over HTTP with `uvx`, not packaged.

- For a profile already in the registry: `bash skills/local-build/scripts/local-build.sh bench <profile> --pp 8192` serves it and runs [harness/bench_http.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/bench_http.sh) (128 generated tokens, depth 0, three runs). `--dry-run` prints the command without touching the card.
- For a server that is already up: `bash harness/bench_http.sh --base-url http://127.0.0.1:PORT --served-model-name NAME --tokenizer /path/to/model --pp 8192`.
- For a bare GGUF with no row, rungs 1 and 2 of the ladder are the screen: the load, then one llama-benchy call at 8,192 tokens (or the largest standard size the window holds). The ladder stops there if either fails.

To compare backends on the same file, a one-shot llama-bench in the container is `bash harness/serve_compose.sh bench -- -m /models/<file.gguf> -ngl 99 -c <ctx> -n 128`, run with the server stopped.

Speed alone disqualifies nothing in the harness: speed and window are recorded, not gates. A candidate is out when:

- it does not load, or the serve script stops it over that engine's VRAM limit (see [running.html](running.html#required-host-settings): the threshold depends on the engine). Check the measured post-load and peak VRAM against the budget for this card and mode yourself; missing VRAM telemetry, allowed only on a card that draws no desktop, leaves memory fit unmeasured;
- the benchmark call fails, or no standard prompt size fits the served window;
- the kernel log (`journalctl -k`) shows a GPU engine reset at any point. The ladder does not stop the server for you on a reset; you must watch for it. If long prefill slows with position or the engine resets, try the llama.cpp model again with flash attention off before judging it, since flash attention is a per-family condition on Intel Arc: pass the bare GGUF with an explicit context, `bash harness/ladder.sh <file.gguf> --ctx N --extra '-fa off' --kv-v f16`. The ladder refuses `--extra` and `--kv-v` beside a registry profile name;
- a cancelled request takes the card down. Run [harness/cancel_repro.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/cancel_repro.sh) (five rounds by default, without the card lock) once per model by hand, outside the ladder, only against an idle, dedicated test server whose `/health` returns `"ok"` (not Strata), especially on a card driving a desktop;
- a later stage fails, as listed below.

## Profiling with `qualify`

`local-build.sh qualify` is the way to profile a model on llama.cpp, vLLM, SGLang or managed Strata. It runs the measurements below as a detached job that continues after the caller exits, and leaves facts for a person to judge. It never adds a profile.

```text
bash <skill-dir>/scripts/local-build.sh qualify start --engine <llama|llama.cpp|vllm|sglang|strata> --model <name> [options]
bash <skill-dir>/scripts/local-build.sh qualify status [job] [--json] | list
bash <skill-dir>/scripts/local-build.sh qualify wait <job> [--timeout <s>] | result <job> [--json] | stop <job>
bash <skill-dir>/scripts/local-build.sh qualify export <job> [--out <file>] [--allow-incomplete]
```

### What to name

- **A registry profile name**, on any of the four engines. The row supplies the context, KV types, engine flags and thinking settings, and an option that disagrees with the row is refused.
- **A GGUF file with no row** (llama.cpp only): a file under a directory in `A770B_MODELS` or `A770B_MODEL_STORE`, found by file name, with `--ctx`, a tokenizer (`--tokenizer` or `A770B_TOKENIZER_DIR`) and a backend (`--backend vulkan|sycl` or `A770B_SERVED_BACKEND`). `--kv`, `--kv-v`, `--extra`, `--reasoning` and `--reasoning-budget` set how it is served.
- **A candidate manifest** (`--candidate <manifest.json>`) on any engine: a JSON object with `engine`, `model` and `ctx`, plus optional serve or metadata fields. It requires no pre-measured fields and builds a temporary profile inside the job. It cannot be combined with `--profiles-file` or be a symlink. vLLM and SGLang need `kv`, `tool_parser`, and `quant` (or `config.json` `quantization_config.quant_method`); SGLang always needs `reasoning_parser`, and vLLM needs it when reasoning is on.
- **A direct non-GGUF path with `--ctx`** (no `--candidate` or `--profiles-file`): a local `.strata.json` config for `strata`. For `vllm` and `sglang` directories, use `--candidate <manifest.json>`.
- **A registry-format file** passed with `--profiles-file` outside the checkout.

`--engine llama` is recorded as `llama.cpp`.

Other options: `--stages a,b` selects kit stages, `--refs-repeat N` repeats the reference exercises, `--absorb-max-s N` sets a prefill limit on the [usable window](#the-usable-window), `--skip-window`, `--no-suite` and `--fit-only` leave measurements out (a fit-only report says on its first line that it is not a quality pass), `--dry-run` prints the plan and starts nothing, and `--foreground` runs without detaching.

### Before and during the run

- `start` refuses while the card lock is held or a run is in flight.
- It also checks the usable window (served context less the output limit) against the kit prompt: `A770B_QUALIFY_KIT_PROMPT_TOKENS` when set, else the opening prompts of the selected stages counted with the tokenizer, which includes a reference exercise only when `--stages` names it. A kit prompt above the usable window is refused, with no margin added, and so is a run with no figure at all; `--fit-only`, `--no-suite` and `--dry-run` are not refused.
- A row's recorded `requests.max_prompt_tokens` never refuses. It is reported, and it admits the run when there is no kit figure. The report's check `usable-window-holds-kit` is `unknown` when the run was admitted on that recorded peak and the peak is above the usable window.
- The job runs as a systemd user unit where available, otherwise as a detached process.
- It checks for free space (2 GiB on `A770B_DATA`, `A770B_QUALIFY_MIN_FREE_GIB`) and the engine's image or runtime, serves the model, and runs a tool-call smoke test. It then measures speed, the window sweep, and the depth probe. On the default single pass, profile, candidate, and `.strata.json` runs reuse the healthy server across `memory` and `suite`. They stop it once after `suite`. With `--refs-repeat` above 1, `run_suite.sh` stops owned servers between passes. Bare GGUF runs still stop before `suite`. A model that does not load ends the job; a later measurement that fails is recorded and the run goes on.
- While the kit runs, a watchdog stops a stage that repeats the same prose without editing for 15 minutes. On llama.cpp and vLLM it also stops a stage that has a request in flight with no engine output and no token counter moving for 10 one-minute polls. A stage that keeps progressing without an edit is stopped only when you set `A770B_WATCH_BACKSTOP_S`. A driver or engine error in a container log ends the suite. A long stage by itself is only logged. On SGLang and managed Strata only the repeated-prose rule stops a stage, except that an `A770B_WATCH_BACKSTOP_S` set below 1800 s can also stop a stage in the first 30 minutes. SGLang's container log is still scanned for driver and engine errors, and Strata's logs are not scanned.
- Two other things still end work when no time limit is set: `setup-opencode --yes` stalls a download of the pinned OpenCode after 180 s with nothing received, and, while a container loads, 150 polls in a row on which docker cannot report the container's state. A run does not download OpenCode.
- `A770B_QUALIFY_PRE` and `A770B_QUALIFY_POST` name optional executables for another service that shares the card; each receives the job directory. A failing pre-hook fails the job before it uses the card, and the post-hook runs whenever the pre-hook was started: after success, failure and a stop. If the pre-hook never started, the post-hook does not run and the check `post-hook-ok` is `skipped` with reason `not-run`. Keep both hooks outside the checkout.
- A job on managed Strata that falls below the host-memory floor ends as a floor stop, which is not graded as a model failure.

### Reading the result

The job lives in `$A770B_DATA/qualify/<job-id>/`, a directory of mode `0700` with files of mode `0600`: `job.json` holds the inputs and resolved serve arguments, `status.json` the phase, and `result.json` and `report.md` the same facts. Every speed and memory figure names the context or prompt depth it was measured at. `qualify status [job] [--json]` prints a concise human summary by default and JSON with `--json`. `qualify result <job>` prints the report and exits `0` for a finished job, `3` while it runs and `4` when it failed, was stopped or was lost. `--json` prints the full record instead; those running and finished codes apply without `--json`, which exits `4` while `result.json` does not exist yet, including while the job runs. `wait` has no time limit unless `--timeout` is given; it exits `0`, `4`, or `124` when that limit expires. A hung load or reply does not end by itself: see [running.html](running.html#ending-a-hung-load-or-reply).

The report holds named checks, depth-tagged measurements, confirmed measurement switches, and the instrument. Its verdict is `pass` when every non-skipped check passes and all required statistics exist. Flags `--fit-only`, `--no-suite`, and `--skip-window` always yield `needs-review`. A missing hook record marks `post-hook-ok` as `unknown`. A statistic the engine cannot give is `unknown` with a reason, never zero. How the runner treats keys, links and the environment, and what `qualify stop` will signal, is on [security.html](security.html#qualification-jobs).

### Exporting a row

`export` writes `profile-row.json` and `profile-row.json.todo.json` into the job directory. With `--out <file>`, which must be outside the project, it writes `<file>` and `<file>.todo.json`. It also writes `<file>.todo.md` summarizing Q4S page-cache memory beside `ram_gb_extra`, remaining fields, warnings, and three disposition choices. `export` refuses when a required statistic is missing; `--allow-incomplete` writes the row anyway and lists what is missing. The row is checked against the registry's rules on a scratch copy.

- **The row carries** the model's file or directory name, serve settings, measured VRAM, host buffers, speed (measurement options only), far end, and delivered speed. It also carries [request figures](kit-tests.html#running-the-kit), the depth probe, kit stages, totals, measured tasks, useful window, and instrument. Missing boolean `conformance` values are mapped from `conformance_exit`. Supplied metadata (such as `params_b`, `quant`, `family`, `source`, or `capability`) is preserved and omitted from the todo list.
- **You write** the fields left as `__TODO__` and those the todo file lists, such as the source, quantisation, sampling, `use_for` and published capability numbers.
- **Check by hand** `thinking`, `output_tokens`, `checkpoint` and `kernel`: an export does not copy them, so keep them from the existing row when you replace a measurement.
- **`artifact`, `engine_tested` and `image_options`** are copied when serve evidence confirms them, and omitted with a todo warning otherwise. The shapes are in [kit/PROFILE.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/PROFILE.md). `artifact` needs every listed file's path, size and SHA-256 in the evidence's weight hashes. For Strata configs and rows with `artifact.files`, `qualify` attaches asset hashes onto its own evidence copy using the hash cache. `engine_tested` needs the evidence build or version to match `build`. Managed Strata records `build` from audited release pins and falls back to `source_commit`. A row commit is checked against `commit` or `source_commit`, and shorter matching prefixes pass. On Strata, a missing commit fails confirmation. `base_digest` is copied with the object and is not compared with the image id. An image built without git history prints build `1`, which does not confirm `b12815` even when the commit matches. `image_options` is copied when the evidence's applied options match the row. At serve time the image order on [running.html](running.html#engine-recipes) applies; the export records what the evidence says was applied.
- vLLM and SGLang print no host-buffer figure, so their rows omit `ram_gb_extra`. Strata rows have no `flash_attention`.

## The measuring ladder

[harness/ladder.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/ladder.sh) runs the measurements as six rungs in the foreground and stops at the first failure. Use it to debug one rung, to score the reviewer axes, or to measure an environment-only candidate such as `strata-candidate`. It takes a registry profile name, or a bare GGUF with `--ctx` for a model with no row yet. Its flags and the commands in order are in [AGENTS.md](https://github.com/KanenasInGreece/a770-builder/blob/main/AGENTS.md#the-ladder); `--dry-run` prints every rung's command and writes nothing. Under `A770B_SWITCH=never`, or when the seat file exists and cannot be read, the ladder refuses before that dry-run and before rung 1. Nothing is started.

| Rung | What it measures | Stops the ladder when |
|---|---|---|
| 1. Load | VRAM after load at the target window; host memory sampled from here on | the server does not start, or the serve script stops it over the engine's VRAM limit |
| 2. One speed call | one llama-benchy reading | the call fails, or no tokenizer is found |
| 3. Standard speed | llama-benchy at each of 8,192, 32,768, 65,536 and 100,000 tokens that fits within `ctx - 1024`, against the server left up | a requested depth fails or is missing. Skipped for a bare GGUF, which has no row yet |
| 4. Window | [harness/ctx_sweep.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/ctx_sweep.sh) at 8,000 tokens and the far end: prefill, decode, time to first token, VRAM peak and kernel resets | any point gets no answer, lands outside its tolerance, or reports no rate |
| 5. Depth probe | [harness/depth_probe.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/depth_probe.sh) at the far end: three questions about a detail planted about 85% of the way into the prompt | fewer than two of three are answered correctly, or the server never answers |
| 6. Task | the standard suite through [harness/run_suite.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/run_suite.sh) (see [kit-tests.html](kit-tests.html)) | the suite exits with an error |

The far end is 100,000 tokens, or less when the served window cannot hold that plus the reply. The sweep and the probe size prompts in real tokens from the tokenizer and read the generated corpus from [kit/corpus.py](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/corpus.py). The far end recorded is the token count the server reports, not the number asked for.

The ladder writes one results file holding every rung's numbers, including a failed or skipped rung, and prints a registry row to paste. Pass `--reviewer <profile>` to score the suite's reviewer axes with a different model; the harness refuses a reviewer that resolves to the builder's own weights.

### Attached servers and Strata

The speed, sizing and depth tools also measure a server that is already up:

```text
bash harness/bench_http.sh --base-url http://127.0.0.1:PORT --served-model-name NAME --tokenizer /path/to/model --dry-run
python3 harness/prompt_budget.py fit --corpus "$A770B_CORPUS_FILE" --target 8192 --out prompt.txt --url http://127.0.0.1:PORT --tokenize openai --model NAME --tokenizer /path/to/model
bash harness/depth_probe.sh 8192 --base-url http://127.0.0.1:PORT --tokenize openai --model NAME --tokenizer /path/to/model
```

The tokenizer is a model directory or a Hugging Face id, never the served name. An SGLang ladder starts its own server from `compose/b70-sglang.yaml`. `qualify` takes no server address: it starts the profile's server, or reuses one already serving that profile.

For Strata, prepare the runtime as described in [running.html](running.html#managed-native-strata-engine-strata). A Strata row, in the registry or in a `--profiles-file`, goes through `qualify`; for the other ways, follow [kit/PROFILE.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/PROFILE.md#a-managed-strata-candidate) for a managed candidate or [its attached section](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/PROFILE.md#an-attached-strata-candidate) for an external endpoint. A managed Strata ladder holds one server through every rung, so it refuses `--reviewer` and refuses engine flags in `--extra` (they belong in the prepared config). For an attached endpoint, run the probe once before any long prompt, and run the sweep and the depth probe only after it passes. The probe exits `0` when every check passed, `1` when one failed, and `3` when none failed but one was not judged. The probe counts the tokens with the local tokenizer before it sends anything, so both `--tokenizer` and `--checkpoint` are required; with a key it also checks that a request without one is refused. It then makes a tool call and its follow-up, disconnects once it sees generation, tries a fresh request, and compares the server's prompt token count with its own (`--count-slack` is the allowance). Its evidence records the tokenizer and response shapes, no returned text. It cannot show that the server cancelled the abandoned request or freed its slot; that needs separate evidence. The abort check is judged only against `--abort-timeout`; without it the probe records how long the follow-up after a disconnect took, leaves that check unjudged and does not pass:

```text
python3 harness/strata_attach.py probe --base-url http://127.0.0.1:PORT/v1 --model NAME \
  --tokenizer /path/to/checkpoint --checkpoint REPO@REV --abort-timeout S [--post-timeout S] \
  [--auth auto|key|none] [--evidence FILE]
```

### Host memory during the ladder

The results file's `conditions` block records the configured `MemAvailable` floor, VRAM cap and card mode, continuous RAM and swap samples, and the serving process's cgroup v2 limits and charge when its process is known. These describe the machine during the run; they do not set the model's RAM need or replace `ram_gb_extra`, which comes from the engine's own log. In a kit run of a managed server, `A770B_SERVING_PID` may point at the real server process inside the selected container; any other process is refused with a warning, and it is ignored with `--base-url`.

### Speculative decoding

Qualify each speculative method for the exact checkpoint, engine build, backend and card. Record the draft method and settings, the hardware and memory limits, and the workload. Where the same configuration runs without speculation, compare against it on prefill, decode at representative depths, peak VRAM and host RAM, stability, useful window and kit results. A profile publishes only settings that were measured this way.

## The usable window

Every file the model reads lands in the server's window, beside the client's opening request. A window that loads is not necessarily usable: replies can grow too slow, or details deep in the prompt can be lost, well before the served limit. `useful_ctx` is what a caller compares a brief's file sizes against when choosing a profile, so it decides which work a profile can take.

Under the current rule, `prefill-absorb-v1`, the useful window is the served context, with three limits:

- a failed depth probe caps it at 8,000 tokens;
- an unanswered probe, or a sweep that could not measure the far end, leaves it unset;
- when a prefill limit is set (`--absorb-max-s` for `qualify`, `A770B_ABSORB_MAX_S` for the ladder), it is the deepest measured depth whose time to first token stays within that limit.

Decode speed is recorded and does not set the window. For a row with no `useful_ctx_rule`, keep its recorded `useful_ctx` and read its `use_for` and `evidence` for the measurement basis.

## What makes a profile

A profile is one row of `config/registry/<card>.<mode>.json`, one file per card and mode. It binds the model file, engine, backend, launch settings, memory use, useful window, speed and coding results into one record of what was measured. [kit/PROFILE.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/PROFILE.md) says which measurement fills each field and what it compares with outside this project. In outline:

- **Sampling.** OpenCode sends its own temperature, which overrides the server's flags, so a row's `sampling` line is served in `extra` and its `temperature` and `top_p` are also rendered into the client's agent block. A row without one was measured with the client's default.
- **Measured fields** that `qualify` or the ladder writes: VRAM after load, host buffers where the engine prints them, speed, useful window, depth probe, suite results.
- **Identity and judgement fields** a person writes: source, family, architecture, quantisation, sampling, card, backend, `measured_on`, the task class, `use_for`, and the maker's published `capability` numbers.
- **Optional evidence fields**: `engine`, `checkpoint` and `kernel`. Omitted means untested, not the same as the quant label. `kernel.path` and `kernel.xmx` stay `untested` until `kernel.evidence` quotes a log line from your card; a speed number does not name a kernel.
- **Computed when read**, never stored: `builder_class` (the suite at 80% or better of its counted stages, or a passed `task_t1` on an older row with no suite) and `comparable_with` (rows sharing the same `instrument` and `measured_on`).

The registry keeps one best row per task, card, category, weight class, backend, engine, weight quantisation, activation quantisation and `ram_gb_extra`. Numbers are measured, never copied from another row or another card.

## Submitting a profile for your card

1. Check the [catalogue](catalogue.html) and the [measurement record](measurements.html) for earlier trials of the same file on your card.
2. Confirm your card is defined in [config/cards.json](https://github.com/KanenasInGreece/a770-builder/blob/main/config/cards.json), or in `${XDG_CONFIG_HOME:-~/.config}/a770-builder/cards.local.json` when it is not a shipped id, and selected for builder use (`A770B_CARD`, and `A770B_CARD_ROLE=builder` for a card filed under another role). Put the weights in a directory named by `A770B_MODELS` or `A770B_MODEL_STORE` and resolve every host, device, memory and seat failure `local-build.sh doctor` reports. For the first row of a known card and mode, the `MISSING registry` line is expected. `python3 harness/cards.py propose` prints a cap for a local card and writes nothing. `--mode inference` accepts a display reserve of zero and refuses any other reserve. `detect` does not read a PCI BAR and does not treat it as a VRAM size. When the size is unverified it names the missing input and the next command. Each unverified shipped card names `set A770B_CARD=<id> for <bdf>`, and adds `A770B_CARD_ROLE=builder` when that card's role is not builder. An unknown PCI id still names `python3 harness/cards.py propose --card <id> --mode inference --total-gib <GiB> --idle-gib <GiB>`. A lone `nvtop` row with no bus id is used only when it is the only Intel-named row and no Intel display device sits at `0000:00:02.0`. Sysfs shows the vendor, the class and that address without raised privileges. It does not show a dedicated size once `mem_info_vram_total` is absent, and a row with no bus id cannot be tied to one device while that display device is present.
3. Run [`qualify`](#profiling-with-qualify), watching the kernel log throughout. It takes the card for hours and stops the servers it started, so schedule the interruption and restore the previous profile afterward if needed.
4. Read the report, then review each captured patch and the verification record the kit produced for that stage. Do not run a bare `local-build.sh verify <label>` over a kit label: it uses the default seat and replaces the stage's own verdict files before it checks anything. For an independent replay, keep the original results, rebuild that stage's seat and grader settings, and use a separate label. A reviewer that did not build the change can read a capture with [briefs/REVIEW-prompt.md](https://github.com/KanenasInGreece/a770-builder/blob/main/briefs/REVIEW-prompt.md) as the prompt.
5. If it earns a profile, [export the row](#exporting-a-row) and put it under `profiles.<name>` in `config/registry/<card>.<mode>.json`. A new card's first row creates that file, with top-level `card` and `mode` keys. Fill every `__TODO__` and todo-file field, then run `python3 harness/profiles.py check`. The row keeps the [instrument](kit-tests.html#kit_version-and-comparability) it was measured on.
6. If it is ruled out, add a row to the rejected table in [docs/src/catalogue.md](https://github.com/KanenasInGreece/a770-builder/blob/main/docs/src/catalogue.md) (checkpoint or setting, card, observed reason, engine and build, harness evidence, re-test status) and put its measurements and history in [docs/src/measurements.md](https://github.com/KanenasInGreece/a770-builder/blob/main/docs/src/measurements.md), linked from that row. A trial with no ruling goes in the measurement record only.
7. Open a pull request whose description carries the measurements and the rows compared.

Never put a number in a row that you did not measure. Ask before changing the registry schema or the kit's tests and graders. Do not edit `VERSION`; only the release script moves it.

### Reproducing an older row

Rows whose `instrument` begins `seat:` were measured on an earlier task instrument against a pinned clone of the [Shared Memory](https://github.com/KanenasInGreece/Shared_Memory) repository at commit `3c8e2bb`. They are comparable only with each other, never with a kit row. The number of tests a model wrote for that task is its own choice, not a score: compare PASS, PARTIAL or FAIL and the wall time. To reproduce one, make a clean, disposable clone of that repository at that commit the seat (`A770B_SEAT`) and run:

```text
PROFILE=<profile> bash harness/run_one.sh <new-label> <file.gguf> <ctx> [extra llama-server args]
```

[harness/run_one.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/run_one.sh) runs the probes and the single task in `A770B_TASK_BRIEF` (by default `briefs/T1-sanitize-entity-tests.md`), stops if the sanity gate fails, and writes its results under the new label. On that instrument, [briefs/T2-read-a-large-file.md](https://github.com/KanenasInGreece/a770-builder/blob/main/briefs/T2-read-a-large-file.md) is an optional reading task for a model meant to hold large files, and the five units in [briefs/suite/](https://github.com/KanenasInGreece/a770-builder/tree/main/briefs/suite) are a separate check for a builder-class candidate.
