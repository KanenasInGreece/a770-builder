"""Verify ``local-build.sh doctor`` stops after tool checks when ``env.sh`` refuses."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"


def _first_builder_card() -> str:
    doc = json.loads((ROOT / "config" / "cards.json").read_text(encoding="utf-8"))
    for key, row in doc["cards"].items():
        if isinstance(row, dict) and row.get("role") == "builder":
            return key
    raise AssertionError("no builder card found in config/cards.json")


def _doctor_env(
    tmp_path: Path,
    setup_system_bin: Path,
    *,
    include_data_and_project: bool = True,
    write_builder_env: bool = False,
) -> dict[str, str]:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    xdg_data = tmp_path / "xdg-data"
    for path in (home, xdg, xdg_data):
        path.mkdir(parents=True, exist_ok=True)
    if write_builder_env:
        cfg_dir = xdg / "a770-builder"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "builder.env").write_text(
            chr(10).join(
                [
                    f"A770B_CARD={_first_builder_card()}",
                    "A770B_CARD_MODE=inference",
                    "",
                ]
            ),
            encoding="utf-8",
        )
    env = {
        "PATH": str(setup_system_bin),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg),
        "XDG_DATA_HOME": str(xdg_data),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    if include_data_and_project:
        data = tmp_path / "data"
        data.mkdir(parents=True, exist_ok=True)
        env["A770B_DATA"] = str(data)
        env["A770B_PROJECT"] = str(ROOT)
    return env


def _run_command(env: dict[str, str], subcommand: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), subcommand],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
        check=False,
    )


def _assert_tool_checks_only(proc: subprocess.CompletedProcess[str]) -> None:
    assert proc.returncode == 1
    assert "uv is not on PATH" in proc.stderr
    assert "unbound variable" not in proc.stderr
    assert "unbound variable" not in proc.stdout
    assert "command not found" not in proc.stderr
    assert "ok   python3: on PATH" in proc.stdout
    assert "MISSING uv:" in proc.stdout
    assert "env.sh refused" in proc.stdout
    assert "see the ⛔ line above for the cause" in proc.stdout
    assert "builder.env was not read" in proc.stdout
    assert "MISSING doctor:" in proc.stdout
    assert "host not configured" in proc.stdout
    forbidden_topics = (
        "card",
        "registry",
        "input",
        "seat",
        "cache",
        "opencode",
        "compose",
        "offline grader",
    )
    for line in proc.stdout.splitlines():
        if line.startswith("MISSING "):
            lowered = line.lower()
            for topic in forbidden_topics:
                assert topic not in lowered, f"unexpected MISSING line: {line!r}"


def test_doctor_without_uv_runs_tool_checks_and_summary(
    tmp_path: Path,
    setup_system_bin: Path,
) -> None:
    assert not os.path.lexists(setup_system_bin / "uv")
    env = _doctor_env(tmp_path, setup_system_bin, include_data_and_project=True)

    proc = _run_command(env, "doctor")

    _assert_tool_checks_only(proc)


def test_doctor_without_uv_and_unset_data_dir_runs_tool_checks_and_summary(
    tmp_path: Path,
    setup_system_bin: Path,
) -> None:
    assert not os.path.lexists(setup_system_bin / "uv")
    env = _doctor_env(tmp_path, setup_system_bin, include_data_and_project=False)

    proc = _run_command(env, "doctor")

    _assert_tool_checks_only(proc)


def test_doctor_without_uv_does_not_judge_unread_builder_env(
    tmp_path: Path,
    setup_system_bin: Path,
) -> None:
    assert not os.path.lexists(setup_system_bin / "uv")
    env = _doctor_env(
        tmp_path,
        setup_system_bin,
        include_data_and_project=True,
        write_builder_env=True,
    )

    proc = _run_command(env, "doctor")

    _assert_tool_checks_only(proc)


def test_other_command_without_uv_exits_2(
    tmp_path: Path,
    setup_system_bin: Path,
) -> None:
    assert not os.path.lexists(setup_system_bin / "uv")
    env = _doctor_env(
        tmp_path,
        setup_system_bin,
        include_data_and_project=True,
        write_builder_env=True,
    )

    proc = _run_command(env, "status")

    assert proc.returncode == 2
    assert "uv is not on PATH" in proc.stderr
    assert "unbound variable" not in proc.stderr
