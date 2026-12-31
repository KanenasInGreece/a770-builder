"""Unit tests for qualify planning, status, results, and export.

These tests do not start a server, a container, or a card job.
"""

import json
import os
import re
import stat
import subprocess
import sys
import textwrap
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJECT, "harness"))

import profiling_contract as pc
import qualify_lib as ql


def _gguf_args(extra=None):
    args = [
        "--engine",
        "llama.cpp",
        "--model",
        "sample.gguf",
        "--ctx",
        "16384",
        "--backend",
        "vulkan",
        "--tokenizer",
        "/tmp/tokenizer-dir",
    ]
    if extra:
        args.extend(extra)
    return args


@pytest.fixture
def kit_env(monkeypatch):
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "1000")
    monkeypatch.delenv("A770B_OUTPUT_TOKENS", raising=False)
    monkeypatch.delenv("A770B_SERVED_BACKEND", raising=False)
    monkeypatch.delenv("A770B_TOKENIZER_DIR", raising=False)


def test_i19_required_statistics_match_profile_md():
    text = open(os.path.join(PROJECT, "kit", "PROFILE.md"), encoding="utf-8").read().splitlines()
    start = next(i for i, line in enumerate(text) if line.startswith("## 2."))
    rows = []
    seen = False
    for line in text[start:]:
        if seen and line.startswith("#"):
            break
        if not line.startswith("|"):
            if seen:
                break
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not seen:
            if cells[0] == "field":
                seen = True
                assert cells[1] == "who writes it"
            continue
        if set(cells[0]) <= set("-: "):
            continue
        field = re.sub(r"\s+", " ", cells[0].replace("`", "")).strip()
        rows.append((field, cells[1]))
    assert [row["field"] for row in ql.REQUIRED_STATISTICS] == [field for field, _ in rows]
    for item, (field, who) in zip(ql.REQUIRED_STATISTICS, rows):
        assert item["who"] in who.lower()
        assert ("conditional" in who.lower()) is item["conditional"]


def test_i6_unknown_option_and_engine_map(kit_env, monkeypatch):
    calls = []
    real = pc.refusal

    def spy(engine, argv):
        calls.append(engine)
        return real(engine, argv)

    monkeypatch.setattr(pc, "refusal", spy)
    with pytest.raises(ql.QualifyError) as caught:
        ql.build_plan(["--engine", "nope", "--model", "sample.gguf", "--ctx", "16384"])
    assert caught.value.code == 2
    assert calls == []
    plan = ql.build_plan(
        ["--engine", "llama", "--model", "sample.gguf", "--ctx", "16384", "--backend", "vulkan", "--tokenizer", "/tmp/tokenizer-dir"]
    )
    assert plan["engine"] == "llama.cpp"
    assert calls
    assert set(calls) == {"llama.cpp"}
    with pytest.raises(ql.QualifyError, match="unknown qualify option"):
        ql.build_plan(_gguf_args(["--not-a-flag"]))


def test_i6_forbidden_extra_and_profile_extra(kit_env, tmp_path, monkeypatch):
    flag = pc.TABLE["llama.cpp"]["flags"][0]
    with pytest.raises(ql.QualifyError, match="refuses"):
        ql.build_plan(_gguf_args(["--extra=" + flag]))
    marker = tmp_path / "created"
    assert not marker.exists()
    row = _min_row("vllm")
    row["extra"] = pc.TABLE["vllm"]["flags"][0]
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(_wrap(row, "sample-vllm")))
    with pytest.raises(ql.QualifyError, match="refuses"):
        ql.build_plan(
            [
                "--engine",
                "vllm",
                "--model",
                "sample-vllm",
                "--profiles-file",
                str(path),
                "--tokenizer",
                "/tmp/tokenizer-dir",
            ]
        )
    assert list(tmp_path.iterdir()) == [path]


def test_i12_and_i14_dry_run_argv_once(kit_env, tmp_path, capsys):
    before = set(os.listdir(tmp_path))
    code = ql.cmd_plan(["--dry-run", *_gguf_args()])
    assert code == 0
    text = capsys.readouterr().out
    assert "starts nothing" in text
    assert set(os.listdir(tmp_path)) == before
    argv = text.split("serve-argv: ", 1)[1].splitlines()[0]
    for token in pc.flags("llama.cpp"):
        if token == "4":
            continue
        assert argv.count(token) == 1
    plan = ql.build_plan(
        [
            "--engine",
            "sglang",
            "--model",
            "sample-row",
            "--profiles-file",
            str(_write_profiles(tmp_path, "sglang")),
            "--dry-run",
            "--tokenizer",
            "/tmp/tokenizer-dir",
        ]
    )
    assert plan["profiling"]["flags"] == []
    assert pc.flags("llama.cpp")[0] not in plan["serve_argv"]
    accepted = ql.build_plan(
        [
            "--engine",
            "strata",
            "--model",
            "sample-row",
            "--profiles-file",
            str(_write_profiles(tmp_path, "strata")),
            "--dry-run",
            "--tokenizer",
            "/tmp/tokenizer-dir",
        ]
    )
    assert accepted["engine"] == "strata"
    assert accepted["dry_run"] is True


def test_i17_absorb(kit_env):
    plan = ql.build_plan(_gguf_args(["--absorb-max-s", "30"]))
    assert plan["absorb_max_s"] == 30
    with pytest.raises(SystemExit) as caught:
        ql.build_plan(_gguf_args(["--absorb-max-s", "0"]))
    assert caught.value.code == 2
    plan = ql.build_plan(_gguf_args())
    useful, _pair, limit = pc.absorb_window(
        plan["ctx"], plan["far_end"], 1.0, 2.0, plan["absorb_max_s"], True, False
    )
    assert limit is None
    assert useful == plan["ctx"]


def test_i21_window_refuses_and_fit_only_plans(kit_env, monkeypatch):
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "20000")
    with pytest.raises(ql.QualifyError, match="usable window"):
        ql.build_plan(_gguf_args())
    plan = ql.build_plan(_gguf_args(["--fit-only"]))
    assert plan["fit_only"] is True
    assert "suite" not in plan["phases"]
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "1000")
    code = ql.cmd_plan(["--dry-run", *_gguf_args()])
    assert code == 0


def _min_row(engine):
    backend = {"llama.cpp": "vulkan", "vllm": "vllm", "sglang": "sglang", "strata": "strata"}[engine]
    row = {
        "model": "sample.gguf",
        "source": "card",
        "family": "fam",
        "architecture": "arch",
        "quant": "Q4_K_M",
        "kv": "f16",
        "flash_attention": "on",
        "reasoning": "off",
        "extra": "",
        "capability_source": "card",
        "use_for": "tests",
        "depth_probe_100k": "pass (3/3)",
        "category": "dense",
        "weight_class": "9b",
        "measured_on": "test card at 16384 served",
        "card": "a770",
        "backend": backend,
        "mode": "inference",
        "ctx": 16384,
        "useful_ctx": 16384,
        "timeout_s": 60,
        "vram_gib_after_load": 8.0,
        "ram_gb_extra": 1.0,
        "params_b": {"total": 9, "active": 9},
        "speed": {
            "decode_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
            "prefill_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
        },
        "capability": {"published": 1},
        "task": "code-edit",
        "evidence": "suite pass at 16384",
        "engine": engine,
        "instrument": "SUITE-1@1",
    }
    if engine == "strata":
        row.pop("flash_attention")
    if engine == "sglang":
        row["tool_parser"] = "qwen"
        row["reasoning_parser"] = "qwen"
        row["kv"] = "fp8_e4m3"
    if engine == "vllm":
        row["tool_parser"] = "hermes"
    return row


def _wrap(row, name):
    return {"schema": 1, "card": "a770", "mode": "inference", "profiles": {name: row}}


def _write_profiles(tmp_path, engine, name="sample-row"):
    path = tmp_path / f"{engine}.json"
    path.write_text(json.dumps(_wrap(_min_row(engine), name)))
    return path


