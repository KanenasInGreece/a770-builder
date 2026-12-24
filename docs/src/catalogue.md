# Catalogue

This page lists every measured profile, the inference engines and backends they run on, and what you need to know to run particular combinations. How a model is measured is on [profiling.html](profiling.html); the coding tests behind the task results are on [kit-tests.html](kit-tests.html); installing and serving is on [running.html](running.html).

## Measured profiles

<!-- generated: catalogue -->

The table is generated from the registry files in [config/registry/](https://github.com/KanenasInGreece/a770-builder/tree/main/config/registry), one file per card and mode. The registry is the only source of these numbers; when this page and a registry file differ, the registry is right. The measurements a current row replaced are on [measurements.html](measurements.html#replaced-measurements-of-current-profiles).

## How to read a row

Every number names the context or depth it was measured at, because the same model on the same card behaves differently at 8,000 tokens and at 100,000.

- **Card and mode.** The card the row was measured on, and whether that card also drew a desktop (`display`) or nothing else (`inference`). A row is a property of that card, mode, engine, build and file, not of the model in general.
- **Profile.** The name you pass as `--profile`.
- **Model.** The exact weight file, directory or prepared config served. A different quantisation or encoding of the same model is a different row.
- **Window (useful).** The context the server was started with, then the useful window in thousands of tokens: the depth a caller can count on. A row that carries `useful_ctx_rule` follows the rule on [profiling.html](profiling.html#the-usable-window). A row without it keeps the value it was measured with: on the A770 rows, the legacy rule: the deepest point where decode stays above four tokens a second, capped by a failed depth probe; on the B70 rows, the basis the row's `use_for` or `evidence` states (the served window, or the deepest depth the sweep measured).
- **VRAM at served context.** The sample recorded in `vram_gib_after_load` at the window named: usually the after-load reading, though the column can be a start sample or a higher one (on `flashnext-ram24` it is already the 31.19 GiB sweep peak, with the 27.31 GiB start-gate sample in `evidence`). Prompt use can be several GiB above a start sample, and each engine has its own startup threshold ([running.html](running.html#required-host-settings)), so check the row's measured prompt peak and the engine's threshold when sizing a run.
- **Decode / prefill at 8k.** Tokens per second at an 8,192-token prompt. A dash means that pair was not measured, not that it was zero.
- **Decode / prefill at far end.** The same pair at the deepest prompt the row's window sweep measured, with that depth named.
- **Measured on.** The card, engine and backend, and the build where the row records one.
- **Instrument.** The task test the row was graded on, with its version. What makes two rows comparable is on [kit-tests.html](kit-tests.html#kit_version-and-comparability).

Rows whose instrument begins `seat:` were graded on an earlier single-task instrument, not the kit; their task results compare only with each other. `bash skills/local-build/scripts/local-build.sh profiles --name <profile>` prints a row's full card, including `use_for`, `evidence`, `fit`, `sampling`, the kernel evidence where measured, and the computed `builder_class` and `comparable_with`. Field meanings are in [kit/PROFILE.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/PROFILE.md).

## Filters

The generated page offers five filters:

- **Card target**: show only the card and mode you serve, since a row measured on another card says nothing about yours.
- **Engine**: show rows for an engine you have installed, or compare engines on the same card.
- **Model name**: compare every checkpoint and encoding of one model across cards and engines.
- **Profile id**: find the row behind a name an agent or brief already uses.
- **Served context**: filter by the window the server is started with, then check each row's `useful_ctx` against the files your brief names plus the client's opening request; the two often differ.

## The bar a profile must clear

A row is builder-class when its task test is green: the kit suite at 80% or better of its counted stages (in practice all three, see [kit-tests.html](kit-tests.html#what-a-pass-does-not-tell-you)), or, for a row on the earlier `seat:` instrument with no suite, a passed single task. Speed and window are recorded, not gates; equal-quality rows are compared on them. `builder_class` is computed when a row is read, never stored.

The person adding a row also checks what the computation cannot: every probe answered, and no GPU engine reset anywhere in the ladder. A reset is disqualifying whatever the other numbers say. The full submission steps are on [profiling.html](profiling.html#submitting-a-profile-for-your-card).

## Cards

[config/cards.json](https://github.com/KanenasInGreece/a770-builder/blob/main/config/cards.json) holds each card's PCI id, total VRAM, `nvtop` match string, generation, native XMX formats and device selectors. A machine may add a card in `cards.local.json`; that card is not part of this published catalogue. The registry has rows for the Arc A770 (Xe1, DG2) in both modes and the Arc Pro B70 (Xe2, Battlemage G31) in inference mode. The Arc B580 is filed as an encoder card; it serves as a builder only with `A770B_CARD_ROLE=builder`, and it has no measured rows.

## Engines and backends

A profile's `engine` is the process that loads the checkpoint; its `backend` selects how the harness starts it. Setup for each is on [running.html](running.html#getting-weights-and-engines). A slow run is usually the wrong file or backend for the card, not the wrong model; [running.html](running.html#reading-logs-and-diagnosing-slow-runs) shows what each engine's log says.

### llama.cpp, Vulkan backend

- **Offers:** GGUF files on any Intel Arc card through Mesa, in the official `full-vulkan` container ([compose/a770-vulkan.yaml](https://github.com/KanenasInGreece/a770-builder/blob/main/compose/a770-vulkan.yaml)).
- **Cards:** the A770 in both modes (the A770 also has a measured SYCL profile, below), and one B70 row.
- **Watch for:**
  - `GGML_VK_DISABLE_COOPMAT=1` is the default because cooperative-matrix shaders freeze the A770. The `inkling2-mini-iq4nl-vulkan` row unsets it through the harness, and a value you set yourself still wins on that path. The measurement image's wrappers unset the variable unconditionally, so a value you set does not survive there. Mesa reports `matrix cores: none` on both the A770 and the B70, so unsetting the flag does not promise an XMX path; measure it per card and image.
  - Flash attention is a per-family condition. Every Gemma 4 measured on the A770 with flash attention on collapsed on long prefill and reset the GPU; with it off the same weights ran clean. Without flash attention llama.cpp cannot quantise the V cache, so such a row runs V at `f16`. A new family is tried both ways before its numbers are believed.
  - On the A770, decode on the 27B Qwen files is compute-bound: in the llama.cpp b10805 measurements it was the same across the IQ2_XS, IQ3_XXS and IQ3_S files and across `q4_0`, `q4_1` and `q8_0` KV, so a denser file costs no decode speed.
  - On the B70, a Vulkan screening run of the Qwen3.8-27B UD-Q6_K file was slow at its measured prompt depth (see [measurements.html](measurements.html#supplementary-measurements-of-adopted-profiles)). Compare both backends at the same depth before attributing a difference to the kernel, and before writing a family off.

### llama.cpp, SYCL backend

- **Offers:** the oneAPI / Level Zero build in the `full-intel` container ([compose/a770-sycl.yaml](https://github.com/KanenasInGreece/a770-builder/blob/main/compose/a770-sycl.yaml)). On the A770 it is markedly faster than Vulkan on the same file, above all in prefill.
- **Cards:** the A770 (inference mode) and the B70.
- **Watch for:**
  - Serve the CA-refreshed build named in `compose/a770-sycl.env.example`, never the base digest; the trust gate refuses it ([security.html](security.html)).
  - SYCL prints no `matrix cores:` line. The CPU backend always loads beside it; that is not CPU decode. llama-bench JSON (`backends`, `n_gpu_layers`) is the proof the GPU ran.
  - On the A770, the September 2026 measurement found the SYCL server segfaulting on windows above 100,000; the current SYCL row serves a larger one ([measurements.html](measurements.html#a770-qwen38-27b-iq3s-sycl-2026-09-13-and-2026-09-15)).
  - A row's `measured_on` can name a newer llama.cpp build than the base image the envelope example names ([below](#qwen38-27b-ud-q6_k-on-sycl-b70-qwen38-27b-udq6k-sycl)).
  - On the B70, an earlier SYCL build selected XMX GEMM for Inkling 2 Mini and failed during a 24k-token prompt at a `GET_ROWS` kernel integer-range limit. A b12815 screening on 2026-11-30 served it at 65,536 tokens and measured an 8k prompt far slower than Vulkan; it did not repeat the 24k prompt (see [measurements.html](measurements.html#trials-without-a-rejection-ruling)).

### vLLM

- **Offers:** safetensors checkpoints with native Intel XPU kernels (GPTQ and AutoRound W4A16, EXL3 through the `vllm-exl3` recipe) in the Intel LLM Scaler container ([compose/vllm.yaml](https://github.com/KanenasInGreece/a770-builder/blob/main/compose/vllm.yaml)). Its log names the kernel it selected, which llama.cpp does not. How a serve picks its image, and which recipes have not had a full build from public sources, is on [running.html](running.html#engine-recipes).
- **Cards:** the B70 only. The Intel XPU build refuses Xe1 (A770) hardware, and GGUF files are not supported on XPU.
- **Watch for:**
  - A row must name its quantisation and tool-call parser. A reasoning parser or reasoning mode of `auto` is refused, because a log line naming a parser does not turn it on.
  - On Intel XPU, AutoRound W4A16 is the working vLLM checkpoint. A "switch to gptq_marlin" warning is NVIDIA advice; do not chase a Marlin flag or file.
  - Serve the CA-refreshed image, never the pinned base digest.

### SGLang

- **Offers:** expert-offloaded EXL3 serving with host-RAM tiers, from the [qwen38-flash-next-b70-offload](https://github.com/sybil-solutions/qwen38-flash-next-b70-offload) recipe, in [compose/b70-sglang.yaml](https://github.com/KanenasInGreece/a770-builder/blob/main/compose/b70-sglang.yaml). The project ships no SGLang image. `engine build sglang` can build one ([running.html](running.html#engine-recipes)).
- **Cards:** the B70.
- **Watch for:**
  - The container holds tens of gigabytes of host RAM by design (the row's `ram_gb_extra`), and the envelope sets the measured memory, swap, shared-memory and CPU limits. Keep other memory-heavy work off the machine.
  - The DRM nodes are bound at their own paths; remapping onto `card0`/`renderD128` is refused. Keep `EXL3_NVTIER_NO_VICTIM=0`; serve refuses `1`.
  - Tool and reasoning parsers must be named explicitly; `auto` is refused.

### Strata

- **Offers:** a native SYCL engine for tiered device-and-host execution of large mixture-of-experts GGUFs (experts mirrored in pinned host RAM) and native `.strata` Q4S checkpoints (experts mapped via the OS page cache). The harness runs it managed on the host, or attaches to an external loopback endpoint. `engine build strata` installs the default tested pin `v0.2.38`, while `v0.2.23` remains selectable in `tested_builds` ([running.html](running.html#engine-recipes)).
- **Cards:** the measured profiles are on the B70. An A770 16 GB has been tried and has no profile.
- **Watch for:**
  - One request at a time (`parallel` 1). Engine flags belong in the prepared JSON config, never in `extra`.
  - The harness runs a pinned tested terminal version (`v0.2.38` by default, `v0.2.23` retained in `tested_builds`) and refuses configs that leave the card or the engine choice to the terminal ([running.html](running.html#managed-native-strata-engine-strata)).
  - The Level Zero selector must be the single indexed device matching the builder card; ambient Level Zero and SYCL filters must be cleared ([running.html](running.html#managed-native-strata-engine-strata)).
  - Strata's own Intel guide calls for `--spec 2` or higher with native IQ packs; a draft setting is part of the measured configuration.
  - Pinned host memory comes out of system RAM, so set the host `MemAvailable` floor and run under a memory scope with a hard limit.
  - On an A770 16 GB with a 30 GiB host, one trial of a 55 GiB IQ1_M model needed 19.45 GiB of experts pinned in host memory with `STRATA_VERIFY_NO_HOST=1`. Managed Strata stops the server when host `MemAvailable` falls below `A770B_MIN_AVAIL_MB`; it fell to 5.6 GiB here, and the trial set 2048, below the 20000 default. Swap in use reached 1.8 GiB (6.3 GiB in an earlier run without the kit), and the engine warned that no VRAM was free. It decoded about 5.5 tokens a second and passed two of the three counted kit stages ([measurements.html](measurements.html#trials-without-a-rejection-ruling)).

## Operating notes for particular combinations

These are what you need beyond the registry row to reproduce a profile.

### Gemma 4 E4B on the A770 (`gemma4-8b-e4b-q4km-vulkan`)

Serve with flash attention off and V at `f16`. Ask it precise questions about a passage, not to recall a whole file: asked for "three other functions" from a long prompt, it blended real names with names that do not exist, and at 120k it misread a number. Asked to index every definition of a 6,300-line file, it paged through 60% and got 34 of 40 names right; the 9B paged through all of it and listed constants instead of definitions. Neither profile indexes a large file. On multi-file shell edits it made one edit of three and reported all three done.

### Qwen3.8-27B GSQ-RCO on the A770

- Check the row's `thinking` field. The 27B's inference rows are served with no reasoning budget, so a reply is limited only by the client's output limit; the display row carries a budget. In an earlier trial an unbudgeted 27B spent over 15,000 tokens in one reply and never reached a tool call.
- Keep `-ub 512`. `-ub 1024` gave four percent more prefill for 0.34 GiB more peak VRAM; `-ub 2048` exceeds the inference cap.
- The display-card IQ3_S trial was a separate measurement, and its peak during prefill exceeded the stated post-load cap ([measurements.html](measurements.html#supplementary-measurements-of-adopted-profiles)). Use the published profile for its named artifact. Measure a different artifact and its peak on your card before relying on it; `profiles --served` shows an override but does not measure it.
- Speculative decoding lost throughput on the A770 (see [measurements.html](measurements.html#a770-speculative-decoding)).

### Inkling 2 Mini IQ4_NL on the B70 (`inkling2-mini-iq4nl-vulkan`)

Use the pinned [ggml-org GGUF](https://huggingface.co/ggml-org/Inkling-2-Mini-GGUF/tree/db61c5b492a6a034d986328d28274af0a439aa6c) and the pinned [model tokenizer](https://huggingface.co/thinkingmachines/Inkling-2-Mini/tree/ed40e7da625f594fc9c4990f5f66be24873c22d7). Put the GGUF in `A770B_MODELS` and the pinned `tokenizer.json` in its own directory named by `A770B_TOKENIZER_DIR`.

The row's `image_options` unsets `GGML_VK_DISABLE_COOPMAT` for `llama-server` and for `llama-bench`. The Vulkan envelope still defaults that variable to `1` for a row that does not unset it. A value you export, or set in `builder.env`, is recorded as yours and wins over the row on the image the harness starts. On the measurement image below, the wrappers unset the variable unconditionally, so a value you set does not survive there.

The published speeds were measured on 2026-11-30 with cooperative matrices allowed, on that measurement image. Its binaries are the stock llama.cpp b12855 ones, commit `9a278b02b`. The image removes the compromised certificates and adds the wrappers. The same weights on the stock image, with the variable set, prefilled at 221 tok/s at 8k ([measurements.html](measurements.html#trials-without-a-rejection-ruling)). On 2026-12-05 the stock image with the row's unset was measured on the B70 at 8k: 589 tok/s prefill and 18.8 tok/s decode ([measurements.html](measurements.html#arc-pro-b70-llamacpp-b10920-sycl-unless-named)).

The measurement image was a derivative of `ghcr.io/ggml-org/llama.cpp@sha256:c9e306707ae452661e0b8f4fff312abec04f5bb67b4b71be3deff1e502a9b824` (amd64). It removed the compromised certificates from both `certifi` bundles, and wrappers for `llama-server` and `llama-bench` unset `GGML_VK_DISABLE_COOPMAT` before the original binaries. That is how the measurement applied the setting. The row now asks the harness for the same unset on the image serve selects. The Dockerfile of that measurement image:

```dockerfile
FROM ghcr.io/ggml-org/llama.cpp@sha256:c9e306707ae452661e0b8f4fff312abec04f5bb67b4b71be3deff1e502a9b824
USER root
COPY compose/ca-trust-check.sh /tmp/ca-trust-check.sh
RUN set -eu; . /tmp/ca-trust-check.sh; \
    for pem in /usr/lib/python3/dist-packages/pip/_vendor/certifi/cacert.pem /usr/local/lib/python3.14/dist-packages/certifi/cacert.pem; do \
      ca_strip_refused "$pem" /tmp/clean-ca.pem; cat /tmp/clean-ca.pem > "$pem"; rm -f /tmp/clean-ca.pem; \
    done; \
    rm -f /tmp/ca-trust-check.sh
RUN set -eu; for b in llama-server llama-bench; do mv /app/$b /app/$b-real; \
    printf '%s\n' '#!/bin/sh' 'unset GGML_VK_DISABLE_COOPMAT' "exec /app/$b-real \"\$@\"" > /app/$b; \
    chmod 755 /app/$b; done
```

Two images can serve this profile. The harness still scans whichever one it starts ([security.html](security.html#image-trust-checks)).

The speeds were taken on the measurement image. Save the Dockerfile above as `Dockerfile.inkling` and, from the repository root:

```bash
docker build --network none -f Dockerfile.inkling -t inkling-vulkan:b12855 .
export A770B_LLAMA_IMAGE=inkling-vulkan:b12855
export A770B_CARD=b70 A770B_CARD_MODE=inference
export A770B_TOKENIZER_DIR=/path/to/inkling-tokenizer
bash skills/local-build/scripts/local-build.sh serve inkling2-mini-iq4nl-vulkan
```

Its wrappers unset `GGML_VK_DISABLE_COOPMAT` before the binaries run, so a value you set does not survive inside it.

The stock b12855 image is the catalog's tested Vulkan build. `engine build llama-vulkan` with no `--build` installs `latest`. With no `engines.lock.json`, serve uses the compose env file, and the example pin is llama.cpp b11870. Remove a set `A770B_LLAMA_IMAGE` first; one in the environment or in `builder.env` wins over `engines.lock.json`. Install the tested build, then serve:

```bash
bash skills/local-build/scripts/local-build.sh engine build llama-vulkan --build tested --yes
export A770B_CARD=b70 A770B_CARD_MODE=inference
export A770B_TOKENIZER_DIR=/path/to/inkling-tokenizer
bash skills/local-build/scripts/local-build.sh serve inkling2-mini-iq4nl-vulkan
```

`--build tested` selects `b12855` (`full-vulkan-b12855`). The harness then applies the row's unset on that stock image. On 2026-12-05 that image served the row with the unset on the B70. It loaded at 21.4 GiB. At 8k, three llama-benchy runs gave 589 tok/s prefill and 18.8 tok/s decode, and a short coding task passed verify. Other depths, peak VRAM under load, the kit stages and the llama-bench path were not rerun ([measurements.html](measurements.html#arc-pro-b70-llamacpp-b10920-sycl-unless-named)).

### Qwen3.8-Flash-Next IQ3_S on Strata, B70 (`qwen38-flash-next-iq3s-strata`)

Use Strata's [Intel Arc guide](https://github.com/Niko1221/Strata/blob/4560d03793482ef367294cfbd86a4df8d5679e72/docs/INTEL_ARC.md) and the pinned [ISTA-DASLab IQ3_S checkpoint](https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF/tree/ed59f92082b1e93c0e96d60a8b11aab089b52f09/IQ3_S). Its two GGUF shards take 77.9 GiB; place them on a local SSD and prepare the native pack with the `v0.2.23` Strata terminal ([running.html](running.html#managed-native-strata-engine-strata)). Because `v0.2.38` is now the default tested build, install this row's build with `local-build.sh engine build strata --build v0.2.23 --yes`. Note that `engine update strata` moves the active build to `v0.2.38`, whose `strata-q4-lite` `0.1.84` package has not been measured on this IQ3_S profile. The row was measured with SYCL engine 0.1.69, whose SHA-256, the value of `A770B_STRATA_ENGINE_SHA256`, is `e20e1c14895dd12ed6c5fb67eedb7128c606f2940dbc80486a6a66c690e0b519`, and with that terminal's `expert-profile-sycl.bin`.

This is the run config:

```json
{
  "engine": "strata",
  "backend": "sycl",
  "exe": "/path/to/engine/strata",
  "cwd": "/path/to/pack",
  "tokenizer": "/path/to/pack/tokenizer",
  "model_name": "Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S",
  "parallel": 1,
  "args": [
    "--pack", "/path/to/pack",
    "--native", "/path/to/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf",
    "--ple-gguf", "/path/to/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf",
    "--expert-profile", "/path/to/Strata/terminal/data/expert-profile-sycl.bin",
    "--expert-cache", "auto",
    "--stream-experts",
    "--spec", "2",
    "--prefill", "4096",
    "--max-context", "122880",
    "--kv", "int8",
    "--ple-io", "mmap",
    "--vram-reserve-mib", "5120"
  ],
  "env": {
    "SYCL_CACHE_PERSISTENT": "0",
    "ZES_ENABLE_SYSMAN": "1",
    "ONEAPI_DEVICE_SELECTOR": "level_zero:1",
    "STRATA_VERIFY_DEVICE_PLAN": "1",
    "STRATA_VERIFY_NO_HOST": "1",
    "STRATA_MIRROR_MIB": "28672"
  }
}
```

Replace `level_zero:1` with the index verified for your host and set `A770B_STRATA_ONEAPI_DEVICE_SELECTOR` to the same value (leaving `A770B_ONEAPI_DEVICE_SELECTOR` at `level_zero:gpu` so it does not collide with containerized SYCL). Set `A770B_VRAM_CAP_GIB=28.8` and `A770B_MIN_AVAIL_MB=10240`, the cap and host-memory floor of the measured run. `--spec 2` uses the native suffix drafts, with no external draft head. Place the prepared JSON where `A770B_MODELS` is searched; the file name `Qwen3.8-Flash-Next-IQ3_S.strata.json` is enough. Then run `local-build.sh serve qwen38-flash-next-iq3s-strata`.

### Qwen4-35B-A3B Balanced on Strata, B70 (`qwen4-35b-a3b-balanced-strata`)

Use the pinned [strata-engine/Qwen4-35B-A3B-Strata checkpoint](https://huggingface.co/strata-engine/Qwen4-35B-A3B-Strata/tree/7075570aadec5c33168c9295521d032bc2b83c48) (`Qwen4-35B-A3B-Balanced.strata`, `Qwen4-35B-A3B-PLE-Q4.gguf`, and the five files under `tokenizer/`). Place the downloaded files under `Qwen4-35B-A3B-Balanced/` on a local SSD. Prepare the 40x256 Q4S native pack offline with the Strata v0.2.38 tools (`qwen4_strata_to_gguf.py`, `iq_pack.py`, and `qwen4_strata_pack_fix.py`) using paths such as `/path/to/Qwen4-35B-A3B-Balanced` and `/path/to/pack`. The row was measured with terminal `v0.2.38` (commit `91eb3c22e7e3986030e2304a5d6c77d7672c3494`) and SYCL engine `strata-q4-lite` `0.1.84`, whose SHA-256, the value of `A770B_STRATA_ENGINE_SHA256`, is `33dc713f059bc32b7d2a37ffab1704a43423322d1a600bc4d65da06eb4d1afd3`.

This row uses two tokenizer directories: `pack/tokenizer/tokenizer.json` generated by `iq_pack.py` is a `523 B` stub used alongside `vocab.json` by Strata itself, so the run config points Strata at `/path/to/pack/tokenizer`. Benchmarking and `qualify` (`llama-benchy`) require the full Hugging Face `tokenizer/` directory (`/path/to/Qwen4-35B-A3B-Balanced/tokenizer`) passed via `--tokenizer`, `A770B_TOKENIZER_DIR`, or `"eval_tokenizer"` in the prepared `.strata.json` config; passing or falling back to the stub is refused.

This is the `.strata.json` run config:

```json
{
  "engine": "strata",
  "backend": "sycl",
  "arch": "qwen4exp_q4_lite",
  "exe": "/path/to/engine/strata",
  "cwd": "/path/to/pack",
  "tokenizer": "/path/to/pack/tokenizer",
  "model_name": "Qwen4-35B-A3B-Balanced",
  "parallel": 1,
  "mtp": false,
  "drafting": "off",
  "args": [
    "--pack", "/path/to/pack",
    "--max-context", "122880",
    "--kv", "int8",
    "--vram-reserve-mib", "5120"
  ],
  "env": {
    "SYCL_CACHE_PERSISTENT": "0",
    "ZES_ENABLE_SYSMAN": "1",
    "ONEAPI_DEVICE_SELECTOR": "level_zero:1"
  }
}
```

Replace `level_zero:1` with the index verified for your host and set `A770B_STRATA_ONEAPI_DEVICE_SELECTOR` to the same value (or leave it unset to use `env.ONEAPI_DEVICE_SELECTOR` in `.strata.json`), keeping `A770B_ONEAPI_DEVICE_SELECTOR` at `level_zero:gpu` so it does not collide with containerized SYCL. Set `A770B_VRAM_CAP_GIB=28.8` and `A770B_MIN_AVAIL_MB=20000`, the cap and host-memory floor of the measured run. The 970 MiB token embedding is placed in VRAM and the 21.08 GiB Q4S experts are mapped via the OS page cache (0.0 GiB pinned host RAM), so keep host RAM headroom available and do not run beside another memory-heavy job. Place the prepared JSON where `A770B_MODELS` is searched as `Qwen4-35B-A3B-Balanced.strata.json`, then run `local-build.sh serve qwen4-35b-a3b-balanced-strata`.

### Qwen3.8-27B UD-Q6_K on SYCL, B70 (`qwen38-27b-udq6k-sycl`)

The row's `measured_on` names llama.cpp b12815, built as a local image with the CA refresh, as do the Q6_K-OQ8 and Q6_K-QKV8-MTP rows. The base digest in the SYCL envelope example is an older build, so build and pin an image of the named build by the trust procedure on [security.html](security.html). The three rows' `thinking` fields set no reasoning budget: a reply is limited only by the client's output limit.

### Qwen3-Coder-30B-A3B AutoRound on vLLM, B70 (`intel-qwen3-coder-30b-a3b-w4a16-vllm`)

The row's `checkpoint`, `kernel` and `extra` fields give the pinned revision, the loader it needs and the kernels it logged. The stock tokenizer truncates at 2,048 tokens, so size prompts for the sweep and depth probe with a separate tokenizer-only copy that has truncation disabled (`A770B_TOKENIZER_DIR`, or `--tokenizer`). If the image trust check fails because the scanner cannot read its bind mount, fix that permission on the host; do not bypass the check.

### Qwen3.8-27B EXL3 4.00bpw on vLLM, B70 (`qwen38-27b-exl3-4bpw-vllm`)

The pinned Intel vLLM image does not load this quantisation; the row names recipe `vllm-exl3`, so an installed `vllm-exl3` build is used ahead of its `vllm_image`, which contains the EXL3 plugin ([running.html](running.html#engine-recipes)). The chat template still emits a think tag with reasoning off, and those tokens are not capped.

### Qwen3.8-Flash-Next EXL3 on SGLang, B70 (`flashnext`, `flashnext-ram24`)

The two rows serve the same checkpoint at different host-RAM caps; each row's `evidence` names the image digest, container limits and tier settings it was measured with.

## Rejected models and settings

Each row is a model or setting that was measured and ruled out, with the reason observed at the time. A rejection says only what was measured under that harness and engine: where a later change bears on the reason, the row is marked for re-test. The harness revision a run used is unknown unless recorded; the evidence column gives the commit and first release that published the measurement and the ruling. Each name links to its measurements and history on [measurements.html](measurements.html), which also keeps trials that never received a ruling and supplementary measurements of the adopted profiles.

| Checkpoint or setting | Card | Observed reason | Engine and build | Harness evidence | Re-test |
|---|---|---|---|---|---|
| [Qwen3-14B, Ministral-3-14B](measurements.html#a770-qwen3-14b-and-ministral-3-14b) | A770 | historical coding task failed; failure mechanism unrecorded | not recorded | run: unknown. Measured and ruled `db4bc86`, 2026-09-07, v0.1.0 | re-test on the current kit before judging present suitability |
| [Qwen3.8-27B IQ2_XS, 158,000](measurements.html#a770-qwen38-27b-iq2_xs) | A770 display | retired for a lower published LiveCodeBench score than the IQ3 files at the same speed; slow by 64k | llama.cpp b10805 Vulkan | run: unknown. Shipped as a profile in v0.1.0 (`af60c9b`, 2026-09-07); sweep `d4e9c4e`, 2026-09-08, v0.1.2; retired `86c2506`, 2026-09-08, v0.1.3 | **re-test** the speed part: speed stopped gating (v0.2.5); window set from served context (v0.6.8) |
| [Gemma 4 12B Q4_K_M](measurements.html#a770-gemma-4-12b-q4_k_m-display) | A770 display | the 80k load exceeded the display cap, under a rule that required at least 80k; passed the task and cancel checks at 65,536 | llama.cpp b10805 Vulkan (the same campaign) | run: unknown. Measured `db4bc86`, 2026-09-07, v0.1.0; remeasured and ruled `0d54567`, 2026-09-07, v0.1.1 | **re-test** for a 65,536-token display workload under current criteria; the 80k load remains over budget |
| [Gemma 4 12B Q6_K, 81,920](measurements.html#a770-gemma-4-12b-q6_k-inference) | A770 inference | two other files beat it on window, decode, VRAM and task time | llama.cpp b10805 Vulkan | run: unknown. Measured and ruled `5c87932`, 2026-09-08, v0.1.5 | no |
| [Qwen3.6-35B-A3B, 18 expert layers in RAM](measurements.html#a770-qwen36-35b-a3b) | A770 inference | needs about 18 GB of system memory and the harness has no host-memory gate for it | llama.cpp b10805 Vulkan | run: unknown. Measured `5c87932` and shipped as a profile, 2026-09-08, v0.1.5; removed `2a3c85e` and reason documented `200f573`, 2026-09-10, v0.2.0 | no: the gate it needs does not exist |
| [Qwen3.6-35B-A3B, 16 layers in RAM](measurements.html#a770-qwen36-35b-a3b) | A770 inference | no margin under the inference cap | llama.cpp b10805 Vulkan | run: unknown. Measured and ruled `14667a0`, 2026-09-08, v0.1.5 | no |
| [Qwen3.6-35B-A3B, thinking mode](measurements.html#a770-qwen36-35b-a3b) | A770 inference | a quarter more task time for no gain | llama.cpp b10805 Vulkan | run: unknown. `14667a0`, 2026-09-08, v0.1.5 | **re-test**: reasoning effort and budget became row settings (v0.2.0) |
| [Qwen3.5-9B, thinking mode](measurements.html#a770-qwen35-9b-thinking-mode) | A770 inference | exhausted a 4,096-token budget on a one-line probe | llama.cpp b10805 Vulkan | run: unknown. `14667a0`, 2026-09-08, v0.1.5 | **re-test**: reasoning settings (v0.2.0) and probe output sized for reasoning (v0.2.10); the 9B rows now think with an 8,192-token budget |
| [Qwen3.5-9B Q8_0, 262,144](measurements.html#a770-qwen35-9b-q8_0) | A770 inference | slower than Q4_K_M with no demonstrated task gain | llama.cpp b10805 Vulkan | run: unknown. `5c87932`, 2026-09-08, v0.1.5 | reopen on a paired kit comparison that finds a quality difference |
| [Qwen3.8-27B IQ3_S at 131,072 and 163,840](measurements.html#a770-qwen38-27b-iq3_s-windows-kv-types-and-micro-batch) | A770 inference | superseded by a larger window | llama.cpp b10805 Vulkan | run: unknown. `5c87932`, 2026-09-08, v0.1.5 | no |
| [Qwen3.8-27B IQ3_S at 229,376](measurements.html#a770-qwen38-27b-iq3_s-windows-kv-types-and-micro-batch) | A770 inference | too little reserve under the inference cap | llama.cpp b10805 Vulkan | run: unknown. `5c87932`, 2026-09-08, v0.1.5 | no |
| [Qwen3.8-27B IQ3_S, KV `q4_1` and `q8_0`](measurements.html#a770-qwen38-27b-iq3_s-windows-kv-types-and-micro-batch) | A770 inference | no decode gain; compute-bound | llama.cpp b10805 Vulkan | run: unknown. `5c87932`, 2026-09-08, v0.1.5 | no |
| [Qwen3.8-27B IQ3_S, `-ub 1024`](measurements.html#a770-qwen38-27b-iq3_s-windows-kv-types-and-micro-batch) | A770 inference | 4% more prefill for 0.34 GiB more peak | llama.cpp b10805 Vulkan | run: unknown. Measured `5c87932`; ruled `14667a0`; both 2026-09-08, v0.1.5 | no |
| [Qwen3.8-27B IQ3_S, `-ub 2048`](measurements.html#a770-qwen38-27b-iq3_s-windows-kv-types-and-micro-batch) | A770 inference | over the inference cap | llama.cpp b10805 Vulkan | run: unknown. `5c87932`, 2026-09-08, v0.1.5 | no |
| [Speculative decoding (draft models, MTP heads)](measurements.html#a770-speculative-decoding) | A770 | draft models and 27B MTP decoded slower; 9B MTP gave 10% more short decode and 28% less after a 17,255-token prompt | Vulkan and SYCL, builds not recorded | run: unknown. Ruled `db4bc86`, 2026-09-07, v0.1.0; detailed results `1b8fec5`, 2026-11-21, v0.6.1 | no |
| [Qwen3.8-27B UD-Q4_K_XL (Unsloth)](measurements.html#b70-september-2026-kit-queue) | B70 | below the counted-stage threshold under the September protocol; per-stage cause unconfirmed | llama.cpp b10920 SYCL | run: unknown; checkout `VERSION` 0.3.4, kit `SUITE-1@1`. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test** with current grading and recorded reasoning settings: stage scoring by hidden grader (v0.4.2) |
| [Qwen3.8-27B Q6_K-QKV8 (Frosty40)](measurements.html#b70-september-2026-kit-queue) | B70 | below the counted-stage threshold under the September protocol; per-stage cause unconfirmed | llama.cpp b10920 SYCL | run: unknown; checkout `VERSION` 0.3.4, kit `SUITE-1@1`. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test** with current grading and recorded reasoning settings: stage scoring by hidden grader (v0.4.2) |
| [Qwen3.8-27B Q6_K-OQ8-MTP (Frosty40), head off](measurements.html#b70-september-2026-kit-queue) | B70 | below the counted-stage threshold under the September protocol; per-stage cause unconfirmed | llama.cpp b10920 SYCL | run: unknown; checkout `VERSION` 0.3.4, kit `SUITE-1@1`. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test** with current grading and recorded reasoning settings: stage scoring by hidden grader (v0.4.2) |
| [Nex-N2-mini Q4_K_M (Frosty40)](measurements.html#b70-september-2026-kit-queue) | B70 | below the counted-stage threshold under the September protocol; per-stage cause unconfirmed | llama.cpp b10920 SYCL | run: unknown; checkout `VERSION` 0.3.4, kit `SUITE-1@1`. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test** with current grading and recorded reasoning settings: stage scoring by hidden grader (v0.4.2) |
| [Nex-N2-mini Q5_K_M (Frosty40)](measurements.html#b70-september-2026-kit-queue) | B70 | below the counted-stage threshold under the September protocol; per-stage cause unconfirmed | llama.cpp b10920 SYCL | run: unknown; checkout `VERSION` 0.3.4, kit `SUITE-1@1`. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test** with current grading and recorded reasoning settings: stage scoring by hidden grader (v0.4.2) |
| [Qwen-AgentWorld-35B-A3B Q5_K_M-agentaug (Frosty40)](measurements.html#b70-september-2026-kit-queue) | B70 | below the counted-stage threshold under the September protocol; per-stage cause unconfirmed | llama.cpp b10920 SYCL | run: unknown; checkout `VERSION` 0.3.4, kit `SUITE-1@1`. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test** with current grading and recorded reasoning settings: stage scoring by hidden grader (v0.4.2) |
| [SIQ-1-35B Q5_K_M (Frosty40)](measurements.html#b70-september-2026-kit-queue) | B70 | below the counted-stage threshold under the September protocol; per-stage cause unconfirmed | llama.cpp b10920 SYCL | run: unknown; checkout `VERSION` 0.3.4, kit `SUITE-1@1`. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test** with current grading and recorded reasoning settings: stage scoring by hidden grader (v0.4.2) |
| [Qwen3.8-27B W4A16 AutoRound (GPTQ, group 64)](measurements.html#b70-september-2026-kit-queue) | B70 | below the counted-stage threshold under the September protocol; per-stage cause unconfirmed | vLLM 0.21 XPU | run: unknown; checkout `VERSION` 0.3.4, kit `SUITE-1@1`. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test** with current grading and recorded reasoning settings: stage scoring by hidden grader (v0.4.2); pinned Scaler image (v0.3.8); vLLM reasoning switch and parser (v0.4.7) |
| [Qwen3.8-27B GPTQ-Int4-sym-G128-MTP-BF16 (SergiioB), head off](measurements.html#b70-september-2026-kit-queue) | B70 | below the counted-stage threshold under the September protocol; per-stage cause unconfirmed | vLLM 0.21 XPU | run: unknown; checkout `VERSION` 0.3.4, kit `SUITE-1@1`. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test** with current grading and recorded reasoning settings: stage scoring by hidden grader (v0.4.2); pinned Scaler image (v0.3.8); vLLM reasoning switch and parser (v0.4.7) |
| [Laguna-XS-2.1 Q4_K_M (Frosty40)](measurements.html#b70-september-2026-kit-queue) | B70 | server did not start: architecture `laguna` unsupported on that build | llama.cpp b10920 SYCL | run: unknown; kit did not run. Measured and ruled `d05931a`, 2026-09-24, v0.3.5 | **re-test**: the SYCL image moved to build 11870 (v0.5.9); architecture support unverified |
