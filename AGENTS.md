# a770-builder

Run one local Intel Arc GPU as a coding-model seat, and measure models into profiles with the profiling kit.
The Bash and Python harness serves and measures models through the engine named in each profile. The registry
supports llama.cpp (Vulkan and SYCL), vLLM, SGLang and Strata. OpenCode calls the model from a Bubblewrap sandbox.

## Commands

| Action | Command |
|---|---|
| Check the machine | `bash skills/local-build/scripts/local-build.sh doctor` |
| Serve a card | `bash skills/local-build/scripts/local-build.sh serve <card>` |
| Status | `bash skills/local-build/scripts/local-build.sh status [--repo <dir>] [--json]` |
| Pick a card | `bash skills/local-build/scripts/local-build.sh profiles` / `menu` |
| Prepare a Strata pack | `bash skills/local-build/scripts/local-build.sh strata-prep --raw-dir <dir> --plan` |
| Profile a model | `bash skills/local-build/scripts/local-build.sh qualify start --engine <llama or llama.cpp, vllm, sglang, or strata> --model <name>`, then `qualify status [job] [--json]`, `qualify result <job>`, and `qualify export <job>` |
| Validate the registry | `python3 harness/profiles.py check` |
| Test | `uv run --with pytest python -m pytest -q tests/` (real kernel OOM tests require `A770B_OOM_TESTS=1` and raise desktop notifications; some default tests also create transient user scopes) |
| Self-test | `env -u A770B_CARD_MODE -u A770B_PROFILES_FILE -u A770B_CORPUS_FILE A770B_PROJECT=$PWD bash tests/selftest.sh` |

## A profile

One row of `config/registry/<card>.<mode>.json` (e.g. `a770.display.json`) — one file per card and mode. The key is a
card identity (family-weight-quant-backend), never a window name. One best row per (task, card, category,
weight_class, backend, engine, checkpoint weight quant, checkpoint activation quant). Numbers are measured,
never copied. [catalogue.md](docs/src/catalogue.md) records what was ruled out and
[measurements.md](docs/src/measurements.md) the history.

A quant label on a GGUF is the **weight** encoding. Activations stay in the engine's working precision unless
the checkpoint itself quantises them (`checkpoint.activation_quant`; `none` on every shipped GGUF row). Looking
at `Q4_K_M` and assuming 4-bit local math is a mistake — that needs a compatible kernel on this card, which
`kernel` records only when observed. `kernel.path` and `kernel.xmx` stay `untested` until `kernel.evidence`
is a log line from this card. A speed number does not name the kernel. vLLM prints that line more often than
llama.cpp. Omitted `engine` / `checkpoint` / `kernel` means untested, not "same as `quant`". A different
checkpoint of the same model is a different row when the engine, the weight quant, or the activation quant
differs, even when the kernel is the same.

## The ladder

The default profiling step for llama.cpp, vLLM, SGLang, and Strata is `local-build.sh qualify start`.
Monitor detached jobs with `qualify status [job] [--json]`, then run `qualify result` and `qualify export`.
On the default single pass, profile, candidate, and `.strata.json` runs reuse one healthy server from `memory` into `suite`.
`qualify export` writes `<out>.todo.md` with remaining fields, warnings, and Q4S page-cache host memory beside `ram_gb_extra`.
A result holds required statistics, engine measurement switches, and confirmation flags.
The runner assigns `pass` when every non-skipped check passes with no missing statistics, and `needs-review` otherwise.
It does not add a profile. `harness/ladder.sh` runs the same rungs to debug one rung. It is not the default.

`ladder.sh` runs six rungs in order and stops at the first failure:

1. Load + VRAM (`bench_model.sh`) under the mode's cap (13.0 display / 15.3 inference).
2. Probes + 17k summary.
3. Speed (`harness/bench_http.sh`) at prompt sizes 8192, 32768, 65536 and 100000. Every admitted engine leaves the server up and calls that script. The tool is llama-benchy, called and not packaged. An older row keeps the tool name it was measured with; that number is not this one.
4. Window (`ctx_sweep.sh 8000 <far end>`).
5. Depth probe (`depth_probe.sh`) — caps `useful_ctx` when it fails.
6. Task (`run_suite.sh`) — the standard suite.

