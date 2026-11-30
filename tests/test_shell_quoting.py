#!/usr/bin/env python3
"""Values from a registry or cards file reach the shell literally, or the file is refused.

Each test sources harness/env.sh itself, with a temporary registry or cards file whose fields hold shell syntax.
A payload that ran would create the file `marker` in the test's own directory, which is the shell's working directory.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENV_SH = ROOT / "harness" / "env.sh"
REGISTRY = ROOT / "config" / "registry" / "b70.inference.json"
ROW = "qwen38-27b-exl3-4bpw-vllm"
PREFIX = "A770B_QWEN38_27B_EXL3_4BPW_VLLM_"

PAYLOADS = {
    "substitution": "x$(touch marker)",
    "backticks": "x`touch marker`",
    "double-quote": 'x"$(touch marker)"; touch marker; "',
    "closing-brace": 'x}"; touch marker; : "${y:=',
    "single-quote": "x'; $(touch marker) '",
    "newline": "x\n$(touch marker)\n",
    "parameter": "x$HOME ${PATH} $",
    "backslash": 'x\\" \\$ \\\\ $(touch marker)',
}

CARD_VARS = {
    "vk_device_select": "A770B_VK_DEVICE_SELECT",
    "gpu_match": "A770B_GPU_MATCH",
    "vram_gib": "A770B_CARD_VRAM_TOTAL",
    "oneapi_selector": "A770B_ONEAPI_DEVICE_SELECTOR",
}


def _env(tmp_path: Path, **extra) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("A770B_")}
    env.update(
        HOME=str(tmp_path / "home"),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        UV_CACHE_DIR=str(tmp_path / "uv-cache"),
        A770B_DATA=str(tmp_path / "data"),
        A770B_DEFER_DATA_DIRS="1",
        A770B_CARD="",
    )
    env.update(extra)
    return env


def _source(tmp_path: Path, env: dict, names: list[str], after: str = "") -> tuple[subprocess.CompletedProcess, list]:
    """Source env.sh, run `after`, then return the named variables byte for byte."""
    script = '. "$1" >&2 || exit $?\nshift\n' + after + '\nfor n; do printf "%s\\0" "${!n-}"; done\n'
    run = subprocess.run(
        ["bash", "-c", script, "t", str(ENV_SH), *names], capture_output=True, cwd=tmp_path, env=env, timeout=120
    )
    return run, [v.decode() for v in run.stdout.split(b"\0")[:-1]]


def _registry(tmp_path: Path, **fields) -> Path:
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    row = data["profiles"][ROW]
    row.pop("checkpoint", None)
    row.update(fields)
    data["profiles"] = {ROW: row}
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _cards(tmp_path: Path, **fields) -> Path:
    row = {"role": "builder", "vk_device_select": "1:2!", "gpu_match": "G", "vram_gib": 8, "oneapi_selector": "o"}
    row.update(fields)
    path = tmp_path / "cards.json"
    path.write_text(json.dumps({"schema": 1, "cards": {"tcard": row}}), encoding="utf-8")
    return path


@pytest.mark.parametrize("payload", PAYLOADS.values(), ids=PAYLOADS.keys())
def test_registry_strings_arrive_literally(tmp_path, payload):
    fields = {"model": payload.replace("/", ""), "quant": payload, "extra": payload}
    thinking = {"mode": "off", "budget_message": payload}
    registry = _registry(tmp_path, thinking=thinking, **fields)
    names = [PREFIX + n for n in ("MODEL", "QUANT", "EXTRA", "THINKING_BUDGET_MESSAGE")]
    run, got = _source(tmp_path, _env(tmp_path, A770B_PROFILES_FILE=str(registry)), names)
    assert not (tmp_path / "marker").exists()
    assert run.returncode == 0, run.stderr
    assert got == [fields["model"], payload, payload, payload]


def test_registry_default_keeps_the_precedence(tmp_path):
    value = "x'$(touch marker)"
    registry = _registry(tmp_path, quant=value)
    name = PREFIX + "QUANT"
    base = {"A770B_PROFILES_FILE": str(registry)}
    assert _source(tmp_path, _env(tmp_path, **base), [name])[1] == [value]
    assert _source(tmp_path, _env(tmp_path, **base, **{name: ""}), [name])[1] == [value]
    assert _source(tmp_path, _env(tmp_path, **base, **{name: "caller"}), [name])[1] == ["caller"]
    builder = tmp_path / "config" / "a770-builder" / "builder.env"
    builder.parent.mkdir(parents=True)
    builder.write_text(f"{name}=from-file\n", encoding="utf-8")
    assert _source(tmp_path, _env(tmp_path, **base), [name])[1] == ["from-file"]
    builder.write_text(f"{name}=\n", encoding="utf-8")
    assert _source(tmp_path, _env(tmp_path, **base), [name])[1] == [value]
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize("bad", ["x\0y", "x\ud800y"], ids=["nul", "surrogate"])
@pytest.mark.parametrize("field", ["quant", "extra"])
def test_registry_text_no_variable_can_hold_is_refused(tmp_path, field, bad):
    registry = _registry(tmp_path, **{field: bad})
    run, _ = _source(tmp_path, _env(tmp_path, A770B_PROFILES_FILE=str(registry)), [])
    assert run.returncode == 2
    assert b"is invalid" in run.stderr
    check = subprocess.run(
        ["python3", str(ROOT / "harness" / "profiles.py"), "check", "--file", str(registry)],
        capture_output=True, text=True,
    )
    assert check.returncode == 2
    assert f"{ROW}: {field} holds a NUL character or an unpaired surrogate" in check.stderr


def test_profile_name_with_a_final_newline_is_refused(tmp_path):
    registry = _registry(tmp_path)
    data = json.loads(registry.read_text(encoding="utf-8"))
    data["profiles"] = {ROW + "\n": data["profiles"][ROW]}
    registry.write_text(json.dumps(data), encoding="utf-8")
    check = subprocess.run(
        ["python3", str(ROOT / "harness" / "profiles.py"), "env", "--file", str(registry)],
        capture_output=True, text=True,
    )
    assert check.returncode == 2
    assert check.stdout == ""
    assert "invalid name" in check.stderr


@pytest.mark.parametrize("payload", PAYLOADS.values(), ids=PAYLOADS.keys())
def test_card_values_arrive_literally(tmp_path, payload):
    cards = _cards(tmp_path, **{key: payload for key in CARD_VARS})
    env = _env(tmp_path, A770B_CARDS_FILE=str(cards), A770B_CARD="tcard")
    run, got = _source(tmp_path, env, list(CARD_VARS.values()))
    assert not (tmp_path / "marker").exists()
    assert run.returncode == 0, run.stderr
    assert got == [payload] * len(CARD_VARS)


def test_card_default_keeps_the_precedence(tmp_path):
    cards = _cards(tmp_path, gpu_match="G'$(touch marker)")
    base = {"A770B_CARDS_FILE": str(cards), "A770B_CARD": "tcard"}
    name = "A770B_GPU_MATCH"
    assert _source(tmp_path, _env(tmp_path, **base, A770B_GPU_MATCH=""), [name])[1] == ["G'$(touch marker)"]
    assert _source(tmp_path, _env(tmp_path, **base, A770B_GPU_MATCH="caller"), [name])[1] == ["caller"]
    assert not (tmp_path / "marker").exists()


def test_card_text_no_variable_can_hold_is_refused(tmp_path):
    cards = _cards(tmp_path, gpu_match="G\0H")
    run, _ = _source(tmp_path, _env(tmp_path, A770B_CARDS_FILE=str(cards), A770B_CARD="tcard"), [])
    assert run.returncode == 2
    assert b"tcard.gpu_match holds a NUL character" in run.stderr


def test_exported_multiline_value_survives_a_second_source(tmp_path):
    # The card's values are exported, so a child script sources env.sh with them already in its environment.
    value = "x\ndeclare -x A770B_PLANTED=1; touch marker #"
    cards = _cards(tmp_path, gpu_match=value)
    env = _env(tmp_path, A770B_CARDS_FILE=str(cards), A770B_CARD="tcard")
    again = 'bash -c \'. "$1" >&2 || exit $?; printf "%s\\0" "$A770B_GPU_MATCH"\' t "$A770B_PROJECT/harness/env.sh"'
    run, got = _source(tmp_path, env, [], after=again)
    assert not (tmp_path / "marker").exists()
    assert run.returncode == 0, run.stderr
    assert got == [value]


@pytest.mark.parametrize("ctx", ["a[$(touch marker)]", "", "8192 + 1"])
def test_render_refuses_a_window_that_is_not_a_number(tmp_path, ctx):
    env = _env(tmp_path, T_CTX=ctx)
    run, _ = _source(tmp_path, env, [], after='a770b_render_profile candidate "$T_CTX" "$PWD/out.json" nokey || exit 7')
    assert not (tmp_path / "marker").exists()
    assert run.returncode == 7
    assert b"must be a whole number" in run.stderr
