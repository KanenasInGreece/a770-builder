"""Verify ``local-build.sh doctor`` completes all checks when ``uv`` is absent."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"


def _doctor_env(
    tmp_path: Path,
    setup_system_bin: Path,
    *,
    include_data_and_project: bool = True,
) -> dict[str, str]:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    xdg_data = tmp_path / "xdg-data"
    for path in (home, xdg, xdg_data):
        path.mkdir(parents=True, exist_ok=True)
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


def _run_doctor(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), "doctor"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
        check=False,
    )


def test_doctor_without_uv_finishes_checks_and_summary(
    tmp_path: Path,
    setup_system_bin: Path,
) -> None:
    assert not os.path.lexists(setup_system_bin / "uv")
    env = _doctor_env(tmp_path, setup_system_bin, include_data_and_project=True)

    proc = _run_doctor(env)

    assert proc.returncode == 1
    assert "uv is not on PATH" in proc.stderr
    assert "unbound variable" not in proc.stderr
    assert "command not found" not in proc.stderr
    assert "MISSING uv:" in proc.stdout
    assert "MISSING offline grader:" in proc.stdout
    assert "MISSING opencode:" in proc.stdout
    assert "MISSING registry:" in proc.stdout
    assert "MISSING seat at" in proc.stdout
    assert "MISSING uv cache at" in proc.stdout
    assert "MISSING doctor:" in proc.stdout
    assert "host not configured" in proc.stdout


def test_doctor_without_uv_and_unset_data_dir_finishes_summary(
    tmp_path: Path,
    setup_system_bin: Path,
) -> None:
    assert not os.path.lexists(setup_system_bin / "uv")
    env = _doctor_env(tmp_path, setup_system_bin, include_data_and_project=False)

    proc = _run_doctor(env)

    assert proc.returncode == 1
    assert "uv is not on PATH" in proc.stderr
    assert "unbound variable" not in proc.stderr
    assert "command not found" not in proc.stderr
    assert "MISSING uv:" in proc.stdout
    assert "MISSING uv cache at" in proc.stdout
    assert "MISSING doctor:" in proc.stdout
    assert "host not configured" in proc.stdout
