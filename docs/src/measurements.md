# Measurement record

This page keeps measurements that have no registry field: the evidence and history behind each rejected model or setting listed on [catalogue.html](catalogue.html#rejected-models-and-settings), trials that never received a ruling, the measurements that current profiles replaced, and supplementary measurements of adopted profiles. The current numbers of a profile are in its registry row, shown on [catalogue.html](catalogue.html#measured-profiles).

## How to read this page

- **Sources.** Unless an entry names another, the source is the former model ledger, [config/models.md at commit `e1dff43`](https://github.com/KanenasInGreece/a770-builder/blob/e1dff43/config/models.md). "The former operating guide" is the operating guide that this documentation replaced, [docs/OPERATING.md at commit `cb3b319`](https://github.com/KanenasInGreece/a770-builder/blob/cb3b319/docs/OPERATING.md). The [replaced measurements](#replaced-measurements-of-current-profiles) come from the [model ledger as released in v0.6.9](https://github.com/KanenasInGreece/a770-builder/blob/v0.6.9/config/models.md), the [model ledger at commit `cb3b319`](https://github.com/KanenasInGreece/a770-builder/blob/cb3b319/config/models.md) (the A770 27B and B70 Q6_K rows), the [B70 registry as released in v0.6.8](https://github.com/KanenasInGreece/a770-builder/blob/v0.6.8/config/registry/b70.inference.json) and, for the Inkling row, the [B70 registry as released in v0.6.11](https://github.com/KanenasInGreece/a770-builder/blob/v0.6.11/config/registry/b70.inference.json). Commits and release tags cited are from the repository's history.
- **Dates.** A measurement date is given only where a source records one; otherwise it is "date unrecorded", and the first commit that published the measurement is named instead.
- **Speeds** are decode / prefill in tokens per second unless labelled otherwise, each with the prompt depth it was measured at.
- **Instruments.** `seat: Shared_Memory@3c8e2bb` is the earlier single-task instrument; `SUITE-1@<kit_version>` is the kit ([kit-tests.html](kit-tests.html#kit_version-and-comparability)). Results compare only within one instrument and one card and build.

## Rejected entries: evidence and history

The ruling, cause, engine and harness evidence of each entry are in the [catalogue's rejected table](catalogue.html#rejected-models-and-settings).

### A770: Qwen3-14B and Ministral-3-14B

Both failed the historical coding task on the A770. No source records the failure mechanism, the context, the KV type or the sampling used. First published as "failed the coding task" in `db4bc86` (2026-09-07), with Gemma 4 12B, which a later remeasurement cleared (see below).

### A770: Qwen3.8-27B IQ2_XS

`Qwen3.8-27B-GSQ-RCO-IQ2_XS.gguf` (`ISTA-DASLab/Qwen3.8-27B-GSQ-RCO-GGUF`), 158,000 tokens, `q4_0` KV, reasoning on at effort low; llama.cpp b10805 Vulkan, A770 display, `seat: Shared_Memory@3c8e2bb`.

- 11.5 GiB after load; decode 8.1 short and 6.7 after a 17k prompt; prefill 70 at 17k (247 s). Task passed, 5 tests, 617 s. The ledger called it the best-written file of the matrix, at 10 to 25 minutes per small task.
- Sweep of 2026-09-08 (prefill / decode): 73 / 7.4 at 8k, 58 / 5.9 at 32k, 40 / 4.7 at 64k; VRAM 11.9 GiB; zero resets. Under five tokens a second by 64k, so under the legacy rule of that date its useful window was about 32k of the 158,000 served.
- LiveCodeBench 76.57 on the quantiser's own card, under the 95% line the ledger applied.
- History: shipped as the `serious` profile in v0.1.0; the sweep was published in `d4e9c4e` (2026-09-08, v0.1.2); retired in favour of IQ3_XXS in `86c2506` (2026-09-08, v0.1.3), at the same speed for 0.75 GiB more VRAM and 30k less context.

### A770: Gemma 4 12B Q4_K_M, display

`gemma-4-12B-it-Q4_K_M`, flash attention off, K `q8_0`, V `f16`. The first publication (`db4bc86`, 2026-09-07) listed it as failing the coding task; `0d54567` (2026-09-07, v0.1.1) recorded a remeasurement in the same Vulkan qualification campaign.

- With flash attention on it collapsed on long prefill and tripped the GPU watchdog, like every Gemma 4 on this card. With it off it was stable through the cancel reproduction, passed the coding task (5 tests) and parsed tool calls.
- It fit only at 65,536 tokens: 13.7 GiB at 80k, over the display cap. At 65,536: prefill 206, decode 15, 12 minutes for the task.
- The rule of that date required at least 80k of context; the current code has no context minimum.

### A770: Gemma 4 12B Q6_K, inference

81,920 tokens, K `q8_0`, V `f16`, `-fa off`; llama.cpp b10805 Vulkan, A770 inference, `seat: Shared_Memory@3c8e2bb`; published `5c87932` (2026-09-08).

- 15.19 GiB after load (15.28 peak); 14.3 / 133 at 8k; 8.7 / 138 at 73,728, with 503 s to first token. Useful to its whole 81,920 by the legacy four-tokens-a-second rule of that date.
- Task passed, 5 tests, 528 s; 17.3 decode and 171 prefill at a 17k prompt.
- Not adopted because two files measured on this card beat it: the 9B (larger window, three times the decode, 5.7 GiB less VRAM, a fifth of the task time) and the 35B-A3B file (larger window, more speed, less VRAM, faster task).

### A770: Qwen3.6-35B-A3B

`Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf` (`unsloth/Qwen3.6-35B-A3B-GGUF`), 131,072 tokens, `q8_0` KV; llama.cpp b10805 Vulkan, A770 inference, `seat: Shared_Memory@3c8e2bb`.

- **18 expert layers in host RAM, 22 on the card:** 14.1 GiB, flat; 21.8 / 207 at 8k; 10.3 / 80 at 100k; 1,150 s to first token on the 100k prompt; task passed, 10 tests, 203 s, under its instruct line; about 18 GB of system memory beyond the card and a CPU not otherwise busy. Three times the dense 27B's decode.
- **16 expert layers in host RAM, 24 on the card:** 15.01 GiB; 23.8 decode at 8k, 158 prefill at 17k. Not adopted: does not fit under the inference cap with margin.
- **18 layers, thinking mode under the card's precise-coding line** (temperature 0.6, top_p 0.95, top_k 20, min_p 0, presence 0): 14.1 GiB; 22.3 decode at 8k, 154 prefill at 17k, 51.7 ms per token after that prompt; probes 3 of 3 with short reasoning; task 9 tests in 254 s, against the instruct line's 10 in 203 s.
- History: the 18-layer file shipped as the inference `moe` profile in v0.1.5 (measurement published `5c87932` / `14667a0`, 2026-09-08). `2a3c85e` (2026-09-10) removed it because its weights need system RAM, and `200f573` (2026-09-10) documented the reason; both first released in v0.2.0.
- What the ledger said a row like this needs before it is offered: its own memory minimum in the budget gate, checked before the load; a prerequisite line naming it as the profile with a system-memory requirement; a description of the flag that trades host memory for card memory; and a rule that such a server never starts beside a build or another memory-heavy process. The container path still has only the page-cache floor before load.

### A770: Qwen3.5-9B thinking mode

The card's precise-coding line (0.6 / 0.95 / 20 / 0, reasoning on, output 32,768); llama.cpp b10805 Vulkan, A770 inference, `seat: Shared_Memory@3c8e2bb`; published `14667a0` (2026-09-08). The probes passed the first two prompts with about 480 characters of reasoning each; on the third, a one-line hello world, it reasoned for 13,588 characters (about 4,000 tokens, 96 s) and exhausted a 4,096-token budget with no answer.

### A770: Qwen3.5-9B Q8_0

262,144 tokens; llama.cpp b10805 Vulkan, A770 inference, `seat: Shared_Memory@3c8e2bb`; published `5c87932` (2026-09-08). 12.64 GiB; decode 30.6 at 8k, 28% less than Q4_K_M, and 10.3 at 100k against Q4_K_M's 11.6, with nothing measurable on T1. The ledger kept Q4_K_M "unless the suite separates them".

### A770: Qwen3.8-27B IQ3_S windows, KV types and micro-batch

All on the inference row's file (`Qwen3.8-27B-GSQ-RCO-IQ3_S.gguf`), `q4_0` KV unless named; llama.cpp b10805 Vulkan, A770 inference, `seat: Shared_Memory@3c8e2bb`; published `5c87932` (2026-09-08) unless named.

- **131,072:** 13.44 GiB (14.30 on the display card). **163,840:** 14.03 GiB. Both superseded by the 196,608 window.
- **229,376:** 15.22 GiB, 15.36 peak during an 8k prompt: too little reserve under the inference cap.
- **KV `q4_1`:** decode 8.1 at 8k. **KV `q8_0`:** 7.8. Against `q4_0` at 7.9: compute-bound whatever the KV type.
- **`-ub 1024`:** 14.94 GiB (15.11 peak during an 8k prompt); 7.9 / 74 at 8k against `-ub 512` at 7.9 / 71 with a 14.77 GiB peak (the comparison published `14667a0`, 2026-09-08).
- **`-ub 2048`:** 15.68 GiB, over the inference cap.

### A770: speculative decoding

- The ledger at v0.1.0 (`db4bc86`, 2026-09-07) recorded that a vocabulary-matched draft model and the MTP heads of the Qwen3.5 and Qwen3.8 families all made decode slower under Vulkan, the Qwen3.8 MTP head 3.7 times slower despite high acceptance.
- Detailed results, first published in `1b8fec5` (2026-11-21, v0.6.1), run dates unrecorded: on Qwen3.5-9B a separate draft model lost throughput; its embedded MTP head gave 10% more short decode, 28% less decode after a 17,255-token prompt, and 7% less prefill. Qwen3.8-27B IQ3_S-MTP decode fell from 8.7 to 7.0 on Vulkan and from 10.9 to 9.5 on SYCL; its 196,608-token MTP load failed. Builds unrecorded.

### B70: September 2026 kit queue

Run on 2026-09-24 and published in `d05931a` (first released in v0.3.5). At that commit the checkout's `VERSION` read 0.3.4 and `kit/suite.json` read `SUITE-1@1`; the exact harness revision of each run is unconfirmed. The queue used a 32,768-token window, K/V `q8_0`, reasoning on with no task budget, and counted a stage past 25 minutes as a timeout; its vLLM stages stored no token counts. UD-Q6_K was first adopted from a 2026-09-20 measurement with a 2,048-token task budget, since [replaced](#replaced-measurements-of-current-profiles); Q6_K-OQ8 and Q6_K-QKV8-MTP were adopted from reruns on 2026-10-05, since replaced too. Speeds are llama-bench decode / prefill at depth 0 and an 8k prompt unless labelled; results are counted stages · reference exercises, then kit wall time.

| Checkpoint | Engine | Decode / prefill | Peak VRAM | Kit | Wall |
|---|---|---|---|---|---|
| Qwen3.8-27B UD-Q4_K_XL (Unsloth) | llama.cpp b10920 SYCL | 22.1 / 866 | 17.33 GiB | 2/3 · 2/3 | 2.0 h |
| Qwen3.8-27B Q6_K-QKV8 (Frosty40) | llama.cpp b10920 SYCL | 21.5 / 1015 | 22.17 GiB | 1/3 · 2/3 | 2.1 h |
| Qwen3.8-27B Q6_K-OQ8-MTP (Frosty40), head off | llama.cpp b10920 SYCL | 22.0 / 1017 | 22.13 GiB | 1/3 · 2/3 | 2.1 h |
| Qwen3.8-27B W4A16 AutoRound (GPTQ, group 64) | vLLM 0.21 XPU | 26.5 / 932, one completion at an 8.4k prompt | 28.58 GiB | 1/3 · 2/3 | 1.9 h |
| Qwen3.8-27B GPTQ-Int4-sym-G128-MTP-BF16 (SergiioB), head off | vLLM 0.21 XPU | 27.0 / 854, one completion at a 7k prompt | 28.75 GiB | 0/3 · 0/3 | 2.1 h |
| Laguna-XS-2.1 Q4_K_M (Frosty40) | llama.cpp b10920 SYCL | 90.6 / 920 | 19.67 GiB | kit did not run: the server did not start (architecture `laguna`) | — |
| Nex-N2-mini Q4_K_M (Frosty40) | llama.cpp b10920 SYCL | 91.2 / 955 | 20.60 GiB | 1/3 · 3/3 | 0.8 h |
| Nex-N2-mini Q5_K_M (Frosty40) | llama.cpp b10920 SYCL | 88.8 / 982 | 23.55 GiB | 2/3 · 3/3 | 0.9 h |
| Qwen-AgentWorld-35B-A3B Q5_K_M-agentaug (Frosty40) | llama.cpp b10920 SYCL | 88.5 / 1064 | 23.55 GiB | 2/3 · 3/3 | 0.9 h |
| SIQ-1-35B Q5_K_M (Frosty40) | llama.cpp b10920 SYCL | 89.2 / 1047 | 23.55 GiB | 2/3 · 1/3 | 0.9 h |

The same queue ran two files later adopted: Q6_K-OQ8 scored 1/3 · 1/3 at 22.0 / 1017 and 22.13 GiB in 2.4 h; Q6_K-QKV8-MTP with the head off scored 1/3 · 1/3 at 21.5 / 1016 and 21.01 GiB in 2.3 h.

## Trials without a rejection ruling

- **gpt-oss-20b UD-Q4_K_XL** (`unsloth/gpt-oss-20b-GGUF`), A770 display, llama.cpp b10805 Vulkan, `seat: Shared_Memory@3c8e2bb`, 2026-09-06/07, published `db4bc86`: 81,920 tokens, K `q8_0` / V `q4_0`, reasoning effort low; 11.7 GiB; decode 42.1 short, 27 after a 17k prompt; prefill 585 at 17k (28 s); task PARTIAL (green), 5 tests, 79 s. Recorded as a qualified alternative, not shipped: the fastest prefill and task, but it improvised an import scaffold instead of the repository's test idiom, and it always reasons, so the output limit must be generous.
- **Inkling 2 Mini Q8_0**, B70 inference, 32,768 tokens, micro-batch 128; published `6d87459` (2026-11-21, v0.6.2), date unrecorded. The campaign's tested Vulkan build was llama.cpp b12602 (`418fe97b5`, named in the former operating guide); no separate Q8_0 receipt confirms that build for this trial. 27.02 GiB after load. Its 24k depth probe exhausted a 256-token output limit without a final answer; with a 2,048-token reasoning budget it passed 2/3 at 23,570 input tokens, peaking at 27.14 GiB with zero resets. Its third answer named three JavaScript and C++ definitions, which the grader did not credit because it matches only Python `def` and `class` declarations; regrade if the accepted definition languages change.
- **Inkling 2 Mini on llama.cpp SYCL**, B70, published `6d87459`, build unrecorded: the initial SYCL comparison selected XMX GEMM and failed during the 24k input at a `GET_ROWS` kernel integer-range limit. A later build was screened on 2026-11-30 with an 8k prompt only; see the SYCL screening entry below.
- **Inkling 2 Mini on vLLM XPU**, B70, image unrecorded: the installed Intel XPU vLLM image did not register the architecture; the published vLLM recipe validates it on NVIDIA hardware. Source: the former operating guide. This is about that image; a third-party B70 recipe with its own adapter was measured on 2026-11-30, see the vLLM recipe entry below.
- **Inkling 2 Mini GGUF files on llama.cpp Vulkan**, B70, llama.cpp b12855, 2026-11-30, K/V `q8_0`; llama-benchy prompt / decode at 8k and 32k:
  - ggml-org IQ4_NL at 262,144: 603 / 19.0 and 445 / 14.4 with cooperative matrices; 221 / 18.8 and 160 / 14.3 without.
  - bartowski Q4_K_M at 262,144: 576 / 17.9 and 430 / 13.7; 22.4 GiB after load.
  - bartowski Q6_K at 131,072: 581 / 13.7 and 434 / 11.1; 25.5 GiB after load.
  - IQ4_NL also loaded at 327,680 and 393,216.
- **Inkling 2 Mini NVFP4 files on llama.cpp Vulkan**, B70, llama.cpp b12855, 2026-11-30: the expert tensors of Unsloth's UD-Q4_K_XL and UD-Q8_K_XL are NVFP4, which was placed in host memory (a 10.68 GiB CPU buffer) and ran on the CPU. The xylolabs NVFP4 file loaded with 15.3 GiB on the card, then the server dropped the benchmark requests; no speed was recorded.
- **Inkling 2 Mini SYCL screening**, B70, llama.cpp SYCL image of build b12815 with the harness's SYCL Compose file, 65,536 tokens, 2026-11-30; llama-benchy prompt / decode at 8k: IQ4_NL 56 / 9.7 with 23.9 GiB after load, Q4_K_M 63 / 11.2 with 24.9 GiB. Q6_K was refused at 30.5 GiB, over the 28.8 GiB cap.
- **Inkling 2 Mini on ArcAngel**, B70, 2026-11-30: [ArcAngel](https://github.com/alpha2beta/arcangel) at commit `521ad42cbf81`, Unsloth UD-Q4_K_XL, 262,144 tokens, 8-bit KV. It was not run through the kit's coding stages, and the harness does not serve it.
  - llama-benchy at 8k and 32k: prompt about 1,290 and 1,190, decode 73.1 and 67.4. The prompt rates are computed from end-to-end time to first token: this server sends its first chunk before it reads the prompt, so the benchmark's own prompt rate is invalid.
  - Decode at 8k and 32k by drafting: none 73.1 and 67.4; copy drafting only (`--spec-copy`) 76.9 and 69.7; the DFlash2 draft model plus copy drafting 86.5 and 74.7. The 86.5 is the mean of three runs that ranged widely: 79.9, 107.6 and 72.0. Output quality was not checked with any drafting on.
  - 21.7 GiB after load without drafting, 22.0 GiB with DFlash2 loaded. At 524,288 it loaded with 25.9 GiB and decoded 70.8 at 8k.
  - Depth probe with a 2,048-token output budget: 2/3 at 24k, 3/3 at 62k, 3/3 at 100k.
  - Tool calls: 20 of 20 usable in the probe; one earlier call returned malformed arguments (it does not constrain tool output by grammar).
- **Inkling 2 Mini on a vLLM recipe**, B70, 2026-11-30: [intel-b70-inkling2-mini-vllm](https://github.com/Danmoreng/intel-b70-inkling2-mini-vllm) at commit `56f1e95` with [grant-ai/Inkling-2-Mini-EXL3-4bpw](https://huggingface.co/grant-ai/Inkling-2-Mini-EXL3-4bpw/tree/c266f76b68429255e1d6ec151d0aa15f48f6abcc) at that revision, vLLM 0.33, PyTorch 2.15 XPU, 262,144 tokens, the recipe's coding-agent profile. It was not run through the kit's coding stages, and the harness does not serve it.
  - llama-benchy with DSpark drafting at 8k, 32k, 65k and 100k: prompt 4,371, 3,876, 3,570 and 3,312; decode 92.1, 90.8, 78.2 and 74.1. Without drafting at 8k and 32k: prompt 4,337 and 3,871; decode 68.7 and 65.0.
  - 26.7 GiB after load; 28.7 GiB was the highest seen during a depth probe.
  - Depth probe with a 2,048-token output budget: 2/3 at 24k and 3/3 at 62k; at 100k the reply was all reasoning and had no answer. Rerun at 100k with 8,192, it scored 3/3.
  - Tool calls: 20 of 20 usable.
  - On images rebuilt as the recipe documents, its C++17 build flags failed against the PyTorch 2.15 headers, so C++20 was set locally; its kernel parity checks then passed. Its own `tests/check_batch_state.py` fails on a test stub that lacks an attribute (`fp16_global_xmx`); the other coding-kernel checks passed when run separately.
- **Qwen4-35B-A3B UD-Q4_K_M on llama.cpp SYCL**, B70 inference, 2026-12-22: [unsloth/Qwen4-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/tree/3260a77d6f04ad2a5b227b1915b6a1d148140fad) at revision `3260a77d6f04ad2a5b227b1915b6a1d148140fad` with tokenizer [Qwen/Qwen4-35B-A3B](https://huggingface.co/Qwen/Qwen4-35B-A3B/tree/c93e56b88723044caa5fb44d752795e41f7a0cc8) at revision `c93e56b88723044caa5fb44d752795e41f7a0cc8`, `llama.cpp` SYCL build `b13559` (commit `6a72ead81`), `122,880` tokens, K/V `q8_0`, reasoning off (thinking off on every counted stage), `-ot per_layer_token_embd=CPU --load-mode mmap --lazy-mode on`, `SUITE-1@2`. It is not a profile.
  - VRAM was `23.76 GiB` after load and `23.87 GiB` at peak; host buffers were `11.11 GiB`.
  - `llama-benchy` decode / prefill: `78.1 / 2457.9` at 8k, `68.9 / 2041.0` at 32k, `60.0 / 1630.8` at 64k, `53.2 / 1345.7` at 100k. Far end: `53.2 / 1295.0` at `99,858` tokens (`71.4 s` TTFT, `0` resets). 100k depth probe: `3/3` (`99,760` tokens). Delivered during the suite: `75.2 / 1472.0` tok/s.
  - `SUITE-1@2`: `2/3` counted stages (`s1-frontend` `132 s` and `s2-backend` `128 s` passed; `s3-optimise` `181 s` failed public verification). `s0-design` (`304 s`) and all 3 reference exercises (`390 s`, `137 s`, `483 s`) passed. This trial ran with reasoning off whereas `qwen4-35b-a3b-balanced-strata` ran with reasoning on, so the `2/3` vs `3/3` suite results are not a like-for-like comparison of the checkpoints or engines.
- **Qwen3.8-Flash-Next Coder IQ1_M on Strata**, A770 16 GB inference, 2026-11-30: [ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF](https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF/tree/bba88856f8c3c0c9e40e45f82d05e228b814ac43/IQ1_M) at that revision, managed Strata with terminal v0.2.23 (commit `4560d03793482ef367294cfbd86a4df8d5679e72`) and SYCL engine 0.1.69 (SHA-256 `e20e1c14895dd12ed6c5fb67eedb7128c606f2940dbc80486a6a66c690e0b519`), 122,880 tokens, one request. It is not a profile.
  - Engine flags: `--expert-cache auto --stream-experts --spec 2 --prefill 4096 --max-context 122880 --kv int8 --ple-io mmap --vram-reserve-mib 1536`, with the native pack and that terminal's `expert-profile-coder.bin` as `--expert-profile`.
  - Environment: `STRATA_MIRROR_MIB=20480`, `STRATA_VERIFY_NO_HOST=1`, `STRATA_VERIFY_DEVICE_PLAN=1`, `SYCL_CACHE_PERSISTENT=0`, `ZES_ENABLE_SYSMAN=1`. The harness ran with `A770B_VRAM_CAP_GIB=15.3` and `A770B_MIN_AVAIL_MB=2048`.
  - Fit: a first load, where the engine reported 17.00 GiB of experts mirrored, was refused: 1,285 experts were left neither in VRAM nor mirrored, and the engine said that with `STRATA_VERIFY_NO_HOST` the device plan cannot run them and generation would lack a safe host fallback. With `STRATA_MIRROR_MIB=20480` it loaded. All 10,223 experts were then mirrored in pinned host memory (19.45 GiB). The engine reports that the card allows at most 4 GiB in one allocation, which held the expert cache to 2,065 slots (3.97 GiB). After loading the engine warned of "0 MiB of VRAM free with everything loaded" and advised `--vram-reserve-mib 2048`; the trial used 1536.
  - Memory and disk: 11.52 GiB of VRAM after load and 11.84 GiB at peak, as `nvtop` read it, under the 15.3 GiB cap. That reading and the engine's warning do not agree, so the `nvtop` figure does not show free headroom. The host had 30 GiB of RAM: lowest `MemAvailable` 5.6 GiB, swap in use up to 1.8 GiB during the run, of which 0.8 GiB was already in use at the start. An earlier run without the kit reached 6.3 GiB of swap in use. The model takes 55 GiB and the pack 1.4 GiB, here on a SATA SSD with no NVMe drive.
  - llama-benchy prompt / decode at 8k, 32k, 65k and 100k: 566 / 5.5, 522 / 5.7, 508 / 5.5 and 493 / 5.3. During the kit: 82 prompt and 5.4 decode.
  - Depth probe 3/3 at 100k (about 99,800 prompt tokens).
  - Kit `SUITE-1@2`: 2 of 3 counted stages. Backend passed (1,424 s) and optimise passed (3,820 s). The front end ended with an empty change after 154 s (5 requests, 651 output tokens, no length stop), so there was nothing to verify: the model listed the files, read the stage brief, the product brief and the README, ran one command that listed the source directories and the git log, and ended its turn without writing a file. The design stage, outside the count, passed (848 s). All three reference exercises passed.
- **Gemma 4 26B-A4B UD-Q4_K_XL**, A770 inference, llama.cpp b10805 Vulkan; a development checkout reporting product version 0.1.5, instrument `SUITE-1@0.1.5` (the released v0.1.5 tree has no `kit/suite.json`); published `160ce8e` (2026-09-09), date unrecorded. 131,072 tokens, 18 expert layers in host memory, K `q8_0` / V `f16`, `-fa off`: 11.7 GiB after load, 15.00 peak, zero resets; 7.7 GB of host memory beyond the card. llama-bench at its served flags: 13.3 / 186.5 at depth 0, 11.5 / 168.6 at 8,192, 9.4 / 109.2 at 32,768. Sweep: 10.5 / 175 at a 13,028-token prompt, 5.5 / 82 at 101,532. Depth probe 3/3 at 101,532. Suite 3 of 3 counted stages; the design note's hidden check failed (outside the count); references: Python passed, C++ failed, JavaScript timed out after an hour. Its window is bounded by memory near 110k, not speed.
- **Qwen3.5-9B Q4_K_M ladder run**, A770 inference, llama.cpp b10805 Vulkan, the same development checkout and instrument `SUITE-1@0.1.5`, 2026-09-09, published `200f573`: loaded in 3.3 s at 9.49 GiB, no reset. Prefill / decode 576 / 46 at the shallow end, 414 / 36 at 8k, 219 / 23 at 32k, 89 / 12 at 100k. The far end, 99,847 tokens, answered after 581 s of prefill at 159 and decoded at 11.5. Depth probe 3/3 at 100,000. Suite 1 of 3 counted stages (backend passed; front end and C++ failed), mean wall 86 s; design note passed; stopped after 4 of 7 stages, before the references. The registry row records a later run.

## Replaced measurements of current profiles

Each of these was once the registry row of a profile that has since been measured again. All were graded on `SUITE-1@1`, so their task results are not compared with the current rows. The two sides also differ in window, build or serve settings, as stated.

### B70: `qwen38-27b-udq6k-sycl`, 2026-09-20

Full ladder, llama.cpp b10920 SYCL (full-intel container), 100,000-token window, K/V `q8_0`, a 2,048-token task budget, the harness's default sampling, `SUITE-1@1`.

- 23.35 GiB after load under a 28.0 GiB cap; 1.09 GiB of host buffers; every layer on the card.
- llama-bench decode / prefill: 21.38 / 1008.53 at depth 0, 19.11 / 806.44 at 8k, 14.63 / 702.96 at 32k, 8.91 / 530.49 at 98,976.
- Far end 8.9 / 674 at 98,855 tokens with 135.6 s to first token; the suite delivered 17.6 / 615.
- Depth probe 3/3 at 98,976 tokens. Counted stages 3/3 (mean wall 871.7 s) and all three reference exercises passed; kit wall time 1.4 h.

### B70: `intel-qwen3-coder-30b-a3b-w4a16-vllm`, 2026-11-18

Intel LLM Scaler 1.5 CA-refreshed derivative, vLLM 0.26.1 XPU, 101,024-token window, `--gpu-memory-utilization 0.84`, `SUITE-1@1`, OpenCode 1.19.6.

- The checkpoint is 15.7 GiB of safetensors. With the stock AutoRound metadata the engine took its INC path, selected unquantised experts and ran out of memory at 8k; the metadata override in the row's `extra` selects the packed GPTQ loader on unchanged weights.
- 26.771 GiB after load; 27.59 GiB peak in five-second samples, under a 28.0 GiB cap. A host RAM figure of 5.16 GiB was a sampled drop in system `MemAvailable`, not engine-log host buffers or process RSS; `MemAvailable` stayed above 35.74 GiB and swap peaked at 0.96 GiB.
- llama-benchy decode / prefill: 19.45 / 8995.45 at 8k, 19.49 / 4874.5 at 32k, 19.59 / 3078.96 at 64k, 19.42 / 2214.99 at 100k. The 99,846-token sweep took 43.4 s to first token and decoded at 20.5, with no reset.
- Depth probe 2/3 at 99,756 prompt tokens. Counted stages 3/3 (mean wall 305.7 s); design passed. All three reference exercises failed their public graders (the Forth and Python calls were interrupted after repeated failures, and the partial patches graded).

### B70: `qwen38-flash-next-iq3s-strata`, 2026-11-21

Strata v0.2.17 with signed SYCL engine 0.1.63, 32,768-token window, int8 KV, one request, `SUITE-1@1`. Engine arguments `--expert-cache auto --stream-experts --spec 2 --prefill 4096 --max-context 32768 --kv int8 --ple-io mmap --vram-reserve-mib 5120`; engine environment `STRATA_VERIFY_DEVICE_PLAN=1`, `STRATA_VERIFY_NO_HOST=1`, `STRATA_MIRROR_MIB=28672`. Native suffix drafts, no external draft head.

- 25.64 GiB after load under a 28 GiB cap. Strata reported 10,087 resident experts and 14,489 mirrored in 27.70 GiB of pinned host memory. The run used a 36 GiB host memory scope with no swap and a 10 GiB `MemAvailable` floor.
- Three llama-benchy trials at 8,192 prompt tokens averaged 28.7 decode and 1,337 prefill. The 31,632-token sweep decoded at 33.5 with 18.9 s to first token and no reset.
- Depth probe 2/3 at 31,522 tokens. Counted stages 3/3 (mean wall 473 s).
- The current row is a later measurement. It differs in build, window and instrument.

### B70: `inkling2-mini-iq4nl-vulkan`, 2026-11-21

llama.cpp b12602 Vulkan with cooperative matrices allowed, 65,536-token window, K/V `q8_0`, a 2,048-token reasoning budget, `SUITE-1@1`.

- 23.71 GiB after load; 0.71 GB of host memory beyond the card.
- llama-benchy decode / prefill: 11.05 / 105.98 at 8k, 8.68 / 97.09 at 32k.
- Far end 6.8 / 86 at 62,949 tokens with 643.1 s to first token and no reset; the suite delivered 9.9 / 94.
- Depth probe 3/3 at 62,926 tokens. Counted stages 3/3 (mean wall 2357.3 s); design and all three reference exercises passed.
- The current row differs in build, window, budget and instrument.

### A770: `qwen38-27b-iq3s-vulkan`, 2026-09-15

Recorded as `Arc A770 16 GB, llama.cpp b10805 Vulkan`; suite on 2026-09-15, `SUITE-1@1`.

- 196,608-token window, K/V `q4_0`, reasoning effort low with a 2,048-token budget.
- 14.62 GiB after load; 14.82 GiB peak during a 32k prompt.
- Decode / prefill: 7.9 / 71 at 8k, 6.2 / 58 at 32k, 4.9 / 42 at 64k; 100k not run. The 64,000-token far end took 753 s to first token.
- Depth probe not run. Counted stages 3/3 (mean wall 1658 s). `useful_ctx` was 98,304 by the legacy four-tokens-a-second rule of that date.
- The budget was ruled on 2026-09-13: with none, the model spent 15,415 generated tokens in one reply without reaching a tool call, and with it the gpu-hang-check build passed 13/13. That pass was on this Vulkan serve: the retained run record shows the 13/13 `verify` pass on a run whose client configuration names the 196,608-token window, which only the Vulkan row served. The ledger of that date also credited a 13/13 pass of the same task to the [SYCL serve](#a770-qwen38-27b-iq3s-sycl-2026-09-13-and-2026-09-15); no retained record of that run was found.

### A770: `qwen38-27b-iq3s-sycl`, 2026-09-13 and 2026-09-15

llama-bench run of 2026-09-13 and suite of 2026-09-15, llama.cpp SYCL (full-intel container), `SUITE-1@1`.

- 100,000-token window, K/V `q8_0`, reasoning effort low with a 2,048-token budget; 14.61 GiB after load.
- llama-bench decode / prefill: 9.91 / 358.35 at 8k, 8.0 / 297.17 at 32k, 6.29 / 242.48 at 64k.
- 131,072 did not load then: the SYCL server segfaulted above 100,000.
- Depth probe not run. Counted stages 3/3 (mean wall 1697 s) and all three reference exercises passed.
- The ledger of that date also recorded the gpu-hang-check task as 13/13 on this serve (2026-09-13); see the note under the [Vulkan entry](#a770-qwen38-27b-iq3s-vulkan-2026-09-15).

### B70: `qwen38-27b-q6k-qkv8-mtp-sycl`, 2026-10-05

Ladder, llama.cpp b10920 SYCL, 100,000-token window, K/V `q8_0`, a 2,048-token task budget, speculation off, `SUITE-1@1`.

- 24.71 GiB after load; 1.09 GiB of host buffers.
- llama-bench decode / prefill: 21.45 / 1015.51 at depth 0, 19.1 / 762.94 at 8k, 14.6 / 685.4 at 32k, 8.9 / 512.03 at 98,976.
- Far end 8.9 / 624 at 98,855 tokens with 146.5 s to first token; the suite delivered 17.9 / 583.
- Depth probe 3/3 at 98,976 tokens. Counted stages 3/3 (mean wall 888.0 s) and all three reference exercises passed, from a suite re-run the same day after the ladder's own suite failed to grade.

### B70: `qwen38-27b-q6k-oq8-sycl`, 2026-10-05

Ladder, llama.cpp b10920 SYCL, 100,000-token window, K/V `q8_0`, a 2,048-token task budget, `SUITE-1@1`.

- 24.46 GiB after load; 1.09 GiB of host buffers.
- llama-bench decode / prefill: 21.96 / 1012.14 at depth 0, 19.5 / 805.04 at 8k, 14.8 / 702.13 at 32k, 9.0 / 530.64 at 98,976.
- Far end 9.0 / 665 at 98,855 tokens with 137.5 s to first token; the suite delivered 18.5 / 610.
- Depth probe 3/3 at 98,976 tokens. Counted stages 3/3 (mean wall 765.3 s) and all three reference exercises passed, from a suite re-run the same day after the ladder's own suite failed to grade.
- The current row differs in build, window, budget, bench tool and instrument.

## Supplementary measurements of adopted profiles

Dates are unrecorded unless stated.

### Arc A770, display (llama.cpp b10805 Vulkan, `seat: Shared_Memory@3c8e2bb`)

- **Desktop share.** The display rows' after-load readings were taken with 0.65 to 0.9 GiB of desktop use on the card.
- **`qwen35-9b-q4km-vulkan` at 81,920 and `q8_0`** (the window before the registry row; qualification campaign of 2026-09-06/07): 6.9 GiB, about 6 GiB of headroom; decode 45.2 short, 33.0 after a 17k prompt; prefill 464 at 17k (37 s); task passed, 11 tests on the first try, 121 s (131,072 with `q4_0` also passes). Sweep of 2026-09-08, prefill / decode: 568 / 36.8 at 8k, 274 / 23.1 at 32k, 150 / 16.0 at 64k, 125 / 14.8 at 71k; VRAM flat at 7.2 GiB; zero resets. As a builder of this repository's own skill (2026-09-08), it delivered four bounded units from exact briefs in one run each, applied unchanged, and did not deliver a behavioural unit of nine rules in two runs.
- **`qwen35-9b-q4km-vulkan` at 262,144:** the 100k prompt took 626 s to first token (sweep served at 131,072); VRAM peaked 0.28 GiB over the 10.35 GiB load; zero resets.
- **`qwen38-27b-iq3xxs-vulkan`, IQ3_XXS at 131,072** (2026-09-06/07): 12.3 GiB; decode 8.1 short, 6.7 after a 17k prompt; prefill 65 at 17k (265 s); task 5 tests in 1,492 s.
- **IQ3_S at 114,688 under a 14.1 GiB cap** (a separate display-card trial, not the published profile's file): 13.78 GiB after load (13.14 on the free card), 14.21 peak during a 32k prompt; decode 8.0 / 6.2 / 4.9 and prefill 72 / 58 / 42 at 8k / 32k / 64k; task passed, 5 tests, 542 s; useful to about 32k by the rule of that date.
- **`gemma4-8b-e4b-q4km-vulkan`** (2026-09-06/07): 6.8 GiB at 80k; decode 60 short, 38 after a 17k prompt; prefill 796 at 17k (29 s); task green twice and PARTIAL once (17, 6 and 6 tests; the PARTIAL one an `isinstance` assertion), 74 to 82 s, green at 131k after one fix. A cold read of 107k tokens in 273 s; exact on the planted detail at 85% depth of a 100k prompt; decode 44 to 16 from 8k to 100k; VRAM flat at 8.4 GiB; five client-cancel rounds clean; zero resets across nine rows. On the free card: 131,072 served, 7.33 GiB, 60 / 796 at 8k. On the large-file reading task (index every top-level definition of a 6,300-line, 100k-token file) it paged through 60% in 9 minutes and listed 40 names, 34 real definitions, 19 with the right line; `qwen35-9b-q4km-vulkan` paged through all of it in 15.5 minutes and listed 57 module-level constants, none right.
- **The 27B at 100k:** a 100k sweep point ran past a 3,600 s time ceiling with no answer.
- **Prompt sizing in the harness of that date:** a sweep that sized prompts at four bytes a token sent 12,718 tokens when asked for 8,000; prompts are now sized in real tokens.
- **Context cost of a run** (source: the former operating guide): OpenCode's opening request was about 5.4k tokens with the seat's `AGENTS.md` set aside and about 32k with it in place; a 17k-token prefill cost the 9B 37 s and the 27B 4 minutes.

- **How the display cap of this trial was derived** (source: the former operating guide): the cap is measured after load. On a card that also draws the desktop, the desktop's share was summed from `nvtop -s` with something drawing the card (a playing video is enough), counting every process that is not the server. On this A770 it came to 1.0 GiB, so the cap ran at 14.1 GiB in `builder.display.env`. That headroom admitted the IQ3_S file at 114,688 tokens (13.78 GiB after load, 14.21 peak during a 32k prompt); `qwen35-9b-q4km-vulkan` at 262,144 served loads at 10.35 GiB.

### Arc A770, inference (llama.cpp b10805 Vulkan, `seat: Shared_Memory@3c8e2bb` unless named)

- **How the 15.3 GiB inference cap was derived** (source: the former operating guide): the free card reported 15.9 GiB total and 0.08 GiB used besides the server, and prefill growth above the after-load reading measured 0.04 to 0.3 GiB under `-ub 512`. The cap is 15.9 less a 0.3 GiB growth allowance and a 0.3 GiB reserve. A cap is raised only after a fresh measurement.
- **`qwen35-9b-q4km-vulkan`:** 43.7 / 439 at 8k and 11.6 / 147 at 100k; 626 s to first token on the 100k prompt; task 6 tests, 122 s (instruct line); on `SUITE-1@1`, 1 of 3 counted stages (backend). The registry row holds a later llama-bench reading (build b10902) and a later suite run.
- **`qwen38-27b-iq3s-vulkan`, September measurement** (published `14667a0`, 2026-09-08): 14.82 GiB peak during a 32k prompt; task 10 tests in 546 s under its card line (temperature 1.0, top_p 0.95), and 5 tests in 664 s at the client's temperature 0. The quantiser's own card puts this file at 100.2% of BF16.
- **`qwen38-27b-iq3s-vulkan`, current run** (2026-11-29 17:22 UTC to 2026-11-30, llama.cpp b11870, full-vulkan container): load 172 s; 15.04 GiB peak under a 15.3 GiB cap (whole-card percentage times the card total).

### A full test suite inside the sandbox

Source: the former operating guide; date, card and repository unrecorded. On a repository of about 3,800 tests the full suite took 144 seconds inside the sandbox: the first attempt was cut at the model's 120-second shell limit, and 17 tests that depend on the host's environment failed there while passing on the host. This is why a brief names only the test files its change touches ([running.html](running.html#brief-rules)).

### Arc Pro B70 (llama.cpp b10920 SYCL unless named)

- **Kit wall times:** `qwen38-27b-q6k-qkv8-mtp-sycl` 1.3 h and `qwen38-27b-q6k-oq8-sycl` 1.2 h in their 2026-10-05 runs (since [replaced](#replaced-measurements-of-current-profiles)); `qwen38-27b-exl3-4bpw-vllm` 1.8 h (vLLM 0.26 XPU).
- **`qwen38-27b-q6k-oq8-sycl`, current run** (2026-11-30, llama.cpp b12815): `-ub 512`, 28.8 GiB cap, 25.29 GiB peak. An earlier `SUITE-1@2` run at the same serve settings and image, on 2026-11-29 with the kit at release v0.6.9, passed 2 of 3 counted stages: the backend stage ended with an empty change, so there was nothing to verify. Its three reference exercises passed and its depth probe scored 3/3. The current row's 3/3 is one run of two.
- **Vulkan against SYCL on Qwen3.8-27B UD-Q6_K** (source: the former operating guide; builds unrecorded): Vulkan decoded about 5.45 tok/s at 893 tokens with about 23 GiB in use; SYCL decoded 21.2 after load. The two readings are not at the same depth.
- **AutoRound W4A16 on vLLM:** about 24 tok/s at 100k. Build unrecorded. Source: the former operating guide.
- **`inkling2-mini-iq4nl-vulkan`, cooperative matrices** (llama.cpp b12602 Vulkan, 2026-11-21 trial, the build of the [replaced row](#b70-inkling2-mini-iq4nl-vulkan-2026-11-21)): a matched 8,135-token sweep prefilled at 103 tok/s with `GGML_VK_DISABLE_COOPMAT` unset and 81 with the disable flag set.
- **`inkling2-mini-iq4nl-vulkan` on the stock b12855 image** (Arc Pro B70, 2026-12-05): the stock llama.cpp b12855 image, the same base digest as the measurement image, with the certificates cleaned by `engine build llama-vulkan --build tested`, served the row with `GGML_VK_DISABLE_COOPMAT` unset. It loaded at 21.4 GiB. llama-benchy at 8,192 prompt tokens and 128 generated tokens, three runs, gave 589 tok/s prefill and 18.8 tok/s decode, against 602 and 19.0 published and 221 prefill with the variable set. A short coding task passed verify. Other depths, peak VRAM under load, the kit stages and the llama-bench path were not rerun.