To exercise a kit stage against an externally managed Strata candidate on loopback, follow the
[Strata attach instructions](kit/PROFILE.md#an-attached-strata-candidate). For the native lifecycle, see
[managed Strata](docs/src/running.md#managed-native-strata-engine-strata).

A builder-class row is green on the task (suite at 80% or better, or a T1 pass), every probe passed, and no engine
reset. Speed and window are recorded, not gates. The useful window is the served context (`prefill-absorb-v1`).
A failed depth probe still caps it at 8,000, and an unanswered probe leaves it unset. Decode speed does not set
the window. An operator may set `A770B_ABSORB_MAX_S` to a positive number of seconds; the window is then the
deepest depth whose measured time to first token stays within that limit.

## Profiling a card the registry does not know

When qualifying models on a card that has no rows in the registry, do not measure blindly. Follow the extrapolation heuristic:

1. **Anchor**: Pick the closest known profile row (same `family` + `weight_class`, from any card). Its numbers are a baseline comparison, never copied.
2. **Densify by VRAM delta**: Compare the new card's measured VRAM cap to the anchor card. Use the anchor's `vram_gib_after_load` to gauge headroom; if more VRAM is available, choose a denser quantization.
3. **Prefer native dtypes**: Target the hardware's native tensor formats. On Xe2 (Battlemage), XMX runs native `int4`, `int8`, `fp16`, and `bf16`. Sub-4-bit formats like `int3` and `int2` require software dequantization that costs execution time — try native `int4` first. Native int4 math is not a GGUF `Q4_*` file: that file is typically weight-only, and activations stay at the engine's working precision. Confirm a kernel exists for that checkpoint on this card (or try another user's encoding of the same model) before spending a ladder; Intel Arc is not a regular NVIDIA-style optimisation target.
4. **Read the logs before you drop the family** ([running.md](docs/src/running.md#reading-logs-and-diagnosing-slow-runs)). Confirm `Vulkan0`/`SYCL0` from `bash harness/serve_compose.sh bench -- --list-devices` (that section shows how to name the backend); on Vulkan, llama-bench's `ggml_vulkan: … matrix cores:` line (capability, not the shader — Mesa on A770 and B70 reports `none` / `int dot: 1`); on SYCL, llama-bench JSON `backends` + `n_gpu_layers`. llama.cpp will not print `falling back to CPU` or a FlashInfer/Marlin kernel name. vLLM on Xe2/B70 will name `XPUwNa16LinearKernel` / `gptq_gemm`; `switch to gptq_marlin` is a CUDA warning, not a file to fetch. Same GGUF Vulkan vs SYCL far apart, or vLLM W4A16 vs GGUF K-quant, is the **file/backend**, not the model.
5. **Run ONE approximation test**: Run a single benchmark of the candidate quant using `serve_compose.sh bench`:
   `bash harness/serve_compose.sh bench -- -m /models/<model> -ngl 99 -c <ctx> -n 128`
6. **Classify**:
   - **Compute-bound**: If decode tok/s stays flat across quantizations (e.g. Q4 vs Q6), higher precision is essentially free — densify to the larger quant for quality.
   - **Bandwidth-bound**: If decode speed drops proportionally with larger weights, memory bandwidth is the bottleneck — stay at the faster quant and record the ceiling.
   - **Kernel miss**: decode in a CPU-like band while VRAM is occupied (same Q6_K, at the prompt depth of that pair: Vulkan ~5 t/s vs SYCL ~21 t/s). Try the other backend or another user's checkpoint before a ladder.
7. **Suggest next tests**: Use the classification to pick the candidate for the full ladder (`harness/ladder.sh`). Only the full ladder measurement ships a profile row.

## Submit a profile

1. Put the GGUF in a directory named by `A770B_MODELS` (or `A770B_MODEL_STORE`); `doctor` must report all ok.
2. Run `local-build.sh qualify start`, then `qualify result` and `qualify export`. Fill the exported row's `__TODO__` fields by hand. Merging the row is deliberate. Debug one rung with `harness/ladder.sh` when a result is not enough; that script is not the default.
3. Paste the row under `profiles.<name>` in the card's own file, `config/registry/<card>.<mode>.json` — a new card's
   first row creates that file, with its top-level `card` and `mode` keys — then `python3 harness/profiles.py check`
   and `python3 harness/docs_pages.py`, which rebuilds the pages in `docs/`; never edit those by hand.
4. Open a pull request whose description carries the numbers and the rows compared.

A row carries the instrument it was run on. Worked example: a row measured on `SUITE-1@1` stays `SUITE-1@1` and is not compared with a row measured on `SUITE-1@2`, because `comparable_with` matches the instrument. After a kit change, rerun before submitting a row as the current version (`SUITE-1@2`). Never relabel a finished row. Rows of both versions sit in one registry, and a rerun replaces that profile's row.

## Boundaries

### Always
- Work from a standalone clone, never the live checkout.
- Judge a local-build result by `verify <label>`, never by the model's own test line.
- Run the suite and selftest before merging a harness change.

### Ask first
- Changing the registry schema or the kit instrument (`kit/suite.json`).
- Bumping the version.

### Never
- Touch `VERSION`, `SKILL_VERSION`, or `release.sh` — `release.sh` is the only way a number moves.
- Copy a number into a profile you did not measure.
- Commit secrets, `.env`, keys, or the HF token.

## Load when needed
- `docs/src/running.md` — installing and day-to-day running.
- `docs/src/profiling.md` — qualifying a new model.
- `kit/PROFILE.md` — how a kit run becomes a registry row.
- `kit/SUITE.md` — the standard suite's stages.
- `docs/src/catalogue.md` and `docs/src/measurements.md` — rejected models and settings, and the measurement history. Current numbers are in `config/registry/`.
