"""Tests for harness/strata_prep.py and local-build.sh strata-prep dispatch."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))

import strata_managed  # noqa: E402
import strata_prep  # noqa: E402

LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"


def _make_hf_tokenizer(tok_dir: Path) -> None:
    tok_dir.mkdir(parents=True, exist_ok=True)
    (tok_dir / "tokenizer.json").write_text(
        json.dumps({"version": "1.0", "model": {"type": "BPE", "vocab": {"a": 0}}}),
        encoding="utf-8",
    )
    (tok_dir / "tokenizer_config.json").write_text(
        json.dumps({"tokenizer_class": "PreTrainedTokenizerFast"}),
        encoding="utf-8",
    )


def _make_fixture(tmp_path: Path, *, with_root_gen_cfg: bool = True, stub_tools: bool = True):
    models_root = tmp_path / "models"
    raw_dir = models_root / "qwen-raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / "model-q4.strata").write_bytes(b"strata-bytes")
    (raw_dir / "model-PLE-q8.gguf").write_bytes(b"ple-bytes")
    _make_hf_tokenizer(raw_dir / "tokenizer")
    if with_root_gen_cfg:
        (raw_dir / "generation_config.json").write_text(
            json.dumps({"eos_token_id": 2}),
            encoding="utf-8",
        )

    strata_root = tmp_path / "strata-runtime"
    tools_dir = strata_root / "src" / "terminal" / "tools"
    tools_dir.mkdir(parents=True)
    engine_dir = strata_root / "engine"
    engine_dir.mkdir(parents=True)
    engine_bin = engine_dir / "strata"
    engine_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    engine_bin.chmod(0o755)
    engine_sha = hashlib.sha256(engine_bin.read_bytes()).hexdigest()

    log_file = tmp_path / "tool-calls.jsonl"
    if stub_tools:
        for script_name in strata_prep.REQUIRED_TOOLS:
            script = tools_dir / script_name
            script.write_text(
                f"""import json, os, sys
from pathlib import Path
log = Path({str(log_file)!r})
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"script": Path(__file__).name, "argv": sys.argv[1:], "cwd": os.getcwd()}}) + "\\n")
name = Path(__file__).name
args = sys.argv[1:]
if name == "qwen4_strata_to_gguf.py":
    out = Path(args[args.index("--out") + 1])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"main-gguf")
elif name == "iq_pack.py":
    out = Path(args[args.index("--out") + 1])
    tok = out / "tokenizer"
    tok.mkdir(parents=True, exist_ok=True)
    (tok / "vocab.json").write_text("{{}}", encoding="utf-8")
    (tok / "tokenizer.json").write_text(json.dumps({{"model": "gpt2"}}), encoding="utf-8")
elif name == "extract_qwen4_strp.py":
    out = Path(args[args.index("--out") + 1])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"profile-bin")