def test_i11_profiles_file_check_before_any_plan(kit_env, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    with pytest.raises(ql.QualifyError, match="failed check"):
        ql.build_plan(
            ["--engine", "sglang", "--model", "sample-row", "--profiles-file", str(bad)]
        )
    assert not (tmp_path / "qualify").exists()
    good = _write_profiles(tmp_path, "sglang", "sample-row")
    plan = ql.build_plan(
        [
            "--engine",
            "sglang",
            "--model",
            "sample-row",
            "--profiles-file",
            str(good),
            "--tokenizer",
            "/tmp/tokenizer-dir",
        ]
    )
    assert plan["engine"] == "sglang"
    assert plan["profiling"]["flags"] == []
    strata = _write_profiles(tmp_path, "strata", "sample-row")
    accepted = ql.build_plan(
        [
            "--engine",
            "strata",
            "--model",
            "sample-row",
            "--profiles-file",
            str(strata),
            "--tokenizer",
            "/tmp/tokenizer-dir",
        ]
    )
    assert accepted["engine"] == "strata"
    with pytest.raises(ql.QualifyError, match="no kit path"):
        ql.build_plan(["--engine", "vllm", "--model", "missing-row", "--tokenizer", "/tmp/tokenizer-dir"])


def _job(tmp_path, plan):
    job = tmp_path / "job"
    job.mkdir(mode=0o700)
    (job / "evidence").mkdir()
    ql.init_job(str(job), plan, "setsid")
    return job


def _stats():
    return {row["field"]: "recorded" for row in ql.REQUIRED_STATISTICS if row["who"] == "ladder"}


def _without_host_buffers(tmp_path, engine, profiles_file=None):
    """A job whose serve evidence carries no host RAM figure."""
    if engine == "llama.cpp":
        args = _gguf_args(["--ctx", "131072"])
    else:
        args = [
            "--engine", engine, "--model", "sample-row",
            "--profiles-file", str(profiles_file or _write_profiles(tmp_path, engine)),
            "--tokenizer", "/tmp/tokenizer-dir",
        ]
    job = _job(tmp_path, ql.build_plan(args))
    stats = _stats()
    del stats["ram_gb_extra"]
    collected = _measured_collected(stats)
    collected["ram_gb_extra"] = None
    (job / "evidence" / "collected.json").write_text(json.dumps(collected))
    return job, ql.summarise(str(job))


@pytest.mark.parametrize("engine", ["vllm", "sglang"])
def test_export_without_host_ram_figure(kit_env, tmp_path, monkeypatch, engine):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    job, result = _without_host_buffers(tmp_path, engine)
    assert "ram_gb_extra" not in result["missing_statistics"]
    assert result["statistics"]["ram_gb_extra"] == "unknown"
    assert "ram_gb_extra: unknown at served ctx" in (job / "report.md").read_text()
    out = tmp_path / "outside" / "row.json"
    out.parent.mkdir()
    ql.export_job(str(job), str(out), False)
    assert "ram_gb_extra" not in json.loads(out.read_text())
    filled = tmp_path / "outside" / "filled.json"
    ql.export_job(str(job), str(filled), True)
    assert "ram_gb_extra" not in json.loads(filled.read_text())


def test_export_llama_cpp_still_needs_host_ram_figure(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    job, result = _without_host_buffers(tmp_path, "llama.cpp")
    assert "ram_gb_extra" in result["missing_statistics"]
    with pytest.raises(ql.QualifyError, match="missing required statistic: .*ram_gb_extra"):
        ql.export_job(str(job), str(tmp_path / "row.json"), False)
    assert "ram_gb_extra" in ql.required_statistic_fields("strata")


def test_vulkan_row_asked_for_as_vllm_still_needs_host_ram_figure(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    row = _min_row("llama.cpp")
    del row["engine"]
    path = tmp_path / "mislabelled.json"
    path.write_text(json.dumps(_wrap(row, "sample-row")))
    job, result = _without_host_buffers(tmp_path, "vllm", path)
    assert "ram_gb_extra" in result["missing_statistics"]
    with pytest.raises(ql.QualifyError, match="missing required statistic: .*ram_gb_extra"):
        ql.export_job(str(job), str(tmp_path / "row.json"), False)
    assert "ram_gb_extra" in ql._sentinel_row({"engine": "vllm", "backend": "vulkan"}, True)
    assert "ram_gb_extra" not in ql._sentinel_row({"engine": "vllm", "backend": "vllm"}, True)


def test_i15_i16_and_verdict(kit_env, tmp_path):
    plan = ql.build_plan(_gguf_args())
    job = _job(tmp_path, plan)
    receipt = pc.receipt("llama.cpp", {pc.VERBOSITY_SWITCH: False, "--metrics": True})
    # The receipt is written by the contract helper so the flag text stays there.
    pc.write_receipt(str(job / "evidence" / "profiling-start.json"), receipt)
    collected = {
        "requests": {"prefill_tps": 10, "decode_tps": 11, "length_stops": 2},
        "delivered": {"prefill_tps": 9, "decode_tps": 8, "source": "suite"},
        "statistics": _stats(),
        "load_ok": True,
        "smoke": {"tool": True},
        "window_resets": 0,
        "depth_pass": True,
        "suite": {"completed": True, "stages": [], "references": {"passed": 1, "attempts": 1}},
        "hooks": {"pre_started": False},
        "card_free": {"containers": 0},
        "ttft_8k": 1.0,
        "ttft_far": 2.0,
        "profiling_ok": True,
        "speed": [
            {
                "depth_tokens": 8192,
                "engine_prefill": 100,
                "engine_decode": 10,
                "client_prefill": 90,
                "client_decode": 9,
                "engine_source": "server log",
            }
        ],
    }
    (job / "evidence" / "collected.json").write_text(json.dumps(collected))
    result = ql.summarise(str(job))
    assert result["verdict"] == "needs-review"
    for key in ql.NULL_DOTTED:
        assert result[key] is None
    names = {item["name"] for item in result["checks"]}
    assert "usable-window-holds-kit" in names
    assert "no-compaction-storm" in names
    switches = next(item for item in result["checks"] if item["name"] == "switches-confirmed")
    assert switches["result"] == "fail"
    receipt["confirmed"][pc.VERBOSITY_SWITCH] = True
    pc.write_receipt(str(job / "evidence" / "profiling-start.json"), receipt)
    result = ql.summarise(str(job))
    switches = next(item for item in result["checks"] if item["name"] == "switches-confirmed")
    assert switches["result"] == "pass"
    assert result["requests.prefill_tps"] == 10
    os.remove(job / "evidence" / "profiling-start.json")
    result = ql.summarise(str(job))
    switches = next(item for item in result["checks"] if item["name"] == "switches-confirmed")
    assert switches["result"] == "unknown"
    report = (job / "report.md").read_text()
    assert "needs-review" in report
    assert "at 8192 tokens" in report
    for item in result["checks"]:
        if item["result"] in ("pass", "fail"):
            assert item.get("evidence")
        assert item["result"] in ("pass", "fail", "unknown", "skipped")


def test_i10_fields_stay_separate(kit_env, tmp_path):
    plan = ql.build_plan(_gguf_args())
    job = _job(tmp_path, plan)
    (job / "evidence" / "collected.json").write_text(
        json.dumps(
            {
                "statistics": _stats(),
                "speed": [
                    {
                        "depth_tokens": 8192,
                        "engine_prefill": 1,
                        "engine_decode": 2,
                        "client_prefill": 3,
                        "client_decode": 4,
                    }
                ],
            }
        )
    )
    result = ql.summarise(str(job))
    row = result["speed"][0]
    assert set(row) >= {"engine_prefill", "engine_decode", "client_prefill", "client_decode"}
    assert "engine_and_client" not in row
    assert row["engine_prefill"]["value"] == 1
    assert row["client_decode"]["value"] == 4


def test_i3_status_atomic(tmp_path):
    job = tmp_path / "job"
    job.mkdir(mode=0o700)
    ql.status_merge(str(job), {"state": "running", "phase": "serve", "pid": 1, "pid_starttime": "1", "trips": []})
    procs = []
    for index in range(12):
        patch = json.dumps({"trip": {"time": "t", "rule": "note", "line": f"line-{index}"}})
        procs.append(
            subprocess.Popen(
                [sys.executable, os.path.join(PROJECT, "harness", "qualify_lib.py"), "status-merge", "--job", str(job)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        )
        procs[-1].stdin.write(patch.encode())
        procs[-1].stdin.close()
    for proc in procs:
        proc.wait(timeout=20)
        assert proc.returncode == 0
    status = json.loads((job / "status.json").read_text())
    lines = [trip["line"] for trip in status["trips"]]
    assert lines.count("line-0") == 1
    assert len(lines) == 12
    raw = (job / "status.json").read_text()
    json.loads(raw)


def _counted_stage():
    """One counted stage from the suite fixture. A label is what makes the stage a run."""
    doc = json.loads(
        open(os.path.join(HERE, "fixtures", "qualify", "suite-result.json"), encoding="utf-8").read()
    )
    stage = dict(doc["stages"][0])
    stage["label"] = stage.get("label") or stage["id"]
    return stage, doc["instrument"]


def _assemble_from_suite(job, suite):
    """The production path: phase notes, then assemble. Tests do not write collected.json.

    The serve and window notes give the row its VRAM, host RAM and useful window.
    They are not the instrument.
    """
    ql.write_note(
        str(job),
        "serve.json",
        {"load_ok": True, "vram_after_load": 21.77301025390625, "vram_cap": 15.3, "ram_gb_extra": 6.25},
    )
    ql.write_note(str(job), "window.json", {"ttft_8k": 8.1, "ttft_far": 112.2, "resets": 0})
    ql.write_note(str(job), "depth.json", {"passed": True, "score": 2, "depth_tokens": 100000})
    ql.write_note(str(job), "suite.json", suite)
    ql.assemble(str(job))
    return json.loads((job / "evidence" / "collected.json").read_text())


def _measured_collected(stats):
    """Evidence a test recorded. The VRAM and the stage wall are copied from fixtures.

    ram_gb_extra is not in the arm1 capture. 6.25 is a value this test wrote into
    the evidence so the exporter has to copy it. It is not a measurement.
    The suite instrument is the one the fixture file recorded.
    """
    stage, instrument = _counted_stage()
    return {
        "statistics": stats,
        "profiling_ok": True,
        "ttft_8k": 8.1,
        "ttft_far": 112.2,
        "depth_pass": True,
        "depth_score": 2,
        "vram_after_load": 21.77301025390625,
        "ram_gb_extra": 6.25,
        "suite": {
            "completed": True,
            "stages": [stage],
            "references": {},
            "instrument": instrument,
        },
    }


def test_i18_export_two_files(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    plan = ql.build_plan(_gguf_args(["--ctx", "131072"]))
    job = _job(tmp_path, plan)
    stats = _stats()
    (job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(stats)))
    ql.summarise(str(job))
    out = tmp_path / "outside" / "row.json"
    out.parent.mkdir()
    before = set(os.listdir(PROJECT))
    reg = os.path.join(PROJECT, "config", "registry")
    hashes = _hashes(reg)
    ql.export_job(str(job), str(out), False)
    assert out.is_file()
    todo = tmp_path / "outside" / "row.json.todo.json"
    assert todo.is_file()
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert _hashes(reg) == hashes
    assert not (job / "scratch" / "registry-root").exists()
    written = json.loads(out.read_text())
    assert written["vram_gib_after_load"] == 21.77301025390625
    assert written["ram_gb_extra"] == 6.25
    assert written["timeout_s"] == 2111
    assert written["useful_ctx"] == plan["ctx"]
    assert written["instrument"] == "SUITE-1@1"
    assert written["evidence"].startswith("SUITE-1@1")
    assert written["suite"]["instrument"] == "SUITE-1@1"
    assert written["model"] == "sample.gguf"
    assert written["depth_probe_100k"] == "pass (2/3)"
    assert written["category"].startswith("__TODO__")
    assert written["vram_gib_after_load"] != 1.0
    assert written["timeout_s"] != 60
    assert "1.0" not in out.read_text().split("vram_gib_after_load", 1)[1].splitlines()[0]
    broken = json.loads((job / "result.json").read_text())
    broken["useful_ctx"] = None
    broken["vram_after_load"] = {"value": "unknown", "unit": "GiB"}
    broken["ram_gb_extra"] = "unknown"
    (job / "result.json").write_text(json.dumps(broken))
    with pytest.raises(ql.QualifyError) as structural:
        ql.export_job(str(job), str(tmp_path / "outside" / "broken.json"), False)
    assert structural.value.code == 4
    ql.export_job(str(job), str(tmp_path / "outside" / "filled.json"), True)
    filled = json.loads((tmp_path / "outside" / "filled.json").read_text())
    assert filled.get("vram_gib_after_load") != 1.0
    assert "vram_gib_after_load" not in filled or filled["vram_gib_after_load"] != 1.0
    (job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(stats)))
    ql.summarise(str(job))
    result = json.loads((job / "result.json").read_text())
    del result["statistics"]["requests"]
    (job / "result.json").write_text(json.dumps(result))
    with pytest.raises(ql.QualifyError, match="requests") as caught:
        ql.export_job(str(job), str(tmp_path / "outside" / "other.json"), False)
    assert caught.value.code == 4
    ql.export_job(str(job), str(tmp_path / "outside" / "partial.json"), True)
    todo_text = (tmp_path / "outside" / "partial.json.todo.json").read_text()
    assert "allow_incomplete" in todo_text
    assert "allow_incomplete" not in (tmp_path / "outside" / "partial.json").read_text()
    link = tmp_path / "link.json"
    link.symlink_to(out)
    with pytest.raises(ql.QualifyError, match="symlink"):
        ql.export_job(str(job), str(link), True)
    inside = os.path.join(PROJECT, "row.json")
    with pytest.raises(ql.QualifyError, match="outside"):
        ql.export_job(str(job), inside, True)
    assert set(os.listdir(PROJECT)) == before


def test_i2_lost_and_finished_readonly(tmp_path):
    job = tmp_path / "job"
    job.mkdir(mode=0o700)
    ql.status_merge(
        str(job),
        {"state": "running", "phase": "serve", "pid": 1, "pid_starttime": "not-live", "trips": []},
    )
    shown = ql.status_show(str(job))
    assert shown["state"] == "lost"
    again = (job / "status.json").read_text()
    ql.status_show(str(job))
    assert (job / "status.json").read_text() == again
    done = tmp_path / "done"
    done.mkdir(mode=0o700)
    ql.status_merge(str(done), {"state": "finished", "phase": "summarise", "pid": 1, "pid_starttime": "1", "trips": []})
    (done / "DONE").write_text("ok")
    before = (done / "status.json").read_bytes()
    shown = ql.status_show(str(done))
    assert shown["state"] == "finished"
    assert (done / "status.json").read_bytes() == before


def test_job_id_refuses_dotdot():
    with pytest.raises(ql.QualifyError):
        ql.job_dir("/tmp/data", "../escape")
    with pytest.raises(ql.QualifyError):
        ql.job_dir("/tmp/data", "a/b")


def _hashes(directory):
    found = {}
    for name in sorted(os.listdir(directory)):
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            found[name] = open(path, "rb").read()
    return found


def test_api_key_in_extra_refused(kit_env):
    with pytest.raises(ql.QualifyError, match="api-key"):
        ql.build_plan(_gguf_args(["--extra", "--api-key secret"]))


def _ladder_stats_without_instrument():
    stats = _stats()
    stats.pop("instrument", None)
    stats.pop("evidence", None)
    return stats


def test_suite_instrument_wins_over_the_plan_and_the_live_tree(kit_env, tmp_path, monkeypatch):
    """assemble keeps the instrument the suite recorded. The plan and the live tree do not replace it."""
    import profiles

    monkeypatch.setattr(profiles, "kit_instrument", lambda *args, **kwargs: "SUITE-NOW@9")
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    plan = ql.build_plan(_gguf_args(["--ctx", "131072"]))
    assert plan.get("instrument") == "SUITE-NOW@9"
    assert "instrument: SUITE-NOW@9" in ql.format_plan(plan)
    job = _job(tmp_path, plan)
    stage, _instrument = _counted_stage()
    collected = _assemble_from_suite(
        job,
        {
            "completed": True,
            "stages": [stage],
            "references": {},
            "instrument": "SUITE-1@1",
            "statistics": _ladder_stats_without_instrument(),
        },
    )
    assert collected["suite"]["instrument"] == "SUITE-1@1"
    result = ql.summarise(str(job))
    assert result["instrument"] == "SUITE-1@1"
    assert result["statistics"]["instrument"] == "SUITE-1@1"
    assert result["statistics"]["evidence"] == "recorded"
    assert result["suite"]["instrument"] == "SUITE-1@1"
    report = (job / "report.md").read_text()
    blob = (job / "result.json").read_text() + report
    assert "SUITE-NOW@9" not in blob
    assert "instrument: SUITE-1@1" in report
    assert report.splitlines()[0].startswith("verdict:")
    out = tmp_path / "outside" / "kept.json"
    out.parent.mkdir()
    ql.export_job(str(job), str(out), False)
    written = json.loads(out.read_text())
    assert written["instrument"] == "SUITE-1@1"
    assert written["suite"]["instrument"] == "SUITE-1@1"
    assert written["evidence"].startswith("SUITE-1@1")
    assert "SUITE-NOW@9" not in out.read_text()


def test_unrecorded_instrument_is_not_taken_from_the_plan_or_the_live_tree(kit_env, tmp_path, monkeypatch):
    """A suite that ran and recorded no version is not labelled with the plan or the live tree."""
    import profiles

    monkeypatch.setattr(profiles, "kit_instrument", lambda *args, **kwargs: "SUITE-NOW@9")
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    plan = ql.build_plan(_gguf_args(["--ctx", "131072"]))
    assert plan.get("instrument") == "SUITE-NOW@9"
    assert "instrument: SUITE-NOW@9" in ql.format_plan(plan)
    job = _job(tmp_path, plan)
    stage, _instrument = _counted_stage()
    collected = _assemble_from_suite(
        job,
        {
            "completed": True,
            "stages": [stage],
            "references": {},
            "statistics": _ladder_stats_without_instrument(),
        },
    )
    assert "instrument" not in collected["suite"]
    result = ql.summarise(str(job))
    report = (job / "report.md").read_text()
    blob = (job / "result.json").read_text() + report
    assert "SUITE-NOW@9" not in blob
    assert "planned" not in report
    assert result["instrument"] in (None, "unknown")
    assert result["statistics"].get("instrument") in (None, "unknown")
    assert result["statistics"].get("evidence") in (None, "unknown")
    assert "planned_instrument" not in result
    assert "instrument: not recorded" in report
    out = tmp_path / "outside" / "unrecorded.json"
    out.parent.mkdir()
    with pytest.raises(ql.QualifyError, match="instrument"):
        ql.export_job(str(job), str(out), False)
    assert not out.exists()
    ql.export_job(str(job), str(out), True)
    written = json.loads(out.read_text())
    assert written.get("instrument") in (None,)
    assert written.get("evidence") in (None,)
    text = out.read_text()
    assert "SUITE-NOW@9" not in text
    assert "qualification result" not in text


def test_a_job_whose_suite_never_ran_shows_the_planned_version_as_planned(kit_env, tmp_path, monkeypatch):
    """No suite note: the plan's version may be shown as planned. It is not a result claim."""
    import profiles

    monkeypatch.setattr(profiles, "kit_instrument", lambda *args, **kwargs: "SUITE-NOW@9")
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    plan = ql.build_plan(_gguf_args(["--fit-only", "--ctx", "131072"]))
    assert plan.get("instrument") == "SUITE-NOW@9"
    job = _job(tmp_path, plan)
    ql.assemble(str(job))
    collected = json.loads((job / "evidence" / "collected.json").read_text())
    assert collected["suite"].get("completed") is None
    assert "instrument" not in collected["suite"]
    result = ql.summarise(str(job))
    report = (job / "report.md").read_text()
    assert result["instrument"] in (None, "unknown")
    assert result.get("planned_instrument") == "SUITE-NOW@9"
    assert result["statistics"].get("instrument") in (None, "unknown")
    assert result["statistics"].get("evidence") in (None, "unknown")
    assert "instrument: SUITE-NOW@9 (planned; the suite did not run)" in report
    assert "qualification result" not in report
    out = tmp_path / "outside" / "planned.json"
    out.parent.mkdir()
    ql.export_job(str(job), str(out), True)
    written = json.loads(out.read_text())
    assert written.get("instrument") in (None,)
    assert written.get("evidence") in (None,)
    assert "SUITE-NOW@9" not in out.read_text()
    assert "qualification result" not in out.read_text()


def test_unmerged_job_is_reported_and_export_stamps_no_instrument(kit_env, tmp_path, monkeypatch):
    """Differing recorded instruments stay apart through assemble, the report, and both export modes."""
    import profiles

    monkeypatch.setattr(profiles, "kit_instrument", lambda *args, **kwargs: "SUITE-NOW@9")
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    plan = ql.build_plan(_gguf_args(["--ctx", "131072"]))
    job = _job(tmp_path, plan)
    stage, _instrument = _counted_stage()
    first = {
        "instrument": "SUITE-1@1",
        "stages": [dict(stage, id="s1-frontend", label="s1-frontend")],
        "completed": True,
        "attempts": 1,
    }
    second = {
        "instrument": "SUITE-1@2",
        "stages": [dict(stage, id="s2-backend", label="s2-backend")],
        "completed": True,
    }
    merged = ql._merge_suite(first, second)
    third = {
        "instrument": "SUITE-1@2",
        "stages": [dict(stage, id="s3-later", label="s3-later")],
        "completed": True,
    }
    merged = ql._merge_suite(merged, third)
    merged["statistics"] = _ladder_stats_without_instrument()
    collected = _assemble_from_suite(job, merged)
    assert collected["suite"].get("stages") == []
    assert "instrument" not in collected["suite"]
    assert collected["suite"]["unmerged"] == "recorded instruments differ"
    assert len(collected["suite"]["kept_attempts"]) == 3
    assert collected["suite"]["kept_attempts"][2]["instrument"] == "SUITE-1@2"
    result = ql.summarise(str(job))
    report = (job / "report.md").read_text()
    assert result["instrument"] in (None, "unknown")
    assert result["suite"]["unmerged"] == "recorded instruments differ"
    assert len(result["suite"]["kept_attempts"]) == 3
    assert "unmerged: recorded instruments differ" in report
    assert "kept attempt 1: instrument SUITE-1@1" in report
    assert "kept attempt 3: instrument SUITE-1@2" in report
    assert "SUITE-NOW@9" not in (job / "result.json").read_text() + report
    out = tmp_path / "outside" / "unmerged.json"
    out.parent.mkdir()
    with pytest.raises(ql.QualifyError, match="instrument"):
        ql.export_job(str(job), str(out), False)
    assert not out.exists()
    ql.export_job(str(job), str(out), True)
    written = json.loads(out.read_text())
    assert written.get("instrument") in (None,)
    assert written.get("evidence") in (None,)
    assert written.get("suite") in (None,)
    text = out.read_text()
    assert "SUITE-NOW@9" not in text
    assert "SUITE-1@1" not in text
    assert "SUITE-1@2" not in text
    assert "qualification result" not in text


def test_row_evidence_is_set_only_when_the_suite_was_exported(kit_env, tmp_path, monkeypatch):
    """The evidence sentence exists only when the exported suite carries that instrument."""
    import profiles

    monkeypatch.setattr(profiles, "kit_instrument", lambda *args, **kwargs: "SUITE-NOW@9")
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    plan = ql.build_plan(_gguf_args(["--ctx", "131072"]))
    labelled_root = tmp_path / "labelled"
    labelled_root.mkdir()
    labelled = _job(labelled_root, plan)
    stage, _instrument = _counted_stage()
    _assemble_from_suite(
        labelled,
        {
            "completed": True,
            "stages": [stage],
            "instrument": "SUITE-1@1",
            "statistics": _ladder_stats_without_instrument(),
        },
    )
    ql.summarise(str(labelled))
    labelled_out = tmp_path / "outside" / "labelled.json"
    labelled_out.parent.mkdir()
    ql.export_job(str(labelled), str(labelled_out), False)
    labelled_row = json.loads(labelled_out.read_text())
    assert labelled_row["instrument"] == "SUITE-1@1"
    assert labelled_row["evidence"] == "SUITE-1@1 qualification result"
    assert labelled_row["suite"]["instrument"] == "SUITE-1@1"

    bare_root = tmp_path / "bare"
    bare_root.mkdir()
    bare = _job(bare_root, plan)
    unlabelled = dict(stage)
    unlabelled.pop("label", None)
    _assemble_from_suite(
        bare,
        {
            "completed": True,
            "stages": [unlabelled],
            "instrument": "SUITE-1@1",
            "statistics": _ladder_stats_without_instrument(),
        },
    )
    bare_result = ql.summarise(str(bare))
    assert bare_result["instrument"] == "SUITE-1@1"
    assert bare_result["statistics"].get("evidence") in (None, "unknown")
    bare_out = tmp_path / "outside" / "bare.json"
    with pytest.raises(ql.QualifyError, match="evidence"):
        ql.export_job(str(bare), str(bare_out), False)
    ql.export_job(str(bare), str(bare_out), True)
    bare_row = json.loads(bare_out.read_text())
    assert bare_row.get("evidence") in (None,)
    assert bare_row.get("instrument") in (None,)
    assert "qualification result" not in bare_out.read_text()
    assert "SUITE-NOW@9" not in bare_out.read_text()


def test_merge_keeps_a_recorded_instrument_when_a_later_suite_omits_it():
    merged = ql._merge_suite(
        {"instrument": "SUITE-1@1", "stages": [], "completed": True, "attempts": 1},
        {"stages": [], "completed": True},
    )
    assert merged["instrument"] == "SUITE-1@1"


def test_merge_keeps_differing_recorded_instruments_on_their_own_stages():
    """Two recorded versions are not one verdict. Each attempt's stages stay with that attempt."""
    merged = ql._merge_suite(
        {
            "instrument": "SUITE-1@1",
            "stages": [{"id": "s1-frontend"}],
            "completed": True,
            "attempts": 1,
        },
        {
            "instrument": "SUITE-1@2",
            "stages": [{"id": "s2-backend"}],
            "completed": True,
        },
    )
    assert merged.get("stages") == []
    assert "instrument" not in merged
    kept = merged["kept_attempts"]
    assert kept[0]["instrument"] == "SUITE-1@1"
    assert [stage["id"] for stage in kept[0]["stages"]] == ["s1-frontend"]
    assert kept[1]["instrument"] == "SUITE-1@2"
    assert [stage["id"] for stage in kept[1]["stages"]] == ["s2-backend"]


def test_merge_does_not_count_an_unrecorded_attempt_under_a_recorded_instrument():
    merged = ql._merge_suite(
        {
            "instrument": "SUITE-1@1",
            "stages": [{"id": "s1-frontend"}],
            "completed": True,
            "attempts": 1,
        },
        {"stages": [{"id": "s2-backend"}], "completed": True},
    )
    assert merged.get("stages") == []
    assert "instrument" not in merged
    assert [stage["id"] for stage in merged["kept_attempts"][0]["stages"]] == ["s1-frontend"]
    assert merged["kept_attempts"][0]["instrument"] == "SUITE-1@1"
    assert [stage["id"] for stage in merged["kept_attempts"][1]["stages"]] == ["s2-backend"]
    assert "instrument" not in merged["kept_attempts"][1]


def test_merge_joins_stages_that_recorded_the_same_instrument():
    merged = ql._merge_suite(
        {
            "instrument": "SUITE-1@1",
            "stages": [{"id": "s1-frontend"}],
            "completed": True,
            "attempts": 1,
        },
        {
            "instrument": "SUITE-1@1",
            "stages": [{"id": "s2-backend"}],
            "completed": True,
        },
    )
    assert merged["instrument"] == "SUITE-1@1"
    assert [stage["id"] for stage in merged["stages"]] == ["s1-frontend", "s2-backend"]
    assert "kept_attempts" not in merged


def test_fit_report_first_line(kit_env, tmp_path):
    plan = ql.build_plan(_gguf_args(["--fit-only"]))
    job = _job(tmp_path, plan)
    (job / "evidence" / "collected.json").write_text(json.dumps({"statistics": _stats()}))
    ql.summarise(str(job))
    first = (job / "report.md").read_text().splitlines()[0]
    assert first.startswith("FIT RESULT")
    assert "needs-review" in (job / "report.md").read_text()


def test_i20_docs_name_qualify_as_default():
    """The profiling page and AGENTS name qualify as the profiling step. The ladder is for one rung."""
    for name in ("docs/src/profiling.md", "AGENTS.md"):
        text = open(os.path.join(PROJECT, name), encoding="utf-8").read()
        for needle in ("local-build.sh qualify start", "qualify result", "qualify export"):
            assert needle in text, (name, needle)
        for line in text.splitlines():
            if "ladder.sh" in line and re.search(r"default", line, re.I):
                assert re.search(r"debug|not the default", line, re.I), line


_FIGURE = re.compile(r"\d+(?:\.\d+)?\s*(?:tok/s|t/s|GiB|MiB)\b", re.I)
# Bare "at" matches ordinary English. A figure has to name a depth, a window, or a token count.
_DEPTH_CUE = re.compile(r"\b(?:served|token|tokens|context|depth|prompt|window)\b", re.I)


def test_speed_and_memory_figures_name_their_depth():
    """A speed or memory figure names the depth in the same line."""
    report = ql.render_report(
        os.path.join("job", "sample"),
        {
            "engine": "llama.cpp",
            "model": "sample.gguf",
            "ctx": 16384,
            "window": {"usable": 8192, "served_ctx": 16384, "output_limit": 8192},
            "useful_ctx": 16384,
            "useful_ctx_rule": pc.RULE_NAME,
            "speed": [
                {
                    "engine_prefill": {"value": 10, "unit": "tok/s", "depth_tokens": 8192},
                    "engine_decode": {"value": 11, "unit": "tok/s", "depth_tokens": 8192},
                    "client_prefill": {
                        "value": "unknown",
                        "unit": "tok/s",
                        "depth_tokens": 8192,
                        "reason": "not measured",
                    },
                    "client_decode": {
                        "value": "unknown",
                        "unit": "tok/s",
                        "depth_tokens": 8192,
                        "reason": "not measured",
                    },
                }
            ],
            "vram_after_load": {"value": 8.0, "unit": "GiB", "depth_tokens": 16384},
            "checks": [],
        },
    )
    blobs = [("report.md", report)]
    for name in ("README.md", "AGENTS.md"):
        blobs.append((name, open(os.path.join(PROJECT, name), encoding="utf-8").read()))
    for label, text in blobs:
        for line in text.splitlines():
            if _FIGURE.search(line):
                assert _DEPTH_CUE.search(line), (label, line)


def test_i13_diff_has_no_private_markers():
    """New tracked text keeps private names and record ids out. Patterns are assembled here."""
    diff = subprocess.check_output(["git", "diff", "main"], cwd=PROJECT, text=True, errors="replace")
    folded = diff.lower()
    substr_patterns = [
        "xeno" + "fon",
        "cla" + "wee",
        "cl" + "oe",
        "/ho" + "me/",
    ]
    record_id_patterns = [
        "fa" + "ct:",
        "decis" + "ion:",
        "re" + "tro:",
    ]
    found = [pat for pat in substr_patterns if pat in folded or pat in diff]
    found.extend(
        pat
        for pat in record_id_patterns
        if re.search(r"(?<![a-z0-9_])" + re.escape(pat), folded)
    )
    assert found == []


def test_i22_window_and_compaction_in_result(kit_env, tmp_path):
    plan = ql.build_plan(_gguf_args())
    job = _job(tmp_path, plan)
    (job / "evidence" / "collected.json").write_text(json.dumps({"statistics": _stats()}))
    ql.summarise(str(job))
    result = json.loads((job / "result.json").read_text())
    names = {item["name"]: item for item in result["checks"]}
    assert "usable-window-holds-kit" in names
    assert "no-compaction-storm" in names
    assert names["no-compaction-storm"]["result"] == "unknown"
    assert result["window"]["usable"] is not None
    assert result["window"]["served_ctx"] is not None


def _check_named(result, name):
    return next(item for item in result["checks"] if item["name"] == name)


def test_i22_compaction_pass_fail_and_storm_wins(kit_env, tmp_path):
    plan = ql.build_plan(_gguf_args())
    job = _job(tmp_path, plan)

    def run(stages):
        (job / "evidence" / "collected.json").write_text(
            json.dumps({"statistics": _stats(), "suite": {"completed": True, "stages": stages}})
        )
        return _check_named(ql.summarise(str(job)), "no-compaction-storm")["result"]

    assert run([{"id": "s1", "compaction_lines": 1, "requests": 8}]) == "pass"
    assert run([{"id": "s1", "compaction_lines": 10, "requests": 4}]) == "fail"
    # A later stage with no count must not hide a storm already seen.
    assert (
        run(
            [
                {"id": "s1", "compaction_lines": 10, "requests": 4},
                {"id": "s2", "compaction_lines": None, "requests": 3},
            ]
        )
        == "fail"
    )
    assert run([{"id": "s1", "compaction_lines": "nope", "requests": 4}]) == "unknown"


def test_i21_unset_kit_budget_refuses_full_start(monkeypatch):
    monkeypatch.delenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", raising=False)
    monkeypatch.delenv("A770B_OUTPUT_TOKENS", raising=False)
    with pytest.raises(ql.QualifyError, match="kit prompt budget is unknown"):
        ql.build_plan(_gguf_args())
    plan = ql.build_plan(_gguf_args(["--no-suite"]))
    assert plan["no_suite"] is True
    assert plan["window"]["action"] == "unknown"
    assert ql.build_plan(_gguf_args(["--fit-only"]))["fit_only"] is True
    assert ql.cmd_plan(["--dry-run", *_gguf_args()]) == 0


def test_kit_budget_uses_the_selected_row_not_a_larger_stage(kit_env, tmp_path, monkeypatch):
    monkeypatch.delenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", raising=False)
    row = _min_row("vllm")
    row["measured_tasks"] = {
        "s1-frontend": {"quality": "pass", "wall_s": 10, "context_tokens": 850607, "thinking": "off"},
        "s0-design": {"quality": "pass", "wall_s": 10, "context_tokens": 850607, "thinking": "off"},
    }
    row["requests"] = {
        "max_prompt_tokens": 400,
        "max_completion_tokens": 32,
        "length_stops": 0,
        "prefill_tps": None,
        "decode_tps": None,
        "source": "suite",
    }
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(_wrap(row, "sample-vllm")))
    plan = ql.build_plan(
        [
            "--engine",
            "vllm",
            "--model",
            "sample-vllm",
            "--profiles-file",
            str(path),
            "--tokenizer",
            "/tmp/tokenizer-dir",
            "--stages",
            "s1-frontend",
        ]
    )
    assert plan["window"]["kit_tokens"] == 400
    assert plan["window"]["kit_source"] == "requests.max_prompt_tokens"
    assert plan["window"]["row_peak_tokens"] == 400
    bare = _min_row("vllm")
    bare["measured_tasks"] = {
        "s1-frontend": {"quality": "pass", "wall_s": 10, "context_tokens": 850607, "thinking": "off"},
    }
    bare_path = tmp_path / "cumulative.json"
    bare_path.write_text(json.dumps(_wrap(bare, "sample-vllm")))
    with pytest.raises(ql.QualifyError, match="kit prompt budget is unknown"):
        ql.build_plan(
            [
                "--engine",
                "vllm",
                "--model",
                "sample-vllm",
                "--profiles-file",
                str(bare_path),
                "--tokenizer",
                "/tmp/tokenizer-dir",
                "--stages",
                "s1-frontend",
            ]
        )


def _peak_row(peak):
    row = _min_row("vllm")
    row["requests"] = {
        "max_prompt_tokens": peak,
        "max_completion_tokens": 32,
        "length_stops": 0,
        "prefill_tps": None,
        "decode_tps": None,
        "source": "suite",
    }
    return row


def _window_env(monkeypatch, counted=None, declared=None):
    """ctx 16384 with an output limit of 8192: the usable window is 8192."""
    monkeypatch.delenv("A770B_OUTPUT_TOKENS", raising=False)
    monkeypatch.delenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", raising=False)
    if declared is not None:
        monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", str(declared))
    figure = (None, "") if counted is None else (counted, "tokenized")
    monkeypatch.setattr(ql, "_tokenize_kit", lambda _stages, _tokenizer: figure)


@pytest.mark.parametrize("source", ["declared", "tokenized"])
def test_window_admits_a_kit_that_fills_the_usable_window(monkeypatch, source):
    _window_env(monkeypatch, **{"declared" if source == "declared" else "counted": 8192})
    plan = ql.window_plan(16384, None)
    assert plan["usable"] == 8192
    assert plan["action"] == "ok"
    assert plan["headroom_left"] == 0
    assert plan["row_peak_tokens"] is None
    assert "recorded peak" not in plan["message"]
    assert "need" not in plan and "headroom_ratio" not in plan


@pytest.mark.parametrize("source", ["declared", "tokenized"])
def test_window_refuses_a_kit_above_the_usable_window(monkeypatch, source):
    _window_env(monkeypatch, **{"declared" if source == "declared" else "counted": 8193})
    # A small recorded peak does not rescue it.
    plan = ql.window_plan(16384, None, [], _peak_row(100))
    assert plan["action"] == "refuse"
    assert plan["kit_tokens"] == 8193
    assert plan["headroom_left"] == -1
    assert plan["row_peak_tokens"] == 100
    assert "cannot hold the kit prompt 8193" in plan["message"]
    assert "recorded peak prompt is 100 (never refuses)" in plan["message"]


def test_window_prefers_the_declared_then_the_tokenized_figure(monkeypatch):
    _window_env(monkeypatch, counted=3000, declared=2000)
    plan = ql.window_plan(16384, None, [], _peak_row(4000))
    assert (plan["kit_tokens"], plan["kit_source"]) == (2000, "A770B_QUALIFY_KIT_PROMPT_TOKENS")
    _window_env(monkeypatch, counted=3000)
    plan = ql.window_plan(16384, None, [], _peak_row(4000))
    assert (plan["kit_tokens"], plan["kit_source"]) == (3000, "tokenized")
    assert plan["row_peak_tokens"] == 4000


@pytest.mark.parametrize("source", ["declared", "tokenized"])
def test_window_peak_above_usable_does_not_refuse_a_kit_that_fits(monkeypatch, source):
    _window_env(monkeypatch, **{"declared" if source == "declared" else "counted": 8000})
    plan = ql.window_plan(16384, None, [], _peak_row(9000))
    assert plan["action"] == "ok"
    assert plan["kit_tokens"] == 8000
    assert plan["headroom_left"] == 192
    assert plan["row_peak_tokens"] == 9000
    assert "recorded peak prompt is 9000, above the usable window" in plan["message"]


def test_window_without_a_count_admits_a_peak_above_usable(monkeypatch):
    _window_env(monkeypatch)
    plan = ql.window_plan(16384, None, [], _peak_row(9000))
    assert plan["action"] == "ok"
    assert (plan["kit_tokens"], plan["kit_source"]) == (9000, "requests.max_prompt_tokens")
    assert plan["headroom_left"] == -808
    assert plan["row_peak_tokens"] == 9000
    assert "recorded peak prompt is 9000, above the usable window" in plan["message"]
    assert "holds" not in plan["message"]


def test_window_with_no_figure_is_unknown(monkeypatch):
    _window_env(monkeypatch)
    plan = ql.window_plan(16384, None, [], _min_row("vllm") | {"requests": None})
    assert plan["action"] == "unknown"
    assert plan["kit_tokens"] is None
    assert plan["headroom_left"] is None
    assert plan["row_peak_tokens"] is None


@pytest.mark.parametrize(
    "counted,peak,expected",
    [(8000, 9000, "pass"), (None, 8000, "pass"), (None, 9000, "unknown"), (8193, 100, "fail")],
)
def test_window_hold_check_follows_the_admission(kit_env, tmp_path, monkeypatch, counted, peak, expected):
    plan = ql.build_plan(_gguf_args())
    _window_env(monkeypatch, counted=counted)
    plan["window"] = ql.window_plan(16384, None, [], _peak_row(peak))
    job = _job(tmp_path, plan)
    (job / "evidence" / "collected.json").write_text(json.dumps({"statistics": _stats()}))
    result = ql.summarise(str(job))
    check = _check_named(result, "usable-window-holds-kit")
    assert check["result"] == expected
    assert result["window"]["row_peak_tokens"] == peak
    assert result["headroom_left"] == plan["window"]["headroom_left"]


def test_window_hold_check_reads_an_older_job(kit_env, tmp_path):
    plan = ql.build_plan(_gguf_args())
    plan["window"] = {
        "served_ctx": 16384, "output_limit": 8192, "usable": 8192,
        "kit_tokens": 1000, "kit_source": "requests.max_prompt_tokens",
        "headroom_ratio": 0.25, "need": 1250, "headroom_left": 7192,
        "action": "ok", "message": "recorded",
    }
    job = _job(tmp_path, plan)
    (job / "evidence" / "collected.json").write_text(json.dumps({"statistics": _stats()}))
    result = ql.summarise(str(job))
    assert _check_named(result, "usable-window-holds-kit")["result"] == "pass"
    assert result["headroom_left"] == 7192


def test_engine_thinking_kv_and_backend_errors(kit_env, tmp_path):
    path = _write_profiles(tmp_path, "vllm", "sample-vllm")
    with pytest.raises(ql.QualifyError, match="not the profile engine"):
        ql.build_plan(
            [
                "--engine",
                "sglang",
                "--model",
                "sample-vllm",
                "--profiles-file",
                str(path),
                "--tokenizer",
                "/tmp/tokenizer-dir",
            ]
        )
    row = _min_row("llama.cpp")
    row["reasoning"] = "on"
    row["thinking"] = {"mode": "on", "budget": 2048}
    row["backend"] = "vulkan"
    thought = tmp_path / "think.json"
    thought.write_text(json.dumps(_wrap(row, "sample-row")))
    plan = ql.build_plan(
        [
            "--engine",
            "llama.cpp",
            "--model",
            "sample-row",
            "--profiles-file",
            str(thought),
            "--tokenizer",
            "/tmp/tokenizer-dir",
        ]
    )
    assert plan["gen"] == 2368
    assert plan["reasoning"] == "on"
    with pytest.raises(ql.QualifyError, match="--kv-v"):
        ql.build_plan(
            [
                "--engine",
                "llama.cpp",
                "--model",
                "sample-row",
                "--profiles-file",
                str(thought),
                "--tokenizer",
                "/tmp/tokenizer-dir",
                "--kv-v",
                "q4_0",
            ]
        )
    broken = _min_row("llama.cpp")
    broken["extra"] = 'unclosed "'
    bad = tmp_path / "bad-extra.json"
    bad.write_text(json.dumps(_wrap(broken, "sample-row")))
    with pytest.raises(ql.QualifyError, match="could not parse"):
        ql.build_plan(
            [
                "--engine",
                "llama.cpp",
                "--model",
                "sample-row",
                "--profiles-file",
                str(bad),
                "--tokenizer",
                "/tmp/tokenizer-dir",
            ]
        )
    with pytest.raises(ql.QualifyError, match="invalid choice") as caught:
        ql.build_plan(_gguf_args(["--backend", "metal"]))
    assert "needs --engine and --model" not in str(caught.value)


def test_i4_secret_names_and_folded_api_key(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_API_KEY_RAW", "secret-raw")
    monkeypatch.setenv("A770B_HF_TOKEN_READ", "secret-token")
    monkeypatch.setenv("A770B_TOKENIZER", "/tmp/tokenizer-dir")
    monkeypatch.setenv("A770B_API_KEY_FILE", "/tmp/key")
    names = [name for name, _value in ql.iter_forward_env()]
    assert "A770B_API_KEY_RAW" not in names
    assert "A770B_HF_TOKEN_READ" not in names
    assert "A770B_TOKENIZER" in names
    assert "A770B_API_KEY_FILE" in names
    with pytest.raises(ql.QualifyError, match="api-key"):
        ql.build_plan(_gguf_args(["--extra=--api_key=secret"]))
    row = _min_row("vllm")
    row["extra"] = "--api_key=secret"
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(_wrap(row, "sample-vllm")))
    with pytest.raises(ql.QualifyError, match="api-key"):
        ql.build_plan(
            [
                "--engine",
                "vllm",
                "--model",
                "sample-vllm",
                "--profiles-file",
                str(path),
                "--tokenizer",
                "/tmp/tokenizer-dir",
            ]
        )
    assert ql.scrub_argv(["serve", "--api_key", "secret", "--ctx", "1"]) == ["serve", "--ctx", "1"]


def test_i2_queued_without_a_pid_is_not_lost(tmp_path):
    job = tmp_path / "job"
    job.mkdir(mode=0o700)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ql.status_merge(
        str(job),
        {"state": "queued", "phase": "preflight", "pid": None, "pid_starttime": None, "started": stamp, "trips": []},
    )
    assert ql.status_show(str(job))["state"] == "queued"
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
    ql.status_merge(str(job), {"started": old})
    assert ql.status_show(str(job))["state"] == "lost"


def test_i17_absorb_is_read_by_summarise(kit_env, tmp_path):
    plan = ql.build_plan(_gguf_args(["--absorb-max-s", "30", "--ctx", "131072"]))
    job = _job(tmp_path, plan)
    (job / "evidence" / "collected.json").write_text(
        json.dumps(
            {
                "statistics": _stats(),
                "ttft_8k": 8.1,
                "ttft_far": 112.2,
                "depth_pass": True,
            }
        )
    )
    result = ql.summarise(str(job))
    assert result["absorb_max_s"] == 30
    assert isinstance(result["useful_ctx"], int)
    assert result["useful_ctx"] <= plan["ctx"]
    assert result["useful_ctx"] < plan["ctx"]


def test_i15_export_nulls_unconfirmed_request_fields(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    plan = ql.build_plan(_gguf_args(["--ctx", "131072"]))
    job = _job(tmp_path, plan)
    (job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    result = ql.summarise(str(job))
    import profiling_contract as pc

    result["profiling"] = pc.receipt("llama.cpp", {"--metrics": False, pc.VERBOSITY_SWITCH: False})
    result["suite"]["requests"] = {
        "max_prompt_tokens": 15514,
        "max_completion_tokens": 7668,
        "length_stops": 2,
        "prefill_tps": 12.5,
        "decode_tps": 3.5,
        "source": "suite",
    }
    result["requests.prefill_tps"] = 12.5
    result["requests.decode_tps"] = 3.5
    result["requests.length_stops"] = 2
    result["speed.delivered"] = {"prefill_tps": 9.0, "decode_tps": 8.0, "source": "suite"}
    (job / "result.json").write_text(json.dumps(result))
    out = tmp_path / "nulls.json"
    ql.export_job(str(job), str(out), False)
    row = json.loads(out.read_text())
    assert row["requests"]["prefill_tps"] is None
    assert row["requests"]["decode_tps"] is None
    assert row["requests"]["length_stops"] is None
    assert row["speed"]["delivered"] is None
    assert row["requests"]["max_prompt_tokens"] == 15514


def test_export_requests_come_from_counted_stages_only(kit_env, tmp_path, monkeypatch):
    """A design or reference stage with the largest request does not set the row's requests."""
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    job = _job(tmp_path, ql.build_plan(_gguf_args(["--ctx", "131072"])))
    base, instrument = _counted_stage()

    def stage(name, counts, prompt, completion, stops, prefill, decode):
        capture = job / "evidence" / (name + ".task.md")
        capture.write_text(
            "## server-side timings during the run\n"
            f"prefill tok/s over all prompts={prefill}\ndecode tok/s median={decode}\n"
        )
        return dict(
            base, id=name, label=name, counts_toward_pass=counts, capture=str(capture),
            max_prompt_tokens=prompt, max_completion_tokens=completion, length_stops=stops,
        )

    attempts = [
        [stage("s0-design", False, 90000, 9000, 3, 100, 10), stage("s1-frontend", True, 3000, 300, 0, 500, 20)],
        [stage("s2-backend", True, 4000, 200, 1, 600, 30), stage("ref-python-pov", False, 99000, 9900, 5, 900, 90)],
        [stage("ref-javascript-forth", False, 95000, 9500, 7, 950, 95)],
    ]
    for number, stages in enumerate(attempts):
        results = job / "evidence" / f"suite-{number}.json"
        results.write_text(json.dumps({"instrument": instrument, "stages": stages}))
        ql.apply_phase(str(job), "suite", f"suite complete: {results}\n", 0)
    collected = _assemble_from_suite(job, json.loads((job / "evidence" / "suite.json").read_text()))
    assert collected["requests"]["max_prompt_tokens"] == 4000
    assert collected["requests"]["max_completion_tokens"] == 300
    assert collected["requests"]["length_stops"] == 1
    # A later attempt with a reading replaces the rate; maxima and stops accumulate.
    assert collected["requests"]["prefill_tps"] == 600
    assert collected["requests"]["decode_tps"] == 30
    assert collected["peak_prompt_tokens"] == 99000
    ql.summarise(str(job))
    out = tmp_path / "counted.json"
    ql.export_job(str(job), str(out), True)
    row = json.loads(out.read_text())
    assert row["requests"]["max_prompt_tokens"] == 4000
    assert row["requests"]["max_completion_tokens"] == 300


def test_export_collision_warning_and_card_name(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    plan = ql.build_plan(_gguf_args(["--ctx", "131072"]))
    job = _job(tmp_path, plan)
    (job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    ql.summarise(str(job))
    other = _min_row("llama.cpp")
    other["instrument"] = "seat:old"
    other["evidence"] = "seat pass at 16384"
    other["task"] = "code-read"
    registry = tmp_path / "existing.json"
    registry.write_text(json.dumps(_wrap(other, "already")))
    stored = json.loads((job / "plan.json").read_text())
    stored["profiles_file"] = str(registry)
    (job / "plan.json").write_text(json.dumps(stored))
    out = tmp_path / "collide.json"
    ql.export_job(str(job), str(out), False)
    todo = json.loads(open(str(out) + ".todo.json", encoding="utf-8").read())
    assert todo.get("warnings")
    report = (job / "report.md").read_text()
    assert "config/registry/a770.inference.json" in report


def test_render_report_uses_the_plan_card(tmp_path, monkeypatch):
    monkeypatch.delenv("A770B_CARD", raising=False)
    monkeypatch.delenv("A770B_CARD_MODE", raising=False)
    text = ql.render_report(os.path.join("job", "sample"), {"engine": "llama.cpp", "checks": []})
    assert "config/registry/<card>.inference.json" in text


def test_i8_opencode_home_when_path_is_not_v1(kit_env, tmp_path, monkeypatch):
    """OpenCode 1.19.6 under A770B_OPENCODE_HOME counts when PATH has none."""
    import shutil

    home = tmp_path / "opencode-home"
    home.mkdir()
    binary = home / "opencode"
    binary.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in --version) printf '%s\\n' '1.19.6'; exit 0 ;; esac\n"
        "case \"$1:$2\" in run:--help) printf '%s\\n' 'opencode run --dir DIR'; exit 0 ;; esac\n"
        "exit 1\n"
    )
    binary.chmod(0o755)
    uv = shutil.which("uv")
    assert uv
    path = os.pathsep.join([os.path.dirname(uv), "/usr/bin", "/bin"])
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("A770B_DEFER_DATA_DIRS", "1")
    monkeypatch.setenv("A770B_DATA", str(data))
    monkeypatch.setenv("A770B_PROJECT", PROJECT)
    monkeypatch.setenv("A770B_OPENCODE_BIN", "")
    monkeypatch.setenv("A770B_OPENCODE_HOME", str(home))
    monkeypatch.delenv("A770B_QUALIFY_OPENCODE_VERSION", raising=False)
    assert ql.opencode_version(PROJECT) == "1.19.6"
    assert not (data / "logs").exists()
    assert not (data / "results").exists()


def test_confirm_started_reads_engine_logs_and_metrics(kit_env, tmp_path, monkeypatch):
    """Real engine-log excerpts plus a local metrics body, not a card."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    monkeypatch.setenv("A770B_QUALIFY_OPENCODE_VERSION", "0-test")
    monkeypatch.setenv("A770B_DEFER_DATA_DIRS", "1")
    monkeypatch.setenv("A770B_DATA", str(tmp_path / "data"))
    fixture = os.path.join(HERE, "fixtures", "qualify")
    body = open(os.path.join(fixture, "metrics-llamacpp.prom"), "rb").read()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        plan = ql.build_plan(_gguf_args())
        job = _job(tmp_path, plan)
        log = open(os.path.join(fixture, "engine-llama.log"), encoding="utf-8").read()
        receipt = ql.confirm_server(str(job), log, host, port)
        assert receipt["confirmed"]["--metrics"] is True
        assert receipt["confirmed"][pc.VERBOSITY_SWITCH] is True
        vllm = _write_profiles(tmp_path, "vllm", "sample-vllm")
        vplan = ql.build_plan(
            [
                "--engine",
                "vllm",
                "--model",
                "sample-vllm",
                "--profiles-file",
                str(vllm),
                "--tokenizer",
                "/tmp/tokenizer-dir",
            ]
        )
        vjob = tmp_path / "vjob"
        vjob.mkdir(mode=0o700)
        (vjob / "evidence").mkdir()
        ql.init_job(str(vjob), vplan, "setsid")
        vlog = open(os.path.join(fixture, "engine-vllm.log"), encoding="utf-8").read()
        vreceipt = ql.confirm_server(str(vjob), vlog, "127.0.0.1", 9)
        assert vreceipt["confirmed"][pc.flags("vllm")[0]] is True
    finally:
        server.shutdown()
        server.server_close()


def test_window_reset_aged_out_is_not_a_new_reset(kit_env, tmp_path):
    plan = ql.build_plan(_gguf_args())
    job = _job(tmp_path, plan)
    collected = {"window_resets": -1, "statistics": _stats(), "hooks": {"pre_started": False}}
    (job / "evidence" / "collected.json").write_text(json.dumps(collected))
    result = ql.summarise(str(job))
    check = next(item for item in result["checks"] if item["name"] == "window-no-resets")
    assert check["result"] == "pass"


def test_card_without_idle_baseline_names_that_gap(kit_env, tmp_path):
    plan = ql.build_plan(_gguf_args())
    job = _job(tmp_path, plan)
    collected = {
        "statistics": _stats(),
        "hooks": {"pre_started": False},
        "card_free": {"containers": 0, "vram_gib": 0.4, "idle_gib": None},
    }
    (job / "evidence" / "collected.json").write_text(json.dumps(collected))
    result = ql.summarise(str(job))
    check = next(item for item in result["checks"] if item["name"] == "card-free-after")
    assert check["result"] == "unknown"
    assert check["reason"] == "no idle VRAM baseline"


def test_empty_patch_is_named_from_the_verify_evidence(kit_env, tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "results").mkdir(parents=True)
    monkeypatch.setenv("A770B_DATA", str(data))
    label = "candidate-empty"
    (data / "results" / f"{label}.verify.json").write_text(
        json.dumps({"error": "patch is empty — that run changed nothing, there is nothing to verify"})
    )
    copied = ql._stage_copy({"id": "s0-design", "label": label, "outcome": "verify_error", "working": False})
    assert copied["outcome"] == "empty_patch"
    assert "changed nothing" in copied["empty_patch"]
    plan = ql.build_plan(_gguf_args())
    job = _job(tmp_path, plan)
    collected = {
        "statistics": _stats(),
        "hooks": {"pre_started": False},
        "suite": {"completed": False, "stages": [copied]},
    }
    (job / "evidence" / "collected.json").write_text(json.dumps(collected))
    result = ql.summarise(str(job))
    assert result["empty_patches"][0]["stage"] == "s0-design"
    assert "verify.json" in result["empty_patches"][0]["evidence"] or "changed nothing" in result["empty_patches"][0]["evidence"]


def test_allow_incomplete_export_writes_nulls_and_no_illegal_speed_key(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    plan = ql.build_plan(_gguf_args(["--fit-only"]))
    job = _job(tmp_path, plan)
    collected = {
        "load_ok": True,
        "vram_after_load": 4.0,
        "vram_cap": 15.3,
        "hooks": {"pre_started": False},
        "card_free": {"containers": 0, "vram_gib": 0.4, "idle_gib": 0.4},
    }
    (job / "evidence" / "collected.json").write_text(json.dumps(collected))
    ql.summarise(str(job))
    out = tmp_path / "row.json"
    ql.export_job(str(job), str(out), True)
    row = json.loads(out.read_text())
    assert "decode_tps / speed.prefill_tps" not in row.get("speed", {})
    assert row["vram_gib_after_load"] == 4.0
    written_todo = out.with_name(out.name + ".todo.json")
    assert written_todo.is_file()
    todo = json.loads(written_todo.read_text())
    assert todo["allow_incomplete"] is True
    assert todo["missing_statistics"]
    for key in ("useful_ctx", "ram_gb_extra"):
        if key in row:
            assert row[key] is None or isinstance(row[key], (int, float))


def test_exported_bench_flags_carry_only_measurement_options(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    job = _job(tmp_path, ql.build_plan(_gguf_args(["--ctx", "131072"])))
    command = (
        "uvx llama-benchy --base-url http://127.0.0.1:7890/v1 --served-model-name local-builder "
        "--model local-builder --tokenizer /srv/invented/my\\ models/tok --api-key from-key-file "
        "--pp 8192 32768 --tg 128 --depth 0 --runs 3 --concurrency 1 --no-cache --skip-coherence "
        "--latency-mode generation --extra-body return_token_ids=false chat_template=/srv/invented/t.jinja "
        "--format json --save-result /mnt/invented/evidence/speed-bench.json "
        "--a-later-option /opt/invented "
    )
    collected = _measured_collected(_stats())
    collected["bench"] = {
        "tool": "llama-benchy",
        "prompt": 8192,
        "gen": 128,
        "flags": command,
        "at_depth": {"8192": {"pp": 120.0, "tg": 40.0}},
        "source": "speed-bench.mapped.json",
    }
    (job / "evidence" / "collected.json").write_text(json.dumps(collected))
    ql.summarise(str(job))
    out = tmp_path / "outside" / "row.json"
    out.parent.mkdir()
    ql.export_job(str(job), str(out), False)
    text = out.read_text()
    assert json.loads(text)["speed"]["bench"]["flags"] == (
        "--pp 8192 32768 --tg 128 --depth 0 --runs 3 --concurrency 1 --no-cache "
        "--skip-coherence --latency-mode generation --extra-body return_token_ids=false"
    )
    assert "invented" not in text
    assert json.loads((job / "result.json").read_text())["bench"]["flags"] == command


@pytest.mark.parametrize("reasoning", ["on", "off"])
def test_result_measured_tasks_thinking_follows_the_plan(kit_env, tmp_path, reasoning):
    plan = ql.build_plan(_gguf_args(["--ctx", "131072", "--reasoning", reasoning]))
    job = _job(tmp_path, plan)
    stage, instrument = _counted_stage()
    collected = _assemble_from_suite(job, {"completed": True, "stages": [stage], "instrument": instrument})
    assert [task["thinking"] for task in collected["measured_tasks"].values()] == [reasoning]
    ql.summarise(str(job))
    result = json.loads((job / "result.json").read_text())
    assert [task["thinking"] for task in result["measured_tasks"].values()] == [reasoning]


def test_export_preserves_row_identity_fields_and_absent_stays_valid(kit_env, tmp_path, monkeypatch):
    """_row_fields and export_job preserve artifact, engine_tested, and image_options through profiles check."""
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")

    # Absent on row: _row_fields and exported row omit the keys and stay valid.
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    plain_profiles = _write_profiles(plain_dir, "llama.cpp", "sample-plain")
    plain_plan = ql.build_plan([
        "--engine", "llama.cpp",
        "--model", "sample-plain",
        "--profiles-file", str(plain_profiles),
        "--tokenizer", "/tmp/tokenizer-dir",
    ])
    for key in ("artifact", "engine_tested", "image_options"):
        assert key not in plain_plan["row_fields"]
    plain_job = tmp_path / "plain-job"
    plain_job.mkdir(mode=0o700)
    (plain_job / "evidence").mkdir()
    ql.init_job(str(plain_job), plain_plan, "setsid")
    (plain_job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    ql.summarise(str(plain_job))
    plain_out = tmp_path / "outside" / "plain-row.json"
    plain_out.parent.mkdir()
    ql.export_job(str(plain_job), str(plain_out), False)
    exported_plain = json.loads(plain_out.read_text())
    assert exported_plain["model"] == "sample.gguf"
    for key in ("artifact", "engine_tested", "image_options"):
        assert key not in exported_plain

    # Present on row with matching engine-evidence.json: exports artifact and engine_tested, omits image_options with warning.
    rich_row = _min_row("llama.cpp")
    rich_row["artifact"] = {
        "repo": "org/sample-gguf",
        "revision": "0" * 40,
        "licence": "apache-2.0",
        "files": [
            {
                "path": "weights/sample.gguf",
                "bytes": 4096,
                "sha256": "a" * 64,
                "local_path": "sample.gguf",
            }
        ],
    }
    rich_row["engine_tested"] = {
        "recipe": "llama-vulkan",
        "build": "b10920",
        "commit": "eafe15a5e",
        "base_digest": "sha256:" + ("b" * 64),
    }
    rich_row["image_options"] = {"env": {"GGML_VK_DISABLE_COOPMAT": "1"}}
    rich_profiles = tmp_path / "rich.json"
    rich_profiles.write_text(json.dumps(_wrap(rich_row, "sample-rich")))

    rich_plan = ql.build_plan([
        "--engine", "llama.cpp",
        "--model", "sample-rich",
        "--profiles-file", str(rich_profiles),
        "--tokenizer", "/tmp/tokenizer-dir",
    ])
    assert rich_plan["artifact"] == "sample.gguf"
    assert rich_plan["row_fields"]["artifact"] == rich_row["artifact"]
    assert rich_plan["row_fields"]["engine_tested"] == rich_row["engine_tested"]
    assert rich_plan["row_fields"]["image_options"] == rich_row["image_options"]

    rich_job = tmp_path / "rich-job"
    rich_job.mkdir(mode=0o700)
    (rich_job / "evidence").mkdir()
    ql.init_job(str(rich_job), rich_plan, "setsid")
    (rich_job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    (rich_job / "evidence" / "engine-evidence.json").write_text(json.dumps({
        "engine": "llama.cpp",
        "build": "10920 (eafe15a5e)",
        "weight_hashes": [
            {"path": "sample.gguf", "bytes": 4096, "sha256": "a" * 64},
        ],
        "image_options": {"env": {"GGML_VK_DISABLE_COOPMAT": "1"}},
    }))
    result = ql.summarise(str(rich_job))
    rich_out = tmp_path / "outside" / "rich-row.json"
    ql.export_job(str(rich_job), str(rich_out), False)
    exported_rich = json.loads(rich_out.read_text())
    assert exported_rich["model"] == "sample.gguf"
    assert exported_rich["artifact"] == rich_row["artifact"]
    assert exported_rich["engine_tested"] == rich_row["engine_tested"]
    assert exported_rich["image_options"] == rich_row["image_options"]
    rich_todo = json.loads((tmp_path / "outside" / "rich-row.json.todo.json").read_text())
    assert not any(w.startswith("image_options omitted:") for w in rich_todo.get("warnings", []))
    assert "engine_tested" not in rich_todo["fields"]

    # Invalid row_artifact on result fails export_job via profiles.py check.
    result["row_artifact"] = {
        "repo": "/bad/repo",
        "revision": "0" * 40,
        "licence": "apache-2.0",
        "files": [{"path": "sample.gguf", "bytes": 4096, "sha256": "a" * 64}],
    }
    (rich_job / "result.json").write_text(json.dumps(result))
    with pytest.raises(ql.QualifyError, match="profiles check failed"):
        ql.export_job(str(rich_job), str(tmp_path / "outside" / "bad-row.json"), False)


def test_export_evidence_gate_for_engine_tested_artifact_and_image_options(kit_env, tmp_path, monkeypatch):
    """engine_tested, artifact, and image_options require matching serve evidence."""
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")

    row = _min_row("llama.cpp")
    row["artifact"] = {
        "repo": "org/sample-gguf",
        "revision": "0" * 40,
        "licence": "apache-2.0",
        "files": [
            {"path": "sub/first.gguf", "bytes": 100, "sha256": "a" * 64},
            {"path": "second.gguf", "bytes": 200, "sha256": "b" * 64, "local_path": "local-second.gguf"},
        ],
    }
    row["engine_tested"] = {"recipe": "llama-vulkan", "build": "b12855"}
    row["image_options"] = {"unset": ["GGML_VK_DISABLE_COOPMAT"]}
    profiles_file = tmp_path / "profiles.json"
    profiles_file.write_text(json.dumps(_wrap(row, "sample-gated")))
    plan = ql.build_plan([
        "--engine", "llama.cpp",
        "--model", "sample-gated",
        "--profiles-file", str(profiles_file),
        "--tokenizer", "/tmp/tokenizer-dir",
    ])
    outside = tmp_path / "outside"
    outside.mkdir()

    # 1. Missing engine-evidence.json omits engine_tested, artifact, and image_options with todo warnings.
    missing_root = tmp_path / "missing"
    missing_root.mkdir()
    missing_job = _job(missing_root, plan)
    (missing_job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    ql.summarise(str(missing_job))
    out_missing = outside / "missing.json"
    ql.export_job(str(missing_job), str(out_missing), False)
    exported_missing = json.loads(out_missing.read_text())
    for key in ("engine_tested", "artifact", "image_options"):
        assert key not in exported_missing
    todo_missing = json.loads((outside / "missing.json.todo.json").read_text())
    assert "engine_tested" in todo_missing["fields"]
    warnings_missing = todo_missing.get("warnings", [])
    assert any(w.startswith("engine_tested omitted: serve evidence did not confirm build") for w in warnings_missing)
    assert "artifact omitted: weight_hashes missing or mismatched" in warnings_missing
    assert "image_options omitted: serve evidence did not confirm image_options" in warnings_missing

    # 2. Mismatched build, weight_hashes, and image_options omit all three and warn.
    mismatch_root = tmp_path / "mismatch"
    mismatch_root.mkdir()
    mismatch_job = _job(mismatch_root, plan)
    (mismatch_job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    (mismatch_job / "evidence" / "engine-evidence.json").write_text(json.dumps({
        "engine": "llama.cpp",
        "build": "99999 (deadbeef)",
        "weight_hashes": [
            {"path": "first.gguf", "bytes": 100, "sha256": "a" * 64},
            {"path": "local-second.gguf", "bytes": 200, "sha256": "c" * 64},
        ],
        "image_options": {"env": {"GGML_VK_DISABLE_COOPMAT": "1"}},
    }))
    ql.summarise(str(mismatch_job))
    out_mismatch = outside / "mismatch.json"
    ql.export_job(str(mismatch_job), str(out_mismatch), False)
    exported_mismatch = json.loads(out_mismatch.read_text())
    assert "engine_tested" not in exported_mismatch
    assert "artifact" not in exported_mismatch
    assert "image_options" not in exported_mismatch
    todo_mismatch = json.loads((outside / "mismatch.json.todo.json").read_text())
    assert "engine_tested" in todo_mismatch["fields"]
    assert any(w.startswith("engine_tested omitted:") for w in todo_mismatch["warnings"])
    assert "artifact omitted: weight_hashes missing or mismatched" in todo_mismatch["warnings"]
    assert "image_options omitted: serve evidence did not confirm image_options" in todo_mismatch["warnings"]

    # 3. Matching build, weight_hashes, and image_options export all three cleanly.
    match_root = tmp_path / "match"
    match_root.mkdir()
    match_job = _job(match_root, plan)
    (match_job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    (match_job / "evidence" / "engine-evidence.json").write_text(json.dumps({
        "engine": "llama.cpp",
        "build": "12855 (9a278b02b)",
        "weight_hashes": [
            {"path": "first.gguf", "bytes": 100, "sha256": "a" * 64},
            {"path": "local-second.gguf", "bytes": 200, "sha256": "b" * 64},
        ],
        "image_options": {"unset": ["GGML_VK_DISABLE_COOPMAT"]},
    }))
    ql.summarise(str(match_job))
    out_match = outside / "match.json"
    ql.export_job(str(match_job), str(out_match), False)
    exported_match = json.loads(out_match.read_text())
    assert exported_match["engine_tested"] == row["engine_tested"]
    assert exported_match["artifact"] == row["artifact"]
    assert exported_match["image_options"] == row["image_options"]
    todo_match = json.loads((outside / "match.json.todo.json").read_text())
    assert "engine_tested" not in todo_match["fields"]
    assert not todo_match.get("warnings")

    # 4. vLLM version matching, commit checks, and result.image_options explicit override.
    assert ql._evidence_matches_engine({"version": "0.21.1.dev18+g8df6feb7d"}, {"build": "0.21.1.dev18+g8df6feb7d"})
    assert not ql._evidence_matches_engine({"version": "0.21.2"}, {"build": "0.21.1.dev18+g8df6feb7d"})
    assert ql._evidence_matches_engine({"build": "12855 (9a278b02b)"}, {"build": "12855"})
    assert ql._evidence_matches_engine({"build": "12855 (9a278b02b)"}, {"build": "b12855"})
    assert not ql._evidence_matches_engine({"build": "12855 (9a278b02b)"}, {"build": "b1285"})
    assert ql._evidence_matches_engine({"build": "12855 (9a278b02b)"}, {"build": "b12855", "commit": "9a278b02b"})
    assert ql._evidence_matches_engine({"build": "12855 (9a278b02b)"}, {"build": "b12855", "commit": "9A278B0"})
    assert not ql._evidence_matches_engine({"build": "12855 (9a278b02b)"}, {"build": "b12855", "commit": "abcdef1"})
    assert ql._evidence_matches_engine({"build": "12855", "commit": "9a278b02b"}, {"build": "b12855", "commit": "9a278b0"})
    assert not ql._evidence_matches_engine({"build": "12855", "commit": "9a278b02b"}, {"build": "b12855", "commit": "abcdef1"})
    assert not ql._evidence_matches_engine({"build": "beta1"}, {"build": "eta1"})

    # 5. Build number matches ("b10920" vs "10920 (eafe15a5e)") but commit contradicts -> engine_tested omitted.
    commit_row = _min_row("llama.cpp")
    commit_row["engine_tested"] = {"recipe": "llama-vulkan", "build": "b10920", "commit": "abcdef1"}
    commit_profiles = tmp_path / "commit-profiles.json"
    commit_profiles.write_text(json.dumps(_wrap(commit_row, "sample-commit-mismatch")))
    commit_plan = ql.build_plan([
        "--engine", "llama.cpp",
        "--model", "sample-commit-mismatch",
        "--profiles-file", str(commit_profiles),
        "--tokenizer", "/tmp/tokenizer-dir",
    ])
    commit_root = tmp_path / "commit-mismatch"
    commit_root.mkdir()
    commit_job = _job(commit_root, commit_plan)
    (commit_job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    (commit_job / "evidence" / "engine-evidence.json").write_text(json.dumps({
        "engine": "llama.cpp",
        "build": "10920 (eafe15a5e)",
    }))
    ql.summarise(str(commit_job))
    out_commit = outside / "commit-mismatch.json"
    ql.export_job(str(commit_job), str(out_commit), False)
    exported_commit = json.loads(out_commit.read_text())
    assert "engine_tested" not in exported_commit
    todo_commit = json.loads((outside / "commit-mismatch.json.todo.json").read_text())
    assert "engine_tested" in todo_commit["fields"]
    assert any(w.startswith("engine_tested omitted:") for w in todo_commit.get("warnings", []))

    match_result = json.loads((match_job / "result.json").read_text())
    match_result["image_options"] = {"env": {"GGML_VK_DISABLE_COOPMAT": "1"}}
    (match_job / "result.json").write_text(json.dumps(match_result))
    out_result_io = outside / "result-io.json"
    ql.export_job(str(match_job), str(out_result_io), False)
    # The result value is unconfirmed. The profile value is confirmed, so it is copied.
    assert json.loads(out_result_io.read_text())["image_options"] == row["image_options"]
    assert not any(
        w.startswith("image_options omitted:")
        for w in json.loads((outside / "result-io.json.todo.json").read_text()).get("warnings", [])
    )


def test_unconfirmed_result_does_not_mask_a_confirmed_profile_field(kit_env, tmp_path, monkeypatch):
    """A result field the evidence rejects must not hide the same field on the profile."""
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    profile_artifact = {
        "repo": "org/sample-gguf",
        "revision": "0" * 40,
        "licence": "apache-2.0",
        "files": [{"path": "sample.gguf", "bytes": 4096, "sha256": "a" * 64}],
    }
    result_artifact = {
        "repo": "org/sample-gguf",
        "revision": "1" * 40,
        "licence": "apache-2.0",
        "files": [{"path": "sample.gguf", "bytes": 4096, "sha256": "b" * 64}],
    }
    profile_engine = {"recipe": "llama-vulkan", "build": "b12855", "commit": "9a278b02b"}
    result_engine = {"recipe": "llama-vulkan", "build": "b1", "commit": "abcdef1"}
    profile_options = {"unset": ["GGML_VK_DISABLE_COOPMAT"]}
    result_options = {"env": {"GGML_VK_DISABLE_COOPMAT": "1"}}
    plan = ql.build_plan(_gguf_args(["--ctx", "131072"]))
    outside = tmp_path / "outside"
    outside.mkdir()

    root = tmp_path / "masked"
    root.mkdir()
    job = _job(root, plan)
    (job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    (job / "evidence" / "engine-evidence.json").write_text(json.dumps({
        "engine": "llama.cpp",
        "build": "12855 (9a278b02b)",
        "weight_hashes": [{"path": "sample.gguf", "bytes": 4096, "sha256": "a" * 64}],
        "image_options": profile_options,
    }))
    ql.summarise(str(job))
    stored = json.loads((job / "plan.json").read_text())
    stored["row_fields"]["artifact"] = profile_artifact
    stored["row_fields"]["engine_tested"] = profile_engine
    stored["row_fields"]["image_options"] = profile_options
    (job / "plan.json").write_text(json.dumps(stored))
    result = json.loads((job / "result.json").read_text())
    result["row_artifact"] = result_artifact
    result["engine_tested"] = result_engine
    result["image_options"] = result_options
    (job / "result.json").write_text(json.dumps(result))
    out = outside / "masked.json"
    ql.export_job(str(job), str(out), False)
    exported = json.loads(out.read_text())
    assert exported["artifact"] == profile_artifact
    assert exported["engine_tested"] == profile_engine
    assert exported["image_options"] == profile_options
    todo = json.loads((outside / "masked.json.todo.json").read_text())
    assert "engine_tested" not in todo["fields"]
    assert not any(
        w.startswith(("artifact omitted:", "engine_tested omitted:", "image_options omitted:"))
        for w in todo.get("warnings", [])
    )

    # A confirmed result still wins over a different profile value.
    stored["row_fields"]["artifact"] = result_artifact
    stored["row_fields"]["engine_tested"] = result_engine
    stored["row_fields"]["image_options"] = result_options
    (job / "plan.json").write_text(json.dumps(stored))
    result["row_artifact"] = profile_artifact
    result["engine_tested"] = profile_engine
    result["image_options"] = profile_options
    (job / "result.json").write_text(json.dumps(result))
    out_result = outside / "result-wins.json"
    ql.export_job(str(job), str(out_result), False)
    exported_result = json.loads(out_result.read_text())
    assert exported_result["artifact"] == profile_artifact
    assert exported_result["engine_tested"] == profile_engine
    assert exported_result["image_options"] == profile_options


def test_export_checks_result_level_identity_fields(kit_env, tmp_path, monkeypatch):
    """Result-level row_artifact, engine_tested and image_options need the same evidence as the row."""
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    artifact = {
        "repo": "org/sample-gguf",
        "revision": "0" * 40,
        "licence": "apache-2.0",
        "files": [{"path": "sample.gguf", "bytes": 4096, "sha256": "a" * 64}],
    }
    engine_tested = {"recipe": "llama-vulkan", "build": "b12855", "commit": "9a278b02b"}
    image_options = {"unset": ["GGML_VK_DISABLE_COOPMAT"]}
    plan = ql.build_plan(_gguf_args(["--ctx", "131072"]))
    outside = tmp_path / "outside"
    outside.mkdir()

    missing_root = tmp_path / "missing"
    missing_root.mkdir()
    missing_job = _job(missing_root, plan)
    (missing_job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    ql.summarise(str(missing_job))
    result = json.loads((missing_job / "result.json").read_text())
    result["row_artifact"] = artifact
    result["engine_tested"] = engine_tested
    result["image_options"] = image_options
    (missing_job / "result.json").write_text(json.dumps(result))
    out_missing = outside / "missing.json"
    ql.export_job(str(missing_job), str(out_missing), False)
    exported_missing = json.loads(out_missing.read_text())
    assert "artifact" not in exported_missing
    assert "engine_tested" not in exported_missing
    assert "image_options" not in exported_missing
    todo_missing = json.loads((outside / "missing.json.todo.json").read_text())
    assert "engine_tested" in todo_missing["fields"]
    warnings = todo_missing["warnings"]
    assert "artifact omitted: weight_hashes missing or mismatched" in warnings
    assert (
        "engine_tested omitted: serve evidence did not confirm build 'b12855' commit '9a278b02b'"
        in warnings
    )
    assert "image_options omitted: serve evidence did not confirm image_options" in warnings

    confirmed_root = tmp_path / "confirmed"
    confirmed_root.mkdir()
    confirmed_job = _job(confirmed_root, plan)
    (confirmed_job / "evidence" / "collected.json").write_text(json.dumps(_measured_collected(_stats())))
    (confirmed_job / "evidence" / "engine-evidence.json").write_text(json.dumps({
        "engine": "llama.cpp",
        "build": "12855 (9a278b02b)",
        "weight_hashes": [{"path": "sample.gguf", "bytes": 4096, "sha256": "a" * 64}],
        "image_options": image_options,
    }))
    ql.summarise(str(confirmed_job))
    confirmed = json.loads((confirmed_job / "result.json").read_text())
    confirmed["row_artifact"] = artifact
    confirmed["engine_tested"] = engine_tested
    confirmed["image_options"] = image_options
    (confirmed_job / "result.json").write_text(json.dumps(confirmed))
    out_confirmed = outside / "confirmed.json"
    ql.export_job(str(confirmed_job), str(out_confirmed), False)
    exported_confirmed = json.loads(out_confirmed.read_text())
    assert exported_confirmed["artifact"] == artifact
    assert exported_confirmed["engine_tested"] == engine_tested
    assert exported_confirmed["image_options"] == image_options
    todo_confirmed = json.loads((outside / "confirmed.json.todo.json").read_text())
    assert "engine_tested" not in todo_confirmed["fields"]
    assert not any(
        w.startswith(("artifact omitted:", "engine_tested omitted:", "image_options omitted:"))
        for w in todo_confirmed.get("warnings", [])
    )


def test_forward_env_includes_xdg_config_home(monkeypatch, tmp_path):
    xdg = tmp_path / "xdg-forward"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    forwarded = dict(ql.iter_forward_env())
    assert forwarded.get("XDG_CONFIG_HOME") == str(xdg)


def test_forward_env_preserves_image_option_vars_and_user_set_vars(tmp_path, monkeypatch):
    """forward-env forwards allow-listed image_options vars so systemd jobs keep explicit overrides."""
    import shlex
    import shutil

    monkeypatch.setenv("GGML_VK_DISABLE_COOPMAT", "0")
    monkeypatch.setenv("A770B_USER_SET_VARS", "GGML_VK_DISABLE_COOPMAT")
    forwarded_unit = dict(ql.iter_forward_env())
    assert forwarded_unit.get("GGML_VK_DISABLE_COOPMAT") == "0"
    assert forwarded_unit.get("A770B_USER_SET_VARS") == "GGML_VK_DISABLE_COOPMAT"

    proj = tmp_path / "proj"
    (proj / "harness").mkdir(parents=True)
    (proj / "config").mkdir(parents=True)
    shutil.copy2(os.path.join(PROJECT, "harness", "env.sh"), proj / "harness" / "env.sh")

    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    data = tmp_path / "data"
    home.mkdir()
    xdg.mkdir()
    data.mkdir()

    outer_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg),
        "A770B_PROJECT": str(proj),
        "A770B_DATA": str(data),
        "A770B_CARD": "",
        "A770B_PROFILES_FILE": "",
        "A770B_DEFER_DATA_DIRS": "1",
        "GGML_VK_DISABLE_COOPMAT": "0",
    }
    qualify_lib_py = os.path.join(PROJECT, "harness", "qualify_lib.py")
    outer_cmd = (
        "set -euo pipefail\n"
        '. "$A770B_PROJECT/harness/env.sh"\n'
        f"{shlex.quote(sys.executable)} {shlex.quote(qualify_lib_py)} forward-env\n"
    )
    outer = subprocess.run(["bash", "-c", outer_cmd], env=outer_env, capture_output=True, check=False)
    assert outer.returncode == 0, outer.stderr.decode("utf-8", errors="replace")

    forwarded = {}
    for entry in outer.stdout.split(b"\0"):
        if not entry:
            continue
        key, val = entry.decode("utf-8").split("=", 1)
        forwarded[key] = val

    assert forwarded.get("A770B_USER_SET_VARS") == "GGML_VK_DISABLE_COOPMAT"
    assert forwarded.get("GGML_VK_DISABLE_COOPMAT") == "0"

    child = subprocess.run(
        [
            "bash",
            "-c",
            'set -euo pipefail\n. "$A770B_PROJECT/harness/env.sh"\n'
            'printf "%s|%s\\n" "$A770B_USER_SET_VARS" "$GGML_VK_DISABLE_COOPMAT"\n',
        ],
        env=forwarded,
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "GGML_VK_DISABLE_COOPMAT|0"


def test_token_counts_accepts_older_and_compiled_tokenizers(monkeypatch):
    """In-process counts clear truncation and padding, and compile when encode lives on compile()."""
    import types

    class Ids:
        def __init__(self, n):
            self.ids = list(range(n))

    class Older:
        def __init__(self):
            self.cleared_truncation = False
            self.cleared_padding = False

        def no_truncation(self):
            self.cleared_truncation = True

        def no_padding(self):
            self.cleared_padding = True

        def encode(self, text, add_special_tokens=False):
            assert self.cleared_truncation and self.cleared_padding
            assert add_special_tokens is False
            return Ids(len(text))

    class Compiled:
        def encode(self, text, add_special_tokens=False):
            assert add_special_tokens is False
            return Ids(len(text) + 1)

    class Newer:
        def __init__(self):
            self.truncation = "saved"
            self.padding = "saved"
            self.compiled = Compiled()

        def compile(self):
            assert self.truncation is None and self.padding is None
            return self.compiled

    def install(factory):
        module = types.ModuleType("tokenizers")

        class Tokenizer:
            @staticmethod
            def from_file(path):
                assert path == "tok.json"
                return factory()

        module.Tokenizer = Tokenizer
        monkeypatch.setitem(sys.modules, "tokenizers", module)

    install(Older)
    assert ql._token_counts("tok.json", ["ab", "c"]) == [2, 1]
    install(Newer)
    assert ql._token_counts("tok.json", ["ab"]) == [3]


def test_token_counts_child_script_prepares_tokenizers_1(monkeypatch):
    """The uv child uses the same truncation, padding and compile checks as the in-process path."""
    seen = {}

    def run(argv, input=None, **_kw):
        seen["argv"] = argv
        seen["script"] = argv[-1]
        return subprocess.CompletedProcess(argv, 0, stdout="[4]", stderr="")

    monkeypatch.setitem(sys.modules, "tokenizers", None)
    monkeypatch.setattr(ql.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    monkeypatch.setattr(ql.subprocess, "run", run)
    monkeypatch.delenv("A770B_QUALIFY_TOKENIZERS_CHILD", raising=False)
    assert ql._token_counts("tok.json", ["abcd"]) == [4]
    script = seen["script"]
    assert "if hasattr(loaded, 'no_truncation'): loaded.no_truncation()" in script
    assert "else: loaded.truncation = None" in script
    assert "if hasattr(loaded, 'no_padding'): loaded.no_padding()" in script
    assert "else: loaded.padding = None" in script
    assert "if hasattr(loaded, 'compile') and not hasattr(loaded, 'encode'): loaded = loaded.compile()" in script
    assert seen["argv"][:4] == ["uv", "run", "--with", "tokenizers"]


def _all_pass_collected(stats=None):
    return {
        "load_ok": True,
        "vram_after_load": 4.0,
        "vram_cap": 15.3,
        "smoke": {"tool": True},
        "window_resets": 0,
        "depth_pass": True,
        "suite": {
            "completed": True,
            "instrument": "SUITE-1@1",
            "stages": [
                {
                    "id": "s1-frontend",
                    "working": True,
                    "wall_s": 10,
                    "counts_toward_pass": True,
                    "compaction_lines": 0,
                    "requests": 4,
                    "conformance_exit": 0,
                }
            ],
            "references": {"attempts": 1, "passed": 1},
        },
        "hooks": {"pre_started": False},
        "card_free": {"containers": 0, "vram_gib": 0.4, "idle_gib": 0.4},
        "statistics": stats if stats is not None else _stats(),
    }


def _write_pass_receipt(job, engine="llama.cpp"):
    receipt = pc.receipt(engine, {key: True for key in pc.TABLE[engine]["confirm"]})
    pc.write_receipt(str(job / "evidence" / "profiling-start.json"), receipt)


def test_dynamic_verdict_pass_and_needs_review(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "100")
    plan = ql.build_plan(_gguf_args(["--ctx", "32768"]))
    (tmp_path / "pass-job").mkdir()
    job = _job(tmp_path / "pass-job", plan)
    _write_pass_receipt(job, "llama.cpp")
    (job / "evidence" / "collected.json").write_text(json.dumps(_all_pass_collected()))
    result = ql.summarise(str(job))
    post = next(item for item in result["checks"] if item["name"] == "post-hook-ok")
    assert post["result"] == "skipped"
    assert post["reason"] == "not-run"
    assert result["verdict"] == "pass", result["checks"]
    report = (job / "report.md").read_text()
    assert report.splitlines()[0] == "verdict: pass"
    assert "Merging is a deliberate act. This runner does not add the profile." in report

    # Flagged omissions stay needs-review.
    for idx, flag in enumerate(("--fit-only", "--no-suite", "--skip-window")):
        p = ql.build_plan(_gguf_args(["--ctx", "32768", flag]))
        (tmp_path / f"flag-{idx}").mkdir()
        j = _job(tmp_path / f"flag-{idx}", p)
        _write_pass_receipt(j, "llama.cpp")
        (j / "evidence" / "collected.json").write_text(json.dumps(_all_pass_collected()))
        assert ql.summarise(str(j))["verdict"] == "needs-review"

    # Missing statistic stays needs-review.
    incomplete_stats = _stats()
    incomplete_stats["useful_ctx"] = "unknown"
    (tmp_path / "miss").mkdir()
    j_miss = _job(tmp_path / "miss", plan)
    _write_pass_receipt(j_miss, "llama.cpp")
    (j_miss / "evidence" / "collected.json").write_text(json.dumps(_all_pass_collected(incomplete_stats)))
    assert ql.summarise(str(j_miss))["verdict"] == "needs-review"

    # Any failing check stays needs-review.
    bad = _all_pass_collected()
    bad["smoke"] = {"tool": False}
    (tmp_path / "fail").mkdir()
    j_fail = _job(tmp_path / "fail", plan)
    _write_pass_receipt(j_fail, "llama.cpp")
    (j_fail / "evidence" / "collected.json").write_text(json.dumps(bad))
    assert ql.summarise(str(j_fail))["verdict"] == "needs-review"


def test_candidate_manifest_plan_validation_and_ephemeral_doc(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "100")
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setenv("A770B_MODELS", str(models))
    tok_dir = tmp_path / "hf-tok"
    tok_dir.mkdir()
    (tok_dir / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}))
    (models / "demo.strata.json").write_text(json.dumps({"eval_tokenizer": str(tok_dir), "args": []}))
    demo_hf = models / "demo-hf"
    demo_hf.mkdir()
    (demo_hf / "config.json").write_text(json.dumps({"quantization_config": {"quant_method": "gptq"}}))

    cand_path = tmp_path / "cand.json"
    cand_doc = {
        "name": "demo-cand",
        "engine": "strata",
        "model": "demo.strata.json",
        "ctx": 32768,
        "extra": "",
        "eval_tokenizer": str(tok_dir),
        "params_b": {"total": 35, "active": 3},
        "quant": "IQ3_S",
        "family": "demo",
        "capability": {"mmlu": 70.0},
    }
    cand_path.write_text(json.dumps(cand_doc))
    plan = ql.build_plan(["--candidate", str(cand_path)])
    assert plan["engine"] == "strata"
    assert plan["profile"] == "demo-cand"
    assert plan["profiles_file"] is None
    assert plan["candidate_file"] == str(cand_path)
    assert plan["tokenizer"] == str(tok_dir)
    assert plan["extra"] == []
    ephem = plan["ephemeral_profiles_doc"]
    assert ephem["schema"] == 1
    row = ephem["profiles"]["demo-cand"]
    assert row["instrument"] == "seat: candidate"
    assert row["kv"] == "int8"
    assert "flash_attention" not in row
    assert "eval_tokenizer" not in row

    ephem_file = tmp_path / "ephem.json"
    ephem_file.write_text(json.dumps(ephem))
    ql._check_profiles_file(str(ephem_file))

    # Candidate extra list normalization and inline JSON quoting on vLLM.
    inline_json = '{"quantization_config":{"quant_method":"gptq"}}'
    v_cand = tmp_path / "v-cand.json"
    v_cand.write_text(json.dumps({
        "name": "vllm-cand",
        "engine": "vllm",
        "model": "demo-hf",
        "ctx": 32768,
        "kv": "bf16",
        "tool_parser": "hermes",
        "extra": ["--max-num-seqs", "2", "--hf-overrides", inline_json],
        "eval_tokenizer": str(tok_dir),
    }))
    v_plan = ql.build_plan(["--candidate", str(v_cand)])
    assert v_plan["extra"] == ["--max-num-seqs", "2", "--hf-overrides", inline_json]
    assert v_plan["ephemeral_profiles_doc"]["profiles"]["vllm-cand"]["extra"] == (
        f"--max-num-seqs 2 --hf-overrides {inline_json}"
    )
    assert v_plan["ephemeral_profiles_doc"]["profiles"]["vllm-cand"]["quant"] == "gptq"

    # Unquoted inline JSON in string extra keeps inner quotes.
    v_str_cand = tmp_path / "v-str-cand.json"
    v_str_cand.write_text(json.dumps({
        "name": "vllm-str-cand",
        "engine": "vllm",
        "model": "demo-hf",
        "ctx": 32768,
        "kv": "bf16",
        "tool_parser": "hermes",
        "extra": f"--hf-overrides {inline_json}",
        "eval_tokenizer": str(tok_dir),
    }))
    v_str_plan = ql.build_plan(["--candidate", str(v_str_cand)])
    assert v_str_plan["extra"] == ["--hf-overrides", inline_json]

    # Refuse whitespace inside list items.
    ws_cand = dict(cand_doc)
    ws_cand["engine"] = "vllm"
    ws_cand["model"] = "demo-hf"
    ws_cand["kv"] = "bf16"
    ws_cand["tool_parser"] = "hermes"
    ws_cand["extra"] = ["--max-num-seqs 2"]
    ws_path = tmp_path / "ws-cand.json"
    ws_path.write_text(json.dumps(ws_cand))
    with pytest.raises(ql.QualifyError, match="whitespace"):
        ql.build_plan(["--candidate", str(ws_path)])

    # Matching CLI flags succeed; conflicting flags fail.
    ql.build_plan(["--candidate", str(cand_path), "--engine", "strata", "--ctx", "32768"])
    with pytest.raises(ql.QualifyError):
        ql.build_plan(["--candidate", str(cand_path), "--ctx", "65536"])
    with pytest.raises(ql.QualifyError):
        ql.build_plan(["--candidate", str(cand_path), "--profiles-file", str(ephem_file)])

    # Symlink refusal.
    link_path = tmp_path / "link.json"
    link_path.symlink_to(cand_path)
    with pytest.raises(ql.QualifyError, match="symlink"):
        ql.build_plan(["--candidate", str(link_path)])

    # Reject unknown / pre-measured keys.
    for bad_key in ("vram_gib_after_load", "timeout_s", "useful_ctx", "speed", "suite", "evidence", "bogus"):
        bad = dict(cand_doc)
        bad[bad_key] = 1
        bad_path = tmp_path / f"bad-{bad_key}.json"
        bad_path.write_text(json.dumps(bad))
        with pytest.raises(ql.QualifyError, match="unknown candidate key"):
            ql.build_plan(["--candidate", str(bad_path)])

    # Reject invalid candidate name, output_tokens, and Strata extra.
    bad_name = dict(cand_doc, name="Bad_Name!")
    bn_path = tmp_path / "bad-name.json"
    bn_path.write_text(json.dumps(bad_name))
    with pytest.raises(ql.QualifyError, match="invalid candidate name"):
        ql.build_plan(["--candidate", str(bn_path)])

    bad_ot = dict(cand_doc, output_tokens="oops")
    bo_path = tmp_path / "bad-ot.json"
    bo_path.write_text(json.dumps(bad_ot))
    with pytest.raises(ql.QualifyError, match="output_tokens"):
        ql.build_plan(["--candidate", str(bo_path)])

    bad_strata_extra = dict(cand_doc, extra=["--temp", "0.2"])
    be_path = tmp_path / "bad-extra.json"
    be_path.write_text(json.dumps(bad_strata_extra))
    with pytest.raises(ql.QualifyError, match="profile validation"):
        ql.build_plan(["--candidate", str(be_path)])

    # Reject Strata pack stub tokenizer.
    stub_dir = tmp_path / "stub-tok"
    stub_dir.mkdir()
    (stub_dir / "tokenizer.json").write_text(json.dumps({"model": "gpt2"}))
    stub_cand = dict(cand_doc)
    stub_cand["eval_tokenizer"] = str(stub_dir)
    stub_path = tmp_path / "stub-cand.json"
    stub_path.write_text(json.dumps(stub_cand))
    with pytest.raises(ql.QualifyError, match="stub"):
        ql.build_plan(["--candidate", str(stub_path)])


def test_direct_non_gguf_cli_and_missing_row_refusal(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "100")
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setenv("A770B_MODELS", str(models))
    tok_dir = tmp_path / "hf-tok"
    tok_dir.mkdir()
    (tok_dir / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}))

    cfg = models / "sample.strata.json"
    cfg.write_text(json.dumps({"eval_tokenizer": str(tok_dir), "args": ["--kv-type q8_0"]}))
    s_plan = ql.build_plan(["--engine", "strata", "--model", "sample.strata.json", "--ctx", "32768"])
    assert s_plan["profile"] == "sample-strata-json"
    assert s_plan["kv"] == "q8_0"
    assert s_plan["ephemeral_profiles_doc"]["profiles"]["sample-strata-json"]["engine"] == "strata"

    hf = models / "demo-hf"
    hf.mkdir()
    (hf / "config.json").write_text("{}\n")
    (hf / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}))
    # Direct vLLM / SGLang --ctx is refused with NO_ROW mentioning --candidate.
    with pytest.raises(ql.QualifyError, match="--candidate"):
        ql.build_plan(["--engine", "vllm", "--model", "demo-hf", "--ctx", "32768"])
    with pytest.raises(ql.QualifyError, match="no kit path"):
        ql.build_plan(["--engine", "sglang", "--model", "missing-row"])


def test_candidate_r2_guards_quant_parsers_roots_card_and_thinking(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "100")
    models = tmp_path / "models"
    models.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("A770B_MODELS", str(models))
    tok_dir = tmp_path / "hf-tok"
    tok_dir.mkdir()
    (tok_dir / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}))

    no_quant_dir = models / "no-quant-hf"
    no_quant_dir.mkdir()
    (no_quant_dir / "config.json").write_text("{}\n")

    def _write_cand(name, doc):
        p = tmp_path / f"{name}.json"
        p.write_text(json.dumps(doc))
        return str(p)

    # Missing quant refused (never fake Q4_K_M).
    base_vllm = {
        "engine": "vllm",
        "model": "no-quant-hf",
        "ctx": 32768,
        "kv": "bf16",
        "tool_parser": "hermes",
        "eval_tokenizer": str(tok_dir),
    }
    with pytest.raises(ql.QualifyError, match="requires quant"):
        ql.build_plan(["--candidate", _write_cand("nq", base_vllm)])

    # Missing tool_parser, kv, reasoning_parser on sglang, and vLLM reasoning=off with reasoning_parser.
    with_quant = dict(base_vllm, quant="BF16")
    with pytest.raises(ql.QualifyError, match="tool_parser"):
        ql.build_plan(["--candidate", _write_cand("ntp", {k: v for k, v in with_quant.items() if k != "tool_parser"})])
    with pytest.raises(ql.QualifyError, match="kv"):
        ql.build_plan(["--candidate", _write_cand("nkv", {k: v for k, v in with_quant.items() if k != "kv"})])
    with pytest.raises(ql.QualifyError, match="reasoning_parser"):
        ql.build_plan(["--candidate", _write_cand("srp", dict(with_quant, engine="sglang"))])
    with pytest.raises(ql.QualifyError, match="reasoning off"):
        ql.build_plan(["--candidate", _write_cand("vrp", dict(with_quant, reasoning="off", reasoning_parser="qwen3"))])

    # Unallowlisted image_options.env rejected by profiles.py check at plan time.
    bad_io = dict(with_quant, image_options={"env": {"UNALLOWLISTED_VAR": "1"}})
    with pytest.raises(ql.QualifyError, match="profile validation"):
        ql.build_plan(["--candidate", _write_cand("bio", bad_io)])

    # CLI --reasoning on merges when candidate omitted reasoning.
    merged = ql.build_plan([
        "--candidate", _write_cand("mr", dict(with_quant, reasoning_parser="qwen3")),
        "--reasoning", "on", "--reasoning-budget", "512",
    ])
    assert merged["reasoning"] == "on"
    assert merged["reasoning_budget"] == "512"
    with pytest.raises(ql.QualifyError, match="--reasoning-budget"):
        ql.build_plan([
            "--candidate", _write_cand("mb", dict(with_quant, reasoning_parser="qwen3")),
            "--reasoning", "on", "--reasoning-budget", "abc",
        ])

    # Outside-root and trailing-slash symlink model refusal.
    out_cfg = outside / "out.strata.json"
    out_cfg.write_text(json.dumps({"eval_tokenizer": str(tok_dir), "args": []}))
    with pytest.raises(ql.QualifyError, match="outside configured model roots"):
        ql.build_plan(["--candidate", _write_cand("out", {"engine": "strata", "model": str(out_cfg), "ctx": 32768})])
    out_dir = outside / "out-hf"
    out_dir.mkdir()
    (out_dir / "config.json").write_text("{}\n")
    link_dir = models / "link-hf"
    link_dir.symlink_to(out_dir)
    with pytest.raises(ql.QualifyError, match="symlink"):
        ql.build_plan(["--candidate", _write_cand("ld", dict(with_quant, model=str(link_dir) + "/"))])

    # Missing A770B_CARD raises instead of defaulting to a770.
    good_cfg = models / "good.strata.json"
    good_cfg.write_text(json.dumps({"eval_tokenizer": str(tok_dir), "args": []}))
    monkeypatch.delenv("A770B_CARD", raising=False)
    with pytest.raises(ql.QualifyError, match="A770B_CARD"):
        ql.build_plan(["--candidate", _write_cand("nc", {"engine": "strata", "model": "good.strata.json", "ctx": 32768})])


def test_export_metadata_preservation_and_conformance_exit(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "100")
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setenv("A770B_MODELS", str(models))
    (models / "meta.strata.json").write_text(json.dumps({"args": []}))
    cand = tmp_path / "meta.json"
    cand.write_text(json.dumps({
        "engine": "strata",
        "model": "meta.strata.json",
        "ctx": 32768,
        "params_b": {"total": 35, "active": 3},
        "source": "example/model",
        "family": "demo",
        "quant": "IQ3_S",
        "task_t1": "pass",
        "fit": {"think": "good"},
        "capability": {"mmlu": 70.0},
    }))
    plan = ql.build_plan(["--candidate", str(cand)])
    (tmp_path / "meta-job").mkdir()
    job = _job(tmp_path / "meta-job", plan)
    collected = _all_pass_collected()
    collected["suite"]["stages"] = [
        {"id": "s1-frontend", "label": "l1", "working": True, "wall_s": 12, "conformance_exit": 0, "counts_toward_pass": True},
        {"id": "s2-backend", "label": "l2", "working": False, "wall_s": 15, "conformance_exit": 1, "counts_toward_pass": True},
        {"id": "s3-data", "label": "l3", "working": True, "wall_s": 9, "counts_toward_pass": True},
    ]
    (job / "evidence" / "collected.json").write_text(json.dumps(collected))
    ql.summarise(str(job))
    out = tmp_path / "exported.json"
    ql.export_job(str(job), str(out), True)
    row = json.loads(out.read_text())
    todo = json.loads(out.with_name(out.name + ".todo.json").read_text())
    assert row["params_b"] == {"total": 35, "active": 3}
    assert row["source"] == "example/model"
    assert row["task_t1"] == "pass"
    assert row["capability"] == {"mmlu": 70.0}
    assert row["fit"]["think"] == "good"
    assert "write" not in row["fit"]
    assert row["fit"]["code"].startswith("SUITE-1: 2/3 stages passed")
    assert "params_b" not in todo["fields"]
    assert "source" not in todo["fields"]
    assert "task_t1" not in todo["fields"]
    assert "fit.think" not in todo["fields"]
    assert "architecture" in todo["fields"]
    by_id = {s["id"]: s for s in row["suite"]["stages"]}
    assert by_id["s1-frontend"]["conformance"] is True
    assert by_id["s2-backend"]["conformance"] is False
    assert by_id["s3-data"]["conformance"] is None

    # _is_filled_meta rejects empty dict/list and nested __TODO__.
    assert not ql._is_filled_meta({})
    assert not ql._is_filled_meta([])
    assert not ql._is_filled_meta({"nested": "__TODO__"})
    assert ql._is_filled_meta({"a": 1})

    # Export with allow_incomplete on sglang without kv/parsers lists them in todo["fields"].
    sg_plan = {
        "engine": "sglang",
        "model": "sg-dir",
        "ctx": 32768,
        "backend": "sglang",
        "kv": None,
        "kv_v": None,
        "extra": [],
        "reasoning": "off",
        "reasoning_budget": None,
        "tokenizer": None,
        "row_fields": {"card": "a770", "mode": "inference", "backend": "sglang", "engine": "sglang"},
        "stages": [],
        "refs_repeat": 1,
        "refs_apply": False,
        "reference_stages": [],
        "absorb_max_s": None,
        "skip_window": False,
        "no_suite": False,
        "fit_only": False,
        "dry_run": False,
        "foreground": False,
        "profiling": {"flags": []},
        "serve_argv": ["serve", "sg-dir"],
        "speed_sizes": [],
        "far_end": 16384,
        "gen": 320,
        "window": {"usable": 16384, "served_ctx": 32768, "output_limit": 16384, "action": "ok"},
        "phases": [],
        "hooks": {},
        "job_id": "sg-job",
        "useful_ctx_rule": "prefill-absorb-v1",
        "reference_ids": [],
        "artifact": "sg-dir",
    }
    (tmp_path / "sg-job").mkdir()
    sg_job = _job(tmp_path / "sg-job", sg_plan)
    sg_res = {"statistics": {}, "suite": None, "verdict": "needs-review"}
    (sg_job / "result.json").write_text(json.dumps(sg_res))
    sg_out = tmp_path / "sg-out.json"
    ql.export_job(str(sg_job), str(sg_out), True)
    sg_todo = json.loads(sg_out.with_name(sg_out.name + ".todo.json").read_text())
    assert "kv" in sg_todo["fields"]
    assert "tool_parser" in sg_todo["fields"]
    assert "reasoning_parser" in sg_todo["fields"]


def test_strata_engine_tested_source_commit_fallback_and_verdict_abort(kit_env, tmp_path, monkeypatch):
    pin_commit = next(iter(ql.AUDITED_PINS))
    pin_ver = ql.AUDITED_PINS[pin_commit]
    ev_pin = {"engine": "strata", "source_commit": pin_commit.upper()}
    assert ql._evidence_matches_engine(ev_pin, {"build": pin_ver, "commit": pin_commit[:12]})
    assert not ql._evidence_matches_engine(ev_pin, {"build": pin_ver, "commit": "000000000000"})
    assert not ql._evidence_matches_engine(
        {"engine": "strata", "build": pin_ver},
        {"build": pin_ver, "commit": pin_commit[:12]},
    )

    # Missing hooks.json -> post-hook-ok is unknown (not skipped).
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "100")
    plan = ql.build_plan(_gguf_args(["--ctx", "32768"]))
    (tmp_path / "no-hooks").mkdir()
    job = _job(tmp_path / "no-hooks", plan)
    _write_pass_receipt(job, "llama.cpp")
    no_hook_data = _all_pass_collected()
    no_hook_data.pop("hooks")
    (job / "evidence" / "collected.json").write_text(json.dumps(no_hook_data))
    res = ql.summarise(str(job))
    post = next(item for item in res["checks"] if item["name"] == "post-hook-ok")
    assert post["result"] == "unknown"
    assert post["reason"] == "no hook record"
    assert res["verdict"] == "needs-review"

    # abort_reason and failed status force needs-review.
    (tmp_path / "aborted").mkdir()
    aborted = _job(tmp_path / "aborted", plan)
    _write_pass_receipt(aborted, "llama.cpp")
    (aborted / "evidence" / "collected.json").write_text(json.dumps(_all_pass_collected()))
    assert ql.summarise(str(aborted), abort_reason="stop-server")["verdict"] == "needs-review"
    ql.status_merge(str(aborted), {"state": "failed"})
    assert ql.summarise(str(aborted))["verdict"] == "needs-review"

    # Non-integer output_tokens rejected cleanly.
    with pytest.raises(ql.QualifyError, match="output_tokens"):
        ql.output_limit(32768, "bad", None)
    with pytest.raises(ql.QualifyError, match="output_tokens"):
        ql.output_limit(32768, None, True)


def test_round3_llamacpp_kv_split_extra_engines_stop_and_list_quotes(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "100")
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setenv("A770B_MODELS", str(models))
    tok_dir = tmp_path / "hf-tok"
    tok_dir.mkdir()
    (tok_dir / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}))

    # B1: minimal llama.cpp candidate defaults kv to q8_0 and passes validation.
    (models / "tiny.gguf").write_bytes(b"GGUF")
    lc_cand = tmp_path / "lc.json"
    lc_cand.write_text(json.dumps({
        "engine": "llama.cpp",
        "model": "tiny.gguf",
        "ctx": 32768,
        "backend": "vulkan",
        "eval_tokenizer": str(tok_dir),
    }))
    lc_plan = ql.build_plan(["--candidate", str(lc_cand)])
    assert lc_plan["kv"] == "q8_0"
    assert lc_plan["ephemeral_profiles_doc"]["profiles"]["tiny-gguf"]["kv"] == "q8_0"

    # B2: all four _split_extra JSON forms.
    assert ql._split_extra('--hf-overrides {"quantization_config":{"quant_method":"gptq"}}') == [
        "--hf-overrides",
        '{"quantization_config":{"quant_method":"gptq"}}',
    ]
    assert ql._split_extra('--hf-overrides={"a":1}') == ['--hf-overrides={"a":1}']
    assert ql._split_extra("--hf-overrides='{\"a\":1}'") == ['--hf-overrides={"a":1}']
    assert ql._split_extra("'{\"a\":1}'") == ['{"a":1}']

    # B3: invalid or wrong-engine engine_tested.recipe rejected via engines.json at plan time.
    bad_recipe = tmp_path / "bad-recipe.json"
    bad_recipe.write_text(json.dumps({
        "engine": "llama.cpp",
        "model": "tiny.gguf",
        "ctx": 32768,
        "backend": "vulkan",
        "eval_tokenizer": str(tok_dir),
        "engine_tested": {"recipe": "nonexistent-recipe"},
    }))
    with pytest.raises(ql.QualifyError, match="profile validation"):
        ql.build_plan(["--candidate", str(bad_recipe)])

    # N1: STOP_REQUESTED forces needs-review even when all checks pass.
    plan = ql.build_plan(_gguf_args(["--ctx", "32768"]))
    (tmp_path / "stop-req").mkdir()
    stopped = _job(tmp_path / "stop-req", plan)
    _write_pass_receipt(stopped, "llama.cpp")
    (stopped / "evidence" / "collected.json").write_text(json.dumps(_all_pass_collected()))
    (stopped / "STOP_REQUESTED").write_text("")
    assert ql.summarise(str(stopped))["verdict"] == "needs-review"

    # N3: unbalanced quotes inside candidate list extra items rejected at plan time.
    for idx, bad_item in enumerate(("it's", '{"a":"unclosed}')):
        bad_quote = tmp_path / f"bad-quote-{idx}.json"
        bad_quote.write_text(json.dumps({
            "engine": "llama.cpp",
            "model": "tiny.gguf",
            "ctx": 32768,
            "backend": "vulkan",
            "eval_tokenizer": str(tok_dir),
            "extra": ["--override", bad_item],
        }))
        with pytest.raises(ql.QualifyError, match="could not parse"):
            ql.build_plan(["--candidate", str(bad_quote)])


def test_reuse_server_plan_order(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "100")

    # 1. Registry profile reuses server (suite before stop-server).
    reg_file = ql._registry_files(None)[0]
    reg_doc = json.loads(open(reg_file, encoding="utf-8").read())
    prof_name, prof_row = next(iter(reg_doc["profiles"].items()))
    reg_plan = ql.build_plan(["--engine", prof_row["engine"], "--model", prof_name])
    assert reg_plan["reuse_server"] is True
    assert reg_plan["phases"].index("suite") < reg_plan["phases"].index("stop-server")

    # 2. --profiles-file reuses server.
    ext_reg = tmp_path / "ext-profiles.json"
    ext_reg.write_text(json.dumps(reg_doc))
    pf_plan = ql.build_plan([
        "--engine", prof_row["engine"],
        "--model", prof_name,
        "--profiles-file", str(ext_reg),
    ])
    assert pf_plan["reuse_server"] is True
    assert pf_plan["phases"].index("suite") < pf_plan["phases"].index("stop-server")

    # 3. Candidate manifest (llama.cpp) reuses server.
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setenv("A770B_MODELS", str(models))
    tok_dir = tmp_path / "hf-tok"
    tok_dir.mkdir()
    (tok_dir / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}))
    (models / "cand.gguf").write_bytes(b"GGUF")
    lc_cand = tmp_path / "lc-cand.json"
    lc_cand.write_text(json.dumps({
        "engine": "llama.cpp",
        "model": "cand.gguf",
        "ctx": 32768,
        "backend": "vulkan",
        "eval_tokenizer": str(tok_dir),
    }))
    cand_plan = ql.build_plan(["--candidate", str(lc_cand)])
    assert cand_plan["gguf"] is False
    assert cand_plan["reuse_server"] is True
    assert cand_plan["phases"].index("suite") < cand_plan["phases"].index("stop-server")

    # 4. Direct .strata.json config reuses server.
    strata_cfg = models / "demo.strata.json"
    strata_cfg.write_text(json.dumps({"model": "demo", "eval_tokenizer": str(tok_dir), "args": ["--kv", "int8"]}))
    strata_plan = ql.build_plan(["--engine", "strata", "--model", "demo.strata.json", "--ctx", "32768"])
    assert strata_plan["reuse_server"] is True
    assert strata_plan["phases"].index("suite") < strata_plan["phases"].index("stop-server")

    # 5. Bare GGUF stops before suite.
    bare_plan = ql.build_plan(_gguf_args(["--ctx", "32768"]))
    assert bare_plan["gguf"] is True
    assert bare_plan["reuse_server"] is False
    assert bare_plan["phases"].index("stop-server") < bare_plan["phases"].index("suite")

    # 6. --fit-only and --no-suite disable reuse and omit suite.
    for flag in ("--fit-only", "--no-suite"):
        bare_skip = ql.build_plan(_gguf_args(["--ctx", "32768", flag]))
        assert bare_skip["reuse_server"] is False
        assert "suite" not in bare_skip["phases"]
        cand_skip = ql.build_plan(["--candidate", str(lc_cand), flag])
        assert cand_skip["reuse_server"] is False
        assert "suite" not in cand_skip["phases"]


def test_status_human_formatting_and_symlink_safety(tmp_path, monkeypatch):
    data = tmp_path / "data"
    logs = data / "logs"
    logs.mkdir(parents=True)
    monkeypatch.setenv("A770B_DATA", str(data))

    job = data / "qualify" / "20261226T120000Z-strata-demo"
    (job / "phases").mkdir(parents=True)
    (job / "evidence").mkdir(parents=True)
    phases = ["preflight", "serve", "memory", "suite", "stop-server", "summarise"]
    (job / "plan.json").write_text(json.dumps({
        "engine": "strata",
        "model": "demo.strata.json",
        "ctx": 122880,
        "profile": "demo-profile",
        "phases": phases,
        "stages": ["s1", "s2", "s3"],
    }))
    (job / "job.json").write_text(json.dumps({"job_id": job.name}))
    now_s = int(time.time())
    started_s = now_s - 2143  # 35m43s
    (job / "stage-start").write_text(str(now_s - 42) + "\n")
    (job / "phases" / "suite-pass-1.log").write_text(
        "stage s1: working=false outcome=fail\n"
        "stage s1: working=true outcome=pass\n"
        "stage s2: working=false outcome=fail\n"
    )
    (job / "evidence" / "serve.json").write_text(json.dumps({
        "vram_after_load": 22.47,
        "vram_cap": 28.8,
    }))
    strata_run = logs / "strata-abc"
    strata_run.mkdir()
    strata_log = strata_run / "engine.log"
    strata_log.write_text("started\n")
    (logs / "strata-instance.json").write_text(json.dumps({"run": str(strata_run)}))

    (job / "status.json").write_text(json.dumps({
        "state": "running",
        "phase": "suite",
        "pid": os.getpid(),
        "pid_starttime": ql.proc_starttime(os.getpid()),
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_s)),
        "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_s)),
        "trips": [],
    }))

    text = ql.status_human(str(job))
    assert f"job: {job.name} (running)" in text
    assert "target: strata · demo.strata.json · ctx 122880 · profile demo-profile" in text
    assert "phase: suite (4/6) · elapsed " in text
    assert "suite: 2/3 stages completed (1 passed) · suite elapsed " in text
    assert f"engine log: {strata_log}" in text
    assert "memory: VRAM 22.47/28.80 GiB · MemAvailable " in text
    assert "trips: none" in text

    # B3: stale serve-evidence.path is ignored while strata-instance.json is absent.
    (logs / "strata-instance.json").unlink()
    stale_run = logs / "strata-old"
    stale_run.mkdir()
    stale_ev = stale_run / "evidence.json"
    stale_ev.write_text(json.dumps({"log_dir": str(stale_run)}))
    old_ts = started_s - 600
    os.utime(stale_ev, (old_ts, old_ts))
    (logs / "serve-evidence.path").write_text(str(stale_ev) + "\n")
    (job / "phases" / "serve.log").write_text("serve log\n")
    stale_text = ql.status_human(str(job))
    assert str(stale_run) not in stale_text
    assert f"engine log: {job / 'phases' / 'serve.log'}" in stale_text

    # N2: --stages ref counts all matching reference exercises; unknown omits denominator.
    (job / "plan.json").write_text(json.dumps({
        "engine": "strata",
        "model": "demo.strata.json",
        "ctx": 122880,
        "phases": phases,
        "stages": ["ref"],
    }))
    ref_text = ql.status_human(str(job))
    assert "suite: 2/3 stages completed (1 passed)" in ref_text
    (job / "plan.json").write_text(json.dumps({
        "engine": "strata",
        "model": "demo.strata.json",
        "ctx": 122880,
        "phases": phases,
        "stages": ["no-such-stage"],
    }))
    unk_text = ql.status_human(str(job))
    assert "suite: 2 stages completed (1 passed)" in unk_text
    assert "suite: 2/" not in unk_text

    # Symlink refusal on plan.json, suite-pass-1.log, and strata-instance.json.
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({
        "engine": "secret-engine",
        "model": "secret-model",
        "ctx": 99999,
        "phases": ["suite"],
        "run": "/tmp/secret-strata-run",
    }))
    (job / "plan.json").unlink()
    (job / "plan.json").symlink_to(secret)
    (job / "phases" / "suite-pass-1.log").unlink()
    (job / "phases" / "suite-pass-1.log").symlink_to(secret)
    (logs / "strata-instance.json").symlink_to(secret)
    safe_text = ql.status_human(str(job))
    assert "secret-engine" not in safe_text
    assert "secret-model" not in safe_text
    assert "/tmp/secret-strata-run" not in safe_text

    # B1: FIFO at plan.json and suite-pass-1.log does not hang.
    (job / "plan.json").unlink()
    os.mkfifo(job / "plan.json")
    (job / "phases" / "suite-pass-1.log").unlink()
    os.mkfifo(job / "phases" / "suite-pass-1.log")
    fifo_text = ql.status_human(str(job))
    assert f"job: {job.name} (running)" in fifo_text

    # B2: symlinked and FIFO status.json refuse cleanly without leaking or hanging.
    secret_status = tmp_path / "secret-status.json"
    secret_status.write_text(json.dumps({
        "state": "finished",
        "phase": "secret-phase",
        "reason": "secret-reason",
    }))
    sym_job = data / "qualify" / "20261226T110000Z-sym-status"
    sym_job.mkdir(parents=True)
    (sym_job / "status.json").symlink_to(secret_status)
    sym_text = ql.status_human(str(sym_job))
    assert f"job: {sym_job.name} (unknown, reason: unreadable status.json)" in sym_text
    assert "secret-phase" not in sym_text
    assert "secret-reason" not in sym_text

    fifo_job = data / "qualify" / "20261226T110001Z-fifo-status"
    fifo_job.mkdir(parents=True)
    os.mkfifo(fifo_job / "status.json")
    fifo_status_text = ql.status_human(str(fifo_job))
    assert f"job: {fifo_job.name} (unknown, reason: unreadable status.json)" in fifo_status_text

    # Finished job: byte-identical status.json, suite.json fallback,
    # truncated trip, and strata_floor_stop.
    done = data / "qualify" / "20261226T100000Z-llama-done"
    (done / "phases").mkdir(parents=True)
    (done / "evidence").mkdir(parents=True)
    (done / "plan.json").write_text(json.dumps({
        "engine": "llama.cpp",
        "model": "demo.gguf",
        "ctx": 32768,
        "phases": ["preflight", "serve", "suite", "stop-server"],
        "stages": [],
    }))
    (done / "evidence" / "suite.json").write_text(json.dumps({
        "stages": [{"id": "s1", "working": True}, {"id": "s2", "working": False}],
    }))
    long_line = "x" * 200
    status_bytes = (json.dumps({
        "state": "finished",
        "phase": "stop-server",
        "started": "2026-12-26T10:00:00Z",
        "updated": "2026-12-26T11:02:15Z",
        "trips": [{"rule": "repeat-prose", "line": long_line}],
    }, indent=2) + "\n").encode("utf-8")
    (done / "status.json").write_bytes(status_bytes)
    mtime_before = (done / "status.json").stat().st_mtime_ns
    done_text = ql.status_human(str(done))
    assert (done / "status.json").read_bytes() == status_bytes
    assert (done / "status.json").stat().st_mtime_ns == mtime_before
    assert "job: " + done.name + " (finished)" in done_text
    assert "phase: stop-server (4/4) · elapsed 1h02m15s" in done_text
    assert "suite: 2/7 stages completed (1 passed)" in done_text
    assert f"trips: 1 (repeat-prose: {'x' * 120})" in done_text
    assert "x" * 121 not in done_text

    (done / "strata-floor.json").write_text('{"reason":"floor"}\n')
    floor_text = ql.status_human(str(done))
    assert "trips: strata_floor_stop" in floor_text


def test_export_job_writes_todo_md_with_q4s_page_cache_and_refuses_symlink(kit_env, tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    row = _min_row("strata")
    row.pop("flash_attention", None)
    row["model"] = "sample.strata.json"
    row["engine_tested"] = {"recipe": "strata", "build": "v0.2.38", "commit": "000000000"}
    profiles_file = tmp_path / "strata-profiles.json"
    profiles_file.write_text(json.dumps(_wrap(row, "sample-strata")))
    plan = ql.build_plan([
        "--engine", "strata",
        "--model", "sample-strata",
        "--profiles-file", str(profiles_file),
        "--tokenizer", "/tmp/tokenizer-dir",
    ])
    job = tmp_path / "strata-job"
    job.mkdir(mode=0o700)
    (job / "evidence").mkdir()
    ql.init_job(str(job), plan, "setsid")
    stats = _stats()
    stats["ram_gb_extra"] = 0.0
    collected = _measured_collected(stats)
    collected["ram_gb_extra"] = 0.0
    (job / "evidence" / "collected.json").write_text(json.dumps(collected))
    page_cache_bytes = round(23.5 * (1024 ** 3))
    (job / "evidence" / "engine-evidence.json").write_text(json.dumps({
        "engine": "strata",
        "source_commit": "91eb3c22e7e3986030e2304a5d6c77d7672c3494",
        "observed_pinned_host_memory": {
            "value_bytes": 0,
            "source": "/tmp/engine.log",
            "other_pinned_lines": [
                {
                    "kind": "q4s_page_cache",
                    "value_bytes": page_cache_bytes,
                    "reported_text": "Q4S experts mapped from file (23.5 GiB, OS page cache)",
                    "included_in_value_bytes": False,
                },
            ],
        },
    }))
    ql.summarise(str(job))

    out_dir = tmp_path / "export-out"
    out_dir.mkdir()
    out = out_dir / "row.json"
    written_out, written_todo = ql.export_job(str(job), str(out), False)
    assert written_out == str(out)
    assert written_todo == str(out) + ".todo.json"

    todo_md = out_dir / "row.json.todo.md"
    assert todo_md.is_file()
    assert (todo_md.stat().st_mode & 0o777) == 0o600
    text = todo_md.read_text(encoding="utf-8")
    assert "# Post-qualification checklist" in text
    assert "0.00 GiB pinned host buffers" in text
    assert "Q4S OS page cache: 23.50 GiB" in text
    assert "0.0 GiB pinned does NOT mean 0 GiB host RAM" in text
    todo_doc = json.loads((out_dir / "row.json.todo.json").read_text(encoding="utf-8"))
    assert todo_doc["fields"]
    for field in todo_doc["fields"]:
        assert f"`{field}`" in text
    assert todo_doc.get("warnings")
    for warning in todo_doc["warnings"]:
        assert warning in text
    assert "Option 1: Promote and serve" in text
    assert "Option 2: Promote and shelve weights" in text
    assert "Option 3: Shelve without promoting" in text
    assert "local-build.sh swap out sample --yes" in text
    assert "local-build.sh swap out sample-prepared --yes" in text
    assert "default directory names for `sample`" in text
    assert "model-swap.sh" not in text
    assert "strata-prep" in text
    assert "skill-sync script if using installed skill copies" in text
    assert "bash sync_local_build.sh" not in text

    # Refuses a symlinked .todo.md target without writing row.json or .todo.json.
    sym_out = out_dir / "sym-row.json"
    sym_target = tmp_path / "do-not-touch.md"
    sym_target.write_text("keep", encoding="utf-8")
    (out_dir / "sym-row.json.todo.md").symlink_to(sym_target)
    with pytest.raises(ql.QualifyError, match="symlink"):
        ql.export_job(str(job), str(sym_out), False)
    assert sym_target.read_text(encoding="utf-8") == "keep"
    assert not sym_out.exists()
    assert not (out_dir / "sym-row.json.todo.json").exists()
