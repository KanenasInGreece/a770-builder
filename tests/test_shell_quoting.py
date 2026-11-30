#!/usr/bin/env python3
"""Values from a registry or cards file reach the shell literally, or the file is refused.

The quoting tests source harness/env.sh, with a temporary registry or cards file whose fields hold shell syntax.
A payload that ran would create the file `marker` in the test's own directory, which is the shell's working directory.
The later tests drive the serve and ladder scripts with a stand-in serve script, and Compose's own file reader.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import test_ladder_row
import test_reload
from test_reload import live_pid  # noqa: F401  (fixture)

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
    # The card's values are exported, so a child script sources env.sh with them already in its environment. A shell
    # that prints such a value over several lines must not have one of them evaluated alone. bash 5.2 and newer print
    # it quoted on one line, so there this test does not tell the whole-variable save from a line filter; the
    # POSIX-mode test below does.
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


def test_caller_values_win_in_a_posix_mode_shell(tmp_path):
    # In POSIX mode `export -p` prints `export NAME=...`, so a save that filters its lines keeps nothing and the
    # builder.env value replaces the caller's.
    builder = tmp_path / "config" / "a770-builder" / "builder.env"
    builder.parent.mkdir(parents=True)
    builder.write_text("A770B_PORT=1111\n", encoding="utf-8")
    run = subprocess.run(
        ["bash", "--posix", "-c", '. "$1" >&2 || exit $?; printf %s "$A770B_PORT"', "t", str(ENV_SH)],
        capture_output=True, text=True, cwd=tmp_path, env=_env(tmp_path, A770B_PORT="2222"), timeout=120,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout == "2222"


# ── extra is split into words, never matched against file names ──────────────────────────────────────────────

# `*` and `[ahst]*` match files in the repository root, which is the working directory of these runs
GLOB_EXTRA = "--probe-a * --probe-b [ahst]*  --probe-c ?ERSION"
ROW_NAME = "qwen35-9b-q4km-vulkan"


def _set_extra(env: dict, extra: str) -> str:
    """Add words to the row's extra and return the whole of it."""
    path = Path(env["A770B_PROFILES_FILE"])
    data = json.loads(path.read_text(encoding="utf-8"))
    row = data["profiles"][ROW_NAME]
    row["extra"] = whole = row["extra"] + " " + extra
    path.write_text(json.dumps(data), encoding="utf-8")
    return whole


def _recording_serve(path: Path) -> None:
    path.write_text(
        '#!/usr/bin/env bash\n[ "$1" != start ] || printf \'%s\\0\' "${@:4}" > "$SERVE_LOG.argv"\nexit 0\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _words(path: Path) -> list[str]:
    return path.read_bytes().decode().split("\0")[:-1]


def test_serve_passes_extra_words_as_written(tmp_path):
    env = test_reload._serve_env(tmp_path)
    whole = _set_extra(env, GLOB_EXTRA)
    _recording_serve(Path(env["SERVE"]))
    run = test_reload._run_serve(env, ROW_NAME, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr
    assert _words(Path(env["SERVE_LOG"] + ".argv")) == whole.split()


@pytest.mark.parametrize("extra", [GLOB_EXTRA, "--probe-a $HOME --probe-b ${PATH} --probe-c a$$b"], ids=["glob", "dollar"])
def test_a_ready_server_is_kept_when_extra_holds_shell_characters(tmp_path, live_pid, extra):  # noqa: F811
    # The mark, the override file and the signature of the words serve() would pass now must all agree.
    env = test_reload._serve_env(tmp_path)
    _set_extra(env, extra)
    httpd, thread = test_reload._ready_marked_server(env, live_pid)
    try:
        run = test_reload._run_serve(env, ROW_NAME, timeout=60)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "already up" in run.stdout


def test_ladder_passes_extra_words_as_written(tmp_path, monkeypatch):
    real = subprocess.run
    record = tmp_path / "argv"

    def with_extra(args, **kwargs):
        if str(args[1]).endswith("ladder.sh"):
            Path(kwargs["env"]["A770B_SERVE_SCRIPT"]).write_text(
                "#!/usr/bin/env bash\n"
                f'[ "$1" != start ] || printf \'%s\\0\' "${{@:4}}" > "{record}"\n'
                "exit 1\n",
                encoding="utf-8",
            )
            args = [*args, "--extra", GLOB_EXTRA]
        return real(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", with_extra)
    run, _ = test_ladder_row._run_bare_ladder(tmp_path, start_code=1)
    assert record.exists(), run.stdout + run.stderr
    assert _words(record) == GLOB_EXTRA.split()


# ── the compose override carries every word literally ────────────────────────────────────────────────────────

sys.path.insert(0, str(ROOT / "harness"))
import compose_override  # noqa: E402

DOLLAR_WORDS = ["$PROBE_SECRET", "${PROBE_SECRET}", "a$$b", "cost $5", "$", "${PROBE_SECRET:-x}", "x}${", "plain"]


def test_override_signature_is_over_the_words_asked_for():
    service = compose_override.override(DOLLAR_WORDS, entrypoint=["/bin/$x"])["services"]["llama"]
    assert compose_override.llama_service_signature(service) == compose_override.argv_signature("/bin/$x", DOLLAR_WORDS)


def test_override_with_a_word_compose_would_interpolate_has_no_signature():
    with pytest.raises(ValueError, match="unescaped"):
        compose_override.llama_service_signature({"command": ["--x", "$HOME"]})


def test_compose_reads_the_override_words_literally(tmp_path):
    docker = shutil.which("docker")
    if not docker or subprocess.run([docker, "compose", "version"], capture_output=True).returncode != 0:
        pytest.skip("docker compose is not installed; `config` needs no daemon and starts nothing")
    base = tmp_path / "base.yaml"
    base.write_text("services:\n  llama:\n    image: example.invalid/none\n", encoding="utf-8")
    override = tmp_path / "override.json"
    written = subprocess.run(
        [sys.executable, str(ROOT / "harness" / "compose_override.py"), "--entrypoint", "/bin/e$PROBE_SECRET",
         "--label", "probe=v$PROBE_SECRET", "--out", str(override), "--", *DOLLAR_WORDS],
        capture_output=True, text=True,
    )
    assert written.returncode == 0, written.stderr
    read = subprocess.run(
        [docker, "compose", "-p", "quoting-probe", "-f", str(base), "-f", str(override), "config", "--format", "json"],
        capture_output=True, text=True, cwd=tmp_path, env=dict(os.environ, PROBE_SECRET="from-the-host"), timeout=60,
    )
    assert read.returncode == 0, read.stderr
    assert "from-the-host" not in read.stdout
    service = json.loads(read.stdout)["services"]["llama"]
    # `config` prints each literal $ as $$, so its output is itself a compose file with the same meaning
    assert service["command"] == [word.replace("$", "$$") for word in DOLLAR_WORDS]
    assert service["entrypoint"] == ["/bin/e$$PROBE_SECRET"]
    assert service["labels"]["probe"] == "v$$PROBE_SECRET"