""",
                encoding="utf-8",
            )

    env = {
        "A770B_MODELS": str(models_root),
        "A770B_MODEL_STORE": "",
        "A770B_STRATA_ROOT": str(strata_root),
        "A770B_STRATA_PYTHON": sys.executable,
        "A770B_STRATA_ENGINE_SHA256": engine_sha,
        "A770B_STRATA_ONEAPI_DEVICE_SELECTOR": "level_zero:1",
        "A770B_ONEAPI_DEVICE_SELECTOR": "level_zero:gpu",
        "A770B_PROJECT": str(ROOT),
    }
    return {
        "models_root": models_root,
        "raw_dir": raw_dir,
        "strata_root": strata_root,
        "tools_dir": tools_dir,
        "engine_bin": engine_bin,
        "engine_sha": engine_sha,
        "log_file": log_file,
        "env": env,
    }


def _apply_env(monkeypatch, env_map: dict[str, str]) -> None:
    for key in (
        "A770B_MODELS",
        "A770B_MODEL_STORE",
        "A770B_STRATA_ROOT",
        "A770B_STRATA_PYTHON",
        "A770B_STRATA_ENGINE_SHA256",
        "A770B_STRATA_ONEAPI_DEVICE_SELECTOR",
        "A770B_ONEAPI_DEVICE_SELECTOR",
        "A770B_CARD",
        "A770B_GPU_MATCH",
        "A770B_PROJECT",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, val in env_map.items():
        monkeypatch.setenv(key, val)


def test_plan_exits_0_and_writes_nothing(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    _apply_env(monkeypatch, fx["env"])
    out_dir = fx["models_root"] / "qwen-out"
    cfg_out = fx["models_root"] / "qwen.strata.json"
    cand_out = tmp_path / "candidate.json"

    rc = strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(out_dir),
        "--config-out", str(cfg_out),
        "--candidate-out", str(cand_out),
        "--plan",
    ])
    captured = capsys.readouterr()
    assert rc == 0
    assert not out_dir.exists()
    assert not cfg_out.exists()
    assert not cand_out.exists()
    assert not fx["log_file"].exists()
    for tool_name in strata_prep.REQUIRED_TOOLS:
        assert tool_name in captured.out
    assert "level_zero:1" in captured.out
    assert "disk estimate:" in captured.out
    assert "generation_config.json" in captured.out


def test_default_without_plan_or_yes_exits_2_and_writes_nothing(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    _apply_env(monkeypatch, fx["env"])
    out_dir = fx["models_root"] / "qwen-raw-prepared"
    cfg_out = fx["models_root"] / "qwen-raw.strata.json"

    rc = strata_prep.main(["--raw-dir", str(fx["raw_dir"])])
    captured = capsys.readouterr()
    assert rc == 2
    assert "strata-prep plan:" in captured.out
    assert "re-run with --yes" in captured.err
    assert not out_dir.exists()
    assert not cfg_out.exists()


def test_yes_runs_tools_in_order_and_writes_validated_outputs(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path, with_root_gen_cfg=True)
    _apply_env(monkeypatch, fx["env"])
    out_dir = fx["models_root"] / "qwen-prepared"
    cfg_out = fx["models_root"] / "qwen.strata.json"
    cand_out = tmp_path / "cand.json"

    rc = strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(out_dir),
        "--config-out", str(cfg_out),
        "--candidate-out", str(cand_out),
        "--ctx", "65536",
        "--kv", "int8",
        "--yes",
    ])
    captured = capsys.readouterr()
    assert rc == 0, captured.err

    calls = [json.loads(line) for line in fx["log_file"].read_text(encoding="utf-8").splitlines()]
    assert [c["script"] for c in calls] == list(strata_prep.REQUIRED_TOOLS)
    assert all(c["cwd"] == str(fx["strata_root"] / "src") for c in calls)

    tok_compat = out_dir / "tokenizer-compat"
    assert (tok_compat / "tokenizer.json").is_file()
    assert (tok_compat / "tokenizer_config.json").is_file()
    assert (tok_compat / "generation_config.json").is_file()

    assert stat.S_IMODE(cfg_out.stat().st_mode) == 0o600
    cfg = json.loads(cfg_out.read_text(encoding="utf-8"))
    assert cfg["tokenizer"] == str(out_dir / "pack" / "tokenizer")
    assert cfg["eval_tokenizer"] == str(fx["raw_dir"] / "tokenizer")
    assert cfg["env"]["ONEAPI_DEVICE_SELECTOR"] == "level_zero:1"
    assert cfg["arch"] == "qwen4exp_q4_lite"
    assert cfg["parallel"] == 1
    assert "--max-context" in cfg["args"]
    assert cfg["args"][cfg["args"].index("--max-context") + 1] == "65536"
    # Validate directly with strata_managed.prepare_config.
    _doc, evidence = strata_managed.prepare_config(cfg_out)
    assert evidence["selector"] == "level_zero:1"
    assert evidence["eval_tokenizer"] == str(fx["raw_dir"] / "tokenizer")

    assert stat.S_IMODE(cand_out.stat().st_mode) == 0o600
    cand = json.loads(cand_out.read_text(encoding="utf-8"))
    assert cand["name"] == "qwen-raw-strata"
    assert cand["engine"] == "strata"
    assert cand["model"] == cfg_out.name
    assert cand["ctx"] == 65536
    assert cand["kv"] == "int8"
    assert cand["eval_tokenizer"] == str(fx["raw_dir"] / "tokenizer")


def test_refuses_symlinks_and_containment_violations(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    _apply_env(monkeypatch, fx["env"])

    # Symlinked raw-dir without and with trailing slash
    link_raw = fx["models_root"] / "raw-link"
    link_raw.symlink_to(fx["raw_dir"])
    for target in (str(link_raw), str(link_raw) + "/"):
        rc = strata_prep.main(["--raw-dir", target, "--plan"])
        assert rc == 2
        assert "symlink" in capsys.readouterr().err

    # Symlinked out-dir with trailing slash
    real_out = fx["models_root"] / "real-out"
    real_out.mkdir()
    link_out = fx["models_root"] / "out-link"
    link_out.symlink_to(real_out)
    rc = strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--out-dir", str(link_out) + "/", "--plan"])
    assert rc == 2
    assert "symlink" in capsys.readouterr().err

    # Out-of-root raw-dir
    outside_raw = tmp_path / "outside-raw"
    outside_raw.mkdir()
    rc = strata_prep.main(["--raw-dir", str(outside_raw), "--plan"])
    assert rc == 2
    assert "configured model root" in capsys.readouterr().err

    # --out-dir inside --raw-dir
    rc = strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--out-dir", str(fx["raw_dir"] / "inside"),
        "--plan",
    ])
    assert rc == 2
    assert "inside --raw-dir" in capsys.readouterr().err

    # --config-out not ending in .strata.json
    rc = strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--config-out", str(fx["models_root"] / "bad.json"),
        "--plan",
    ])
    assert rc == 2
    assert ".strata.json" in capsys.readouterr().err

    # --candidate-out inside PROJECT
    rc = strata_prep.main([
        "--raw-dir", str(fx["raw_dir"]),
        "--candidate-out", str(ROOT / "bad-candidate.json"),
        "--plan",
    ])
    assert rc == 2
    assert "outside A770B_PROJECT" in capsys.readouterr().err


def test_refuses_missing_ambiguous_stub_and_unresolved_selector(tmp_path, monkeypatch, capsys):
    fx = _make_fixture(tmp_path)
    _apply_env(monkeypatch, fx["env"])

    # Ambiguous *.strata
    extra_strata = fx["raw_dir"] / "second.strata"
    extra_strata.write_bytes(b"extra")
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "ambiguous *.strata" in capsys.readouterr().err
    extra_strata.unlink()

    # Ambiguous PLE *.gguf
    extra_ple = fx["raw_dir"] / "second-PLE-q8.gguf"
    extra_ple.write_bytes(b"extra")
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "ambiguous PLE" in capsys.readouterr().err
    extra_ple.unlink()

    # Stub tokenizer
    tok_json = fx["raw_dir"] / "tokenizer" / "tokenizer.json"
    saved_tok = tok_json.read_text(encoding="utf-8")
    tok_json.write_text(json.dumps({"model": "gpt2"}), encoding="utf-8")
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "stub" in capsys.readouterr().err
    tok_json.write_text(saved_tok, encoding="utf-8")

    # Missing tool script
    tool = fx["tools_dir"] / "iq_pack.py"
    saved_tool = tool.read_text(encoding="utf-8")
    tool.unlink()
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 2
    assert "iq_pack.py" in capsys.readouterr().err
    tool.write_text(saved_tool, encoding="utf-8")

    # Unresolved ONEAPI_DEVICE_SELECTOR: allowed in --plan, refused in --yes
    monkeypatch.delenv("A770B_STRATA_ONEAPI_DEVICE_SELECTOR", raising=False)
    monkeypatch.setenv("A770B_ONEAPI_DEVICE_SELECTOR", "level_zero:gpu")
    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--plan"]) == 0
    assert "<set ONEAPI_DEVICE_SELECTOR>" in capsys.readouterr().out

    assert strata_prep.main(["--raw-dir", str(fx["raw_dir"]), "--yes"]) == 2
    assert "A770B_STRATA_ONEAPI_DEVICE_SELECTOR" in capsys.readouterr().err


def test_local_build_sh_dispatches_strata_prep(tmp_path):
    fx = _make_fixture(tmp_path)
    data_dir = tmp_path / "data"
    env = dict(os.environ)
    env.update(fx["env"])
    env["A770B_DATA"] = str(data_dir)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")

    help_proc = subprocess.run(
        ["bash", str(LOCAL_BUILD), "strata-prep", "--help"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "--raw-dir" in help_proc.stdout

    plan_proc = subprocess.run(
        ["bash", str(LOCAL_BUILD), "strata-prep", "--raw-dir", str(fx["raw_dir"]), "--plan"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert plan_proc.returncode == 0, plan_proc.stderr
    assert "strata-prep plan:" in plan_proc.stdout
    assert "level_zero:1" in plan_proc.stdout
    assert not data_dir.exists()
