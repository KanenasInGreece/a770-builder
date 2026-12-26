"""Tests for harness.engine_evidence parsers, GGUF reader, and CLI."""

import hashlib
import json
import os
import struct
from pathlib import Path

import pytest

import harness.engine_evidence as engine_evidence
from harness.engine_evidence import (
    gguf_tensor_mix,
    gguf_tensor_mix_path,
    main as main_cli,
    model_weight_hashes,
    parse_llamacpp_log,
    parse_prometheus,
    parse_vllm_log,
    stage_counters,
    tensor_bytes,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "engine"
VLLM_LOG_FIXTURE = FIXTURES_DIR / "vllm-xpu-gptq.log"
VLLM_PROM_FIXTURE = FIXTURES_DIR / "vllm-metrics.prom"
LLAMACPP_SYCL_LV4_FIXTURE = FIXTURES_DIR / "llamacpp-sycl-lv4.log"


def test_vllm_log_fixture():
    """Verify parse_vllm_log on the real captured vLLM fixture."""
    text = VLLM_LOG_FIXTURE.read_text(encoding="utf-8")
    parsed = parse_vllm_log(text)

    assert parsed["engine"] == "vllm"
    assert parsed["version"] == "0.21.1.dev18+g8df6feb7d"
    assert parsed["activation_dtype"] == "float16"
    assert parsed["quantization"] == "gptq"
    assert parsed["kv_cache_dtype"] == "auto"
    assert parsed["load_gib"] == 16.78
    assert parsed["kv_cache_tokens"] == 138692
    assert parsed["max_concurrency"] == 4.23
    assert parsed["compile_s"] == 68.57

    assert any("gptq_gemm" in line for line in parsed["kernel_lines"])
    assert not any("XPUwNa16LinearKernel" in line for line in parsed["kernel_lines"])
    assert parsed["attention_backend"] == "flash_attn 2"


def test_prometheus_fixture_and_counters():
    """Verify Prometheus metrics parsing and counter differencing."""
    text = VLLM_PROM_FIXTURE.read_text(encoding="utf-8")
    parsed = parse_prometheus(text)

    assert isinstance(parsed, dict)
    assert len(parsed) > 0

    diff_zero = stage_counters(parsed, parsed, engine="vllm")
    assert diff_zero["restarted"] is False
    assert diff_zero["prompt_tokens"] == 0.0
    assert diff_zero["generation_tokens"] == 0.0
    assert diff_zero["requests"] == 0.0
    assert diff_zero["finished_requests"] == 0.0
    assert diff_zero["prefill_s"] == 0.0
    assert diff_zero["decode_s"] == 0.0

    # R1 test: on the fixture against empty, decode_tps == request_generation_tokens_sum / request_decode_time_seconds_sum
    diff_fixture = stage_counters({}, parsed, engine="vllm")
    gen_sum = [v for (n, _), v in parsed.items() if n == "vllm:request_generation_tokens_sum"][0]
    decode_sum = [v for (n, _), v in parsed.items() if n == "vllm:request_decode_time_seconds_sum"][0]
    prompt_sum = [v for (n, _), v in parsed.items() if n == "vllm:request_prompt_tokens_sum"][0]
    prefill_sum = [v for (n, _), v in parsed.items() if n == "vllm:request_prefill_time_seconds_sum"][0]

    assert diff_fixture["decode_tps"] == gen_sum / decode_sum
    assert diff_fixture["prefill_tps"] == prompt_sum / prefill_sum
    assert diff_fixture["finished_requests"] == 9.0
    assert diff_fixture["requests"] == 9.0
    assert diff_fixture["requests_by_reason"]["stop"] == 9.0
    assert sum(v for k, v in diff_fixture["requests_by_reason"].items() if k != "stop") == 0.0

    # Verify R4: duplicate keys dropped
    assert "requests_by_finished_reason" not in diff_fixture
    assert "ttft_p50_s" not in diff_fixture
    assert "itl_p50_s" not in diff_fixture
    assert "inter_token_latency_median_s" not in diff_fixture
    assert "inter_token_latency_p90_s" not in diff_fixture

    # Test synthetic delta on request generation histogram sum
    after_larger = dict(parsed)
    gen_sum_key = [k for k in parsed if k[0] == "vllm:request_generation_tokens_sum"][0]
    decode_key = [k for k in parsed if k[0] == "vllm:request_decode_time_seconds_sum"][0]
    after_larger[gen_sum_key] = parsed[gen_sum_key] + 100.0
    after_larger[decode_key] = parsed[decode_key] + 10.0

    diff_large = stage_counters(parsed, after_larger, engine="vllm")
    assert diff_large["request_generation_tokens"] == 100.0
    assert diff_large["decode_s"] == 10.0
    assert diff_large["decode_tps"] == 10.0

    after_smaller = dict(parsed)
    prompt_key = [k for k in parsed if k[0] == "vllm:prompt_tokens_total"][0]
    after_smaller[prompt_key] = parsed[prompt_key] - 50.0

    diff_restarted = stage_counters(parsed, after_smaller, engine="vllm")
    assert diff_restarted["restarted"] is True


def test_histogram_quantile_known_buckets():
    """Verify median and p90 calculation on known linear buckets."""
    prom_text = (
        'vllm:time_to_first_token_seconds_bucket{engine="0",le="10.0"} 0.0\n'
        'vllm:time_to_first_token_seconds_bucket{engine="0",le="20.0"} 2.0\n'
        'vllm:time_to_first_token_seconds_bucket{engine="0",le="40.0"} 3.0\n'
        'vllm:time_to_first_token_seconds_bucket{engine="0",le="+Inf"} 3.0\n'
    )
    parsed = parse_prometheus(prom_text)
    diff = stage_counters({}, parsed, engine="vllm")
    assert diff["ttft_median_s"] == 17.5
    assert diff["ttft_p90_s"] == 34.0


def _build_synthetic_gguf(include_unknown: bool = False) -> bytes:
    t_count = 4 if include_unknown else 3
    buf = bytearray()
    buf.extend(b"GGUF")
    buf.extend(struct.pack("<IQQ", 3, t_count, 2))

    k1 = b"general.architecture"
    buf.extend(struct.pack("<Q", len(k1)))
    buf.extend(k1)
    buf.extend(struct.pack("<I", 8))
    v1 = b"test_architecture"
    buf.extend(struct.pack("<Q", len(v1)))
    buf.extend(v1)

    k2 = b"general.file_type"
    buf.extend(struct.pack("<Q", len(k2)))
    buf.extend(k2)
    buf.extend(struct.pack("<I", 4))
    buf.extend(struct.pack("<I", 14))

    # Tensor 1: Q8_0 (64 elements -> 68 bytes)
    t1_name = b"blk.0.weight"
    buf.extend(struct.pack("<Q", len(t1_name)))
    buf.extend(t1_name)
    buf.extend(struct.pack("<I", 1))
    buf.extend(struct.pack("<Q", 64))
    buf.extend(struct.pack("<IQ", 8, 0))

    # Tensor 2: Q6_K (256 elements -> 210 bytes) with .nextn.
    t2_name = b"blk.64.nextn.weight"
    buf.extend(struct.pack("<Q", len(t2_name)))
    buf.extend(t2_name)
    buf.extend(struct.pack("<I", 1))
    buf.extend(struct.pack("<Q", 256))
    buf.extend(struct.pack("<IQ", 14, 68))

    # Tensor 3: F32 (8 elements -> 32 bytes)
    t3_name = b"output.weight"
    buf.extend(struct.pack("<Q", len(t3_name)))
    buf.extend(t3_name)
    buf.extend(struct.pack("<I", 1))
    buf.extend(struct.pack("<Q", 8))
    buf.extend(struct.pack("<IQ", 0, 278))

    if include_unknown:
        t4_name = b"unknown.weight"
        buf.extend(struct.pack("<Q", len(t4_name)))
        buf.extend(t4_name)
        buf.extend(struct.pack("<I", 1))
        buf.extend(struct.pack("<Q", 16))
        buf.extend(struct.pack("<IQ", 999, 310))

    return bytes(buf)


def test_gguf_tensor_mix(tmp_path):
    """Verify GGUF binary header and tensor info parsing."""
    raw = _build_synthetic_gguf(include_unknown=True)
    res = gguf_tensor_mix(raw)

    assert tensor_bytes(8, 64) == 68
    assert tensor_bytes(14, 256) == 210
    assert tensor_bytes(0, 8) == 32
    assert res["total_bytes"] == 310

    mix_sum = sum(res["mix"].values())
    assert abs(mix_sum - 100.0) <= 0.1

    assert res["file_type"] == 14
    assert res["architecture"] == "test_architecture"
    assert res["prediction_head_tensors"] == 1
    assert "type_999" in res["unknown_types"]

    test_file = tmp_path / "model.gguf"
    test_file.write_bytes(raw)
    file_res = gguf_tensor_mix_path(test_file)
    assert file_res["mix"] == res["mix"]
    assert file_res["total_bytes"] == res["total_bytes"]


def test_gguf_security_limits_refused(tmp_path):
    """Verify R2 & R3: corrupt or excessive lengths in GGUF stream are refused quickly."""
    # 1. Key length > 65536
    buf1 = bytearray(b"GGUF")
    buf1.extend(struct.pack("<IQQ", 3, 0, 1))
    buf1.extend(struct.pack("<Q", 70_000))
    buf1.extend(b"x" * 64)
    p1 = tmp_path / "huge_key.gguf"
    p1.write_bytes(buf1)

    res1 = gguf_tensor_mix_path(p1)
    assert res1["tensor_count"] is None
    assert res1["total_bytes"] is None
    assert res1["prediction_head_tensors"] is None
    assert any("exceeds limit" in n for n in res1["notes"])

    # 2. Tensor count > 1,000,000
    buf2 = bytearray(b"GGUF")
    buf2.extend(struct.pack("<IQQ", 3, 2_000_000, 0))
    p2 = tmp_path / "huge_tensor_count.gguf"
    p2.write_bytes(buf2)

    res2 = gguf_tensor_mix_path(p2)
    assert res2["tensor_count"] is None
    assert any("exceeds limit" in n for n in res2["notes"])

    # 3. KV count > 100,000
    buf3 = bytearray(b"GGUF")
    buf3.extend(struct.pack("<IQQ", 3, 0, 200_000))
    p3 = tmp_path / "huge_kv_count.gguf"
    p3.write_bytes(buf3)

    res3 = gguf_tensor_mix_path(p3)
    assert res3["tensor_count"] is None
    assert any("exceeds limit" in n for n in res3["notes"])

    # 4. Missing file yields None for counts/bytes (R3)
    res_missing = gguf_tensor_mix_path(tmp_path / "nonexistent.gguf")
    assert res_missing["file_type"] is None
    assert res_missing["architecture"] is None
    assert res_missing["tensor_count"] is None
    assert res_missing["total_bytes"] is None
    assert res_missing["prediction_head_tensors"] is None
    assert any("not found" in n for n in res_missing["notes"])


def test_llamacpp_log():
    """Verify parse_llamacpp_log on simulated real line excerpts."""
    sample = """
main: build: 10920 (eafe15a5e)
load_backend: loaded SYCL backend
llama_model_load: print_info: file type   = Q6_K
llama_model_load: offloaded 65/65 layers to GPU
llama_kv_cache: K (q8_0): 1024 MiB, V (q8_0): 1024 MiB
llama_model_load: flash_attn = 1
ggml_sycl: using device Intel GPU
"""
    parsed = parse_llamacpp_log(sample)
    assert parsed["engine"] == "llama.cpp"
    assert parsed["build"] == "10920 (eafe15a5e)"
    assert parsed["backend"] == "SYCL"
    assert parsed["offload"] == {"layers": 65, "of": 65}
    assert parsed["file_type"] == "Q6_K"
    assert parsed["kv_cache"] == {
        "k_type": "q8_0",
        "v_type": "q8_0",
        "k_mib": 1024,
        "v_mib": 1024,
    }
    assert parsed["flash_attn"] == "1"
    assert any("offloaded" in l for l in parsed["kernel_lines"])
    assert any("SYCL" in l for l in parsed["kernel_lines"])


def test_llamacpp_sycl_lv4_fixture():
    """Verify parse_llamacpp_log on the real llama.cpp b10920 SYCL log captured at -lv 4 (C11-W2 fixture): every
    field the new -lv 4 lines carry, asserted against what this real capture actually has — including the fields
    it does NOT have (backend, sampler), because the capture is a cold start with no request served."""
    text = LLAMACPP_SYCL_LV4_FIXTURE.read_text(encoding="utf-8")
    parsed = parse_llamacpp_log(text)

    assert parsed["engine"] == "llama.cpp"
    # "common_params_print_info: build 10920 (eafe15a5e) with IntelLLVM 2025.3.3 for Linux x86_64"
    assert parsed["build"] == "10920 (eafe15a5e)"
    assert parsed["compiler"] == "IntelLLVM 2025.3.3"
    # this fixture never prints "load_backend: loaded <X> backend" at -lv 4, so the backend is read from the device
    # line's id ("SYCL0") instead
    assert parsed["backend"] == "SYCL"
    # "  - SYCL0   : Intel(R) Arc(TM) Pro B70 Graphics (32656 MiB, 32581 MiB free)"
    assert parsed["device"] == {"name": "Intel(R) Arc(TM) Pro B70 Graphics", "total_mib": 32656.0}
    # "load_tensors: offloaded 66/66 layers to GPU"
    assert parsed["offload"] == {"layers": 66, "of": 66}
    # "print_info: file type   = Q6_K"
    assert parsed["file_type"] == "Q6_K"
    # "llama_model_loader: - type <x>:  N tensors", one line per type; 866 tensors total (the loader's own count)
    assert parsed["tensor_type_counts"] == {
        "f32": 360, "q8_0": 154, "q4_K": 2, "q5_K": 104, "q6_K": 241, "iq4_nl": 2, "iq4_xs": 3,
    }
    assert sum(parsed["tensor_type_counts"].values()) == 866
    # "load_tensors: SYCL0 model buffer size = 19625.41 MiB" — the device-side buffer, not a host one
    assert parsed["model_buffer_mib"] == 19625.41
    # every "<name>_Host <kind> buffer size = N MiB" line: model 994.63, output 0.95, compute 118.03
    assert parsed["host_buffers"] == [
        {"name": "SYCL_Host model", "mib": 994.63},
        {"name": "SYCL_Host output", "mib": 0.95},
        {"name": "SYCL_Host compute", "mib": 118.03},
    ]
    assert parsed["host_buffers_mib"] == round(994.63 + 118.03 + 0.95, 2)
    # "llama_kv_cache: size = 3323.50 MiB (100096 cells, ...), K (q8_0): 1661.75 MiB, V (q8_0): 1661.75 MiB"
    assert parsed["kv_cache"] == {"k_type": "q8_0", "v_type": "q8_0", "k_mib": 1661.75, "v_mib": 1661.75}
    # "llama_context: flash_attn            = enabled"
    assert parsed["flash_attn"] == "enabled"
    # 15 "model has unused tensor ... (size = N bytes) -- ignoring" lines (the unused blk.64.* nextn tensors)
    assert parsed["unused_tensors"] == 15
    assert parsed["unused_bytes"] == 351008768
    # this fixture never serves a request, so llama.cpp never prints "sampler params:" — sampler stays None
    assert parsed["sampler"] is None
    assert any("offloaded" in line for line in parsed["kernel_lines"])
    # kernel_lines must carry the message, not the "0.00.949.864 I " elapsed-time/level prefix glued in front
    assert not any(line.split(" ", 1)[0][0].isdigit() for line in parsed["kernel_lines"])


def test_llamacpp_cpu_mapped_buffers_stay_host_and_leave_the_device_buffer():
    """A mmap load prints CPU_Mapped model buffers before the device buffer. Those lines are host
    memory. The device model buffer is the first buffer that is not CPU, CPU_*, or *_Host."""
    sample = """
load_tensors:   CPU_Mapped model buffer size =   333.44 MiB
load_tensors:        SYCL0 model buffer size = 21657.78 MiB
load_tensors:   CPU_Mapped model buffer size = 10986.57 MiB
llama_context:  SYCL_Host  output buffer size =     0.95 MiB
sched_reserve:  SYCL_Host compute buffer size =    55.89 MiB
"""
    parsed = parse_llamacpp_log(sample)
    assert parsed["model_buffer_mib"] == 21657.78
    assert parsed["host_buffers"] == [
        {"name": "CPU_Mapped model", "mib": 333.44},
        {"name": "CPU_Mapped model", "mib": 10986.57},
        {"name": "SYCL_Host output", "mib": 0.95},
        {"name": "SYCL_Host compute", "mib": 55.89},
    ]
    assert parsed["host_buffers_mib"] == 11376.85


def test_llamacpp_sampler_params_block_when_a_request_was_served():
    """The real fixture above never serves a request, so it has no "sampler params:" block to assert against —
    this drives that block synthetically (llama.cpp's own multi-line indented format) to prove the five sampling
    numbers this project tracks are read out of it correctly."""
    sample = """
main: build: 10920 (eafe15a5e)
sampler params:
\trepeat_last_n = 64, repeat_penalty = 1.100, frequency_penalty = 0.000, presence_penalty = 0.000
\ttop_k = 20, top_p = 0.950, min_p = 0.050, temp = 1.000
sampler chain: logits -> top-k -> top-p -> min-p -> temp -> softmax -> dist
"""
    parsed = parse_llamacpp_log(sample)
    assert parsed["sampler"] == {
        "top_k": 20, "top_p": 0.95, "min_p": 0.05, "temp": 1.0, "repeat_penalty": 1.1,
    }


def test_cli_log_reads_the_fixture_from_stdin_with_dash(tmp_path, monkeypatch, capsys):
    """--log - (C11-W2, for piping `docker logs` straight in) reads stdin instead of a file path."""
    import io
    out_file = tmp_path / "evidence.json"
    monkeypatch.setattr("sys.stdin", io.StringIO(LLAMACPP_SYCL_LV4_FIXTURE.read_text(encoding="utf-8")))
    rc = main_cli([
        "log",
        "--engine", "llama.cpp",
        "--log", "-",
        "--out", str(out_file),
    ])
    assert rc == 0
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["source"] == "-"
    assert data["build"] == "10920 (eafe15a5e)"
    assert "notes" not in data


def test_cli_log_sglang_writes_null_rates(tmp_path):
    """sglang is not a llama.cpp or vllm counter source, so rates stay null and tok/s is not invented."""
    log = tmp_path / "sglang.log"
    log.write_text("decode 42.0 tok/s\n", encoding="utf-8")
    out = tmp_path / "out.json"
    rc = main_cli(["log", "--engine", "sglang", "--log", str(log), "--out", str(out)])
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["engine"] == "sglang"
    assert data["rates"] is None
    assert data["notes"] == ["this log is not a llama.cpp or vllm counter source"]
    assert "42.0" not in out.read_text(encoding="utf-8")


def test_cli_diff_rejects_sglang():
    """The diff command stays limited to vllm and llama.cpp."""
    with pytest.raises(SystemExit) as caught:
        main_cli(["diff", "--engine", "sglang", "before.prom", "after.prom"])
    assert caught.value.code == 2


def test_cli_log_vllm_fixture(tmp_path):
    """Verify CLI log command outputs valid JSON with source."""
    out_file = tmp_path / "evidence.json"
    rc = main_cli([
        "log",
        "--engine", "vllm",
        "--log", str(VLLM_LOG_FIXTURE),
        "--out", str(out_file),
    ])
    assert rc == 0
    assert out_file.is_file()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["source"] == str(VLLM_LOG_FIXTURE)
    assert data["version"] == "0.21.1.dev18+g8df6feb7d"


def test_cli_diff_fixture_against_itself(capsys):
    """Verify CLI diff on identical metrics prints zero differences."""
    rc = main_cli([
        "diff",
        "--engine", "vllm",
        str(VLLM_PROM_FIXTURE),
        str(VLLM_PROM_FIXTURE),
    ])
    assert rc == 0
    captured = capsys.readouterr().out
    data = json.loads(captured)
    assert data["restarted"] is False
    assert data["prompt_tokens"] == 0.0
    assert data["generation_tokens"] == 0.0


def test_cli_missing_files_give_exit_0_and_notes(tmp_path, capsys):
    """Verify missing inputs produce exit 0 and note entries without crashing."""
    out_file = tmp_path / "missing_log_out.json"
    rc_log = main_cli([
        "log",
        "--engine", "vllm",
        "--log", "/nonexistent/path/server.log",
        "--out", str(out_file),
    ])
    assert rc_log == 0
    log_data = json.loads(out_file.read_text(encoding="utf-8"))
    assert log_data["engine"] == "vllm"
    assert "notes" in log_data
    assert len(log_data["notes"]) > 0

    rc_diff = main_cli([
        "diff",
        "--engine", "vllm",
        "/nonexistent/path/before.prom",
        str(VLLM_PROM_FIXTURE),
    ])
    assert rc_diff == 0
    captured = capsys.readouterr().out
    diff_data = json.loads(captured)
    assert "notes" in diff_data
    assert len(diff_data["notes"]) > 0


def test_llamacpp_counters_do_not_count_decode_calls_as_requests():
    """n_decode_total counts decode calls, not requests: requests stay unknown, decode_calls carries it."""
    before = parse_prometheus("llamacpp:n_decode_total 100\nllamacpp:prompt_tokens_total 10\nllamacpp:tokens_predicted_total 5\n")
    after = parse_prometheus("llamacpp:n_decode_total 3898\nllamacpp:prompt_tokens_total 7271\nllamacpp:tokens_predicted_total 3786\n")
    c = stage_counters(before, after, "llama.cpp")
    assert c["requests"] is None and c["finished_requests"] is None
    assert c["decode_calls"] == 3798


def test_llamacpp_backend_from_the_device_line_when_no_load_backend_line():
    text = (FIXTURES_DIR / "llamacpp-sycl-lv4.log").read_text()
    assert "load_backend" not in text
    assert parse_llamacpp_log(text)["backend"] == "SYCL"


def test_model_weight_hashes_single_file_and_directory_skip_dotfiles(tmp_path):
    """Single files, symlinks, and directory trees hash deterministically and skip dotfiles."""
    single = tmp_path / "weights.gguf"
    payload = b"hello-gguf-weights"
    single.write_bytes(payload)
    expected_single = {
        "path": "weights.gguf",
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    assert model_weight_hashes(single) == [expected_single]

    link = tmp_path / "alias.gguf"
    link.symlink_to(single)
    assert model_weight_hashes(link) == [
        {
            "path": "alias.gguf",
            "bytes": len(payload),
            "sha256": expected_single["sha256"],
        }
    ]

    model_dir = tmp_path / "model_dir"
    (model_dir / "nested").mkdir(parents=True)
    (model_dir / ".git").mkdir()
    (model_dir / ".git" / "config").write_text("ignored", encoding="utf-8")
    (model_dir / ".DS_Store").write_bytes(b"ignored")
    f_b = model_dir / "b.safetensors"
    f_a = model_dir / "nested" / "a.safetensors"
    f_b.write_bytes(b"bbb")
    f_a.write_bytes(b"aaaa")
    f_link = model_dir / "c_link.safetensors"
    f_link.symlink_to(single)

    hashes = model_weight_hashes(model_dir)
    assert hashes == [
        {"path": "b.safetensors", "bytes": 3, "sha256": hashlib.sha256(b"bbb").hexdigest()},
        {"path": "c_link.safetensors", "bytes": len(payload), "sha256": expected_single["sha256"]},
        {"path": "nested/a.safetensors", "bytes": 4, "sha256": hashlib.sha256(b"aaaa").hexdigest()},
    ]


def test_model_weight_hashes_cache_hit_invalidation_and_corrupt_recovery(tmp_path, monkeypatch):
    """Cache hits skip re-hashing, mtime/byte changes invalidate, and corrupt caches rebuild."""
    model = tmp_path / "model.gguf"
    model.write_bytes(b"v1-weights")
    cache = tmp_path / "cache" / "model-hashes.json"

    first = model_weight_hashes(model, cache_path=cache)
    assert cache.is_file()
    assert not [p for p in cache.parent.iterdir() if p.name.startswith(".")]
    real_key = os.path.realpath(model)
    cached_doc = json.loads(cache.read_text(encoding="utf-8"))
    assert cached_doc[real_key]["sha256"] == first[0]["sha256"]

    monkeypatch.setattr(
        engine_evidence,
        "_sha256_file",
        lambda _p: (_ for _ in ()).throw(AssertionError("cache hit re-read file")),
    )
    second = model_weight_hashes(model, cache_path=cache)
    assert second == first

    # An mtime_ns change with identical bytes invalidates the cache entry.
    monkeypatch.undo()
    st = os.stat(real_key)
    os.utime(real_key, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    model.write_bytes(b"v2-weights-longer")
    third = model_weight_hashes(model, cache_path=cache)
    assert third[0]["bytes"] == len(b"v2-weights-longer")
    assert third[0]["sha256"] == hashlib.sha256(b"v2-weights-longer").hexdigest()

    # Corrupt JSON and non-dict JSON both rebuild cleanly without crashing.
    for broken in ("{not valid json", "[]"):
        cache.write_text(broken, encoding="utf-8")
        rebuilt = model_weight_hashes(model, cache_path=cache)
        assert rebuilt == third
        assert isinstance(json.loads(cache.read_text(encoding="utf-8")), dict)


def test_cli_log_image_id_weight_hashes_and_atomic_out_all_engines(tmp_path):
    """--image-id and --hash-cache attach image_id and weight_hashes on llama.cpp, vllm, and sglang."""
    gguf_file = tmp_path / "sample.gguf"
    gguf_bytes = _build_synthetic_gguf(include_unknown=False)
    gguf_file.write_bytes(gguf_bytes)
    expected_gguf_hash = hashlib.sha256(gguf_bytes).hexdigest()

    model_dir = tmp_path / "hf-model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"quantization_config": {"bits": 4}}), encoding="utf-8")
    (model_dir / "model.safetensors").write_bytes(b"tensor-bytes")

    cache = tmp_path / "hash-cache.json"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    # llama.cpp with single GGUF file + image-id + hash-cache
    llama_out = out_dir / "llama.json"
    rc_llama = main_cli([
        "log",
        "--engine", "llama.cpp",
        "--log", str(LLAMACPP_SYCL_LV4_FIXTURE),
        "--model", str(gguf_file),
        "--image-id", "sha256:" + ("1" * 64),
        "--hash-cache", str(cache),
        "--out", str(llama_out),
    ])
    assert rc_llama == 0
    llama_data = json.loads(llama_out.read_text(encoding="utf-8"))
    assert llama_data["image_id"] == "sha256:" + ("1" * 64)
    assert llama_data["weight_hashes"] == [
        {"path": "sample.gguf", "bytes": len(gguf_bytes), "sha256": expected_gguf_hash}
    ]
    assert llama_data["gguf"]["architecture"] == "test_architecture"

    # vllm with model directory + whitespace image-id (omitted)
    vllm_out = out_dir / "vllm.json"
    rc_vllm = main_cli([
        "log",
        "--engine", "vllm",
        "--log", str(VLLM_LOG_FIXTURE),
        "--model", str(model_dir),
        "--image-id", "   ",
        "--hash-cache", str(cache),
        "--out", str(vllm_out),
    ])
    assert rc_vllm == 0
    vllm_data = json.loads(vllm_out.read_text(encoding="utf-8"))
    assert "image_id" not in vllm_data
    assert [entry["path"] for entry in vllm_data["weight_hashes"]] == ["config.json", "model.safetensors"]
    assert vllm_data["checkpoint_config"]["bits"] == 4

    # sglang preserves rates=None and notes while attaching image_id and weight_hashes
    sglang_log = tmp_path / "sglang.log"
    sglang_log.write_text("decode 42.0 tok/s\n", encoding="utf-8")
    sglang_out = out_dir / "sglang.json"
    rc_sglang = main_cli([
        "log",
        "--engine", "sglang",
        "--log", str(sglang_log),
        "--model", str(model_dir),
        "--image-id", "sha256:" + ("2" * 64),
        "--hash-cache", str(cache),
        "--out", str(sglang_out),
    ])
    assert rc_sglang == 0
    sglang_raw = sglang_out.read_text(encoding="utf-8")
    sglang_data = json.loads(sglang_raw)
    assert sglang_data["engine"] == "sglang"
    assert sglang_data["rates"] is None
    assert sglang_data["notes"] == ["this log is not a llama.cpp or vllm counter source"]
    assert "42.0" not in sglang_raw
    assert sglang_data["image_id"] == "sha256:" + ("2" * 64)
    assert [entry["path"] for entry in sglang_data["weight_hashes"]] == ["config.json", "model.safetensors"]

    # Atomic writes must leave no dot-prefixed temp files behind.
    assert not [p for p in out_dir.iterdir() if p.name.startswith(".")]


def test_model_weight_hashes_cache_write_failure_records_note_and_returns_hashes(tmp_path):
    """A cache write failure records a note and still returns the computed weight hashes."""
    model = tmp_path / "model.gguf"
    payload = b"cache-fail-weights"
    model.write_bytes(payload)
    not_a_dir = tmp_path / "not-a-dir"
    not_a_dir.write_bytes(b"blocker")
    bad_cache = not_a_dir / "model-hashes.json"

    notes: list[str] = []
    hashes = model_weight_hashes(model, cache_path=bad_cache, notes=notes)
    assert hashes == [
        {"path": "model.gguf", "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    ]
    assert len(notes) == 1
    assert "cannot write weight hash cache" in notes[0]

    # CLI log attaches weight_hashes and preserves the cache write warning in notes.
    out_file = tmp_path / "cli-out.json"
    rc = main_cli([
        "log",
        "--engine", "llama.cpp",
        "--log", str(LLAMACPP_SYCL_LV4_FIXTURE),
        "--model", str(model),
        "--hash-cache", str(bad_cache),
        "--out", str(out_file),
    ])
    assert rc == 0
    cli_data = json.loads(out_file.read_text(encoding="utf-8"))
    assert cli_data["weight_hashes"] == hashes
    assert any("cannot write weight hash cache" in n for n in cli_data.get("notes", []))


def test_model_weight_hashes_symlinked_subdir_cycles_and_unreadable_subdir(tmp_path):
    """Symlinked subdirs traverse once, directory cycles do not loop, and unreadable subdirs add notes."""
    external = tmp_path / "external"
    external.mkdir()
    ext_file = external / "shard.safetensors"
    ext_file.write_bytes(b"external-shard")

    model_dir = tmp_path / "model"
    sub = model_dir / "sub"
    sub.mkdir(parents=True)
    (model_dir / "root.safetensors").write_bytes(b"root")
    (sub / "inner.safetensors").write_bytes(b"inner")
    # Cycle back to root and duplicate symlink to sub + external symlinked subdir.
    (sub / "cycle").symlink_to(model_dir, target_is_directory=True)
    (model_dir / "sub_alias").symlink_to(sub, target_is_directory=True)
    (model_dir / "ext_link").symlink_to(external, target_is_directory=True)

    unreadable = model_dir / "unreadable"
    unreadable.mkdir()
    (unreadable / "hidden.safetensors").write_bytes(b"secret")
    unreadable.chmod(0o000)

    notes: list[str] = []
    try:
        hashes = model_weight_hashes(model_dir, notes=notes)
    finally:
        unreadable.chmod(0o755)

    paths = [item["path"] for item in hashes]
    assert "root.safetensors" in paths
    assert "sub/inner.safetensors" in paths
    assert "ext_link/shard.safetensors" in paths
    # Duplicate sub_alias is skipped via visited (st_dev, st_ino).
    assert not any(p.startswith("sub_alias/") for p in paths)
    assert not any("cycle" in p for p in paths)
    if os.geteuid() != 0:
        assert "unreadable/hidden.safetensors" not in paths
        assert any("cannot scan model directory" in n for n in notes)


def test_attach_weights_hashes_strata_assets_and_artifact_files(tmp_path, monkeypatch):
    import hashlib
    from engine_evidence import attach_weights, main as ev_main

    models = tmp_path / "models"
    pack = models / "Demo-Pack"
    tok = pack / "tokenizer"
    tok.mkdir(parents=True)
    monkeypatch.setenv("A770B_MODELS", str(models))
    monkeypatch.delenv("A770B_MODEL_STORE", raising=False)

    ple = pack / "demo-ple.gguf"
    ple_bytes = b"ple-content"
    ple.write_bytes(ple_bytes)
    strata_bin = pack / "demo.strata"
    strata_bytes = b"strata-content"
    strata_bin.write_bytes(strata_bytes)
    tok_file = tok / "tokenizer.json"
    tok_bytes = b'{"model":{"type":"BPE"}}'
    tok_file.write_bytes(tok_bytes)

    cfg = models / "demo.strata.json"
    cfg.write_text(json.dumps({"args": ["--ple-gguf", str(ple)], "eval_tokenizer": str(tok)}), encoding="utf-8")

    ev_path = tmp_path / "evidence.json"
    ev_path.write_text(json.dumps({"engine": "strata"}), encoding="utf-8")
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "row_fields": {
                    "artifact": {
                        "files": [
                            {
                                "path": "tokenizer/tokenizer.json",
                                "local_path": "Demo-Pack/tokenizer/tokenizer.json",
                                "bytes": len(tok_bytes),
                                "sha256": hashlib.sha256(tok_bytes).hexdigest(),
                            }
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    cache = tmp_path / "hashes.json"
    assert ev_main(
        [
            "attach-weights",
            "--evidence",
            str(ev_path),
            "--plan",
            str(plan_path),
            "--model",
            str(cfg),
            "--hash-cache",
            str(cache),
        ]
    ) == 0
    doc = json.loads(ev_path.read_text(encoding="utf-8"))
    by_path = {entry["path"]: entry for entry in doc["weight_hashes"]}
    assert by_path["Demo-Pack/tokenizer/tokenizer.json"]["sha256"] == hashlib.sha256(tok_bytes).hexdigest()
    assert by_path["Demo-Pack/demo-ple.gguf"]["bytes"] == len(ple_bytes)
    assert by_path["Demo-Pack/demo.strata"]["bytes"] == len(strata_bytes)
    assert cache.is_file()

    # Running again when covered leaves the file untouched; symlinked evidence is ignored safely.
    link = tmp_path / "link.json"
    link.symlink_to(ev_path)
    assert attach_weights(link, plan_path, str(cfg), cache) == 0


def test_attach_weights_root_boundaries_relative_paths_empty_artifact_and_bool_dedup(tmp_path, monkeypatch):
    import hashlib
    from engine_evidence import attach_weights

    models = tmp_path / "models"
    pack = models / "RelPack"
    pack.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("A770B_MODELS", str(models))
    monkeypatch.delenv("A770B_MODEL_STORE", raising=False)

    rel_ple = pack / "rel-ple.gguf"
    rel_ple_bytes = b"relative-ple"
    rel_ple.write_bytes(rel_ple_bytes)
    mtp_dir = pack / "mtp-assets"
    mtp_dir.mkdir()
    mtp_vocab = mtp_dir / "draft_vocab.bin"
    mtp_vocab_bytes = b"vocab-bytes"
    mtp_vocab.write_bytes(mtp_vocab_bytes)
    out_asset = outside / "escape.gguf"
    out_asset.write_bytes(b"escape")

    cfg = pack / "rel.strata.json"
    cfg.write_text(
        json.dumps({"args": ["--ple-gguf", "rel-ple.gguf", "--mtp", "mtp-assets", "--native", str(out_asset)]}),
        encoding="utf-8",
    )
    # Empty artifact_files must still trigger Strata asset collection even if weight_hashes is non-empty.
    plan_empty = tmp_path / "plan-empty.json"
    plan_empty.write_text(json.dumps({"row_fields": {"artifact": {"files": []}}}), encoding="utf-8")
    ev = tmp_path / "ev.json"
    ev.write_text(
        json.dumps(
            {
                "engine": "strata",
                "weight_hashes": [
                    {"path": "RelPack/rel-ple.gguf", "bytes": True, "sha256": hashlib.sha256(rel_ple_bytes).hexdigest()},
                    {"path": "prior.bin", "bytes": 1, "sha256": "0" * 64},
                ],
            }
        ),
        encoding="utf-8",
    )
    cache = tmp_path / "cache.json"
    assert attach_weights(ev, plan_empty, str(cfg), cache) == 0
    doc = json.loads(ev.read_text(encoding="utf-8"))
    paths = [e["path"] for e in doc["weight_hashes"]]
    assert "RelPack/rel-ple.gguf" in paths
    assert "RelPack/mtp-assets/draft_vocab.bin" in paths
    assert not any("escape.gguf" in p for p in paths)
    # Bool bytes entry was dropped and replaced with the real integer byte count.
    rel_entries = [e for e in doc["weight_hashes"] if e["path"] == "RelPack/rel-ple.gguf"]
    assert len(rel_entries) == 1
    assert type(rel_entries[0]["bytes"]) is int
    assert rel_entries[0]["bytes"] == len(rel_ple_bytes)

    # Symlinked .strata.json config must be skipped.
    cfg_link = models / "linked.strata.json"
    cfg_link.symlink_to(cfg)
    ev2 = tmp_path / "ev2.json"
    ev2.write_text(json.dumps({"engine": "strata"}), encoding="utf-8")
    assert attach_weights(ev2, plan_empty, str(cfg_link), cache) == 0
    assert "weight_hashes" not in json.loads(ev2.read_text(encoding="utf-8"))
