#!/usr/bin/env python3
"""Tests for `local-build.sh status [--repo <dir>] [--json]`."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    return env


def _commit_repo(path: Path, message: str, filename: str = "README", content: str = "hello\n") -> str:
    path.mkdir(parents=True, exist_ok=True)
    if not (path / ".git").exists():
        subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    (path / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=path, check=True, capture_output=True, env=_git_env())
    subprocess.run(["git", "commit", "-m", message], cwd=path, check=True, capture_output=True, env=_git_env())
    return subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_script(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _layout(tmp_path: Path, **overrides: str) -> dict[str, str]:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    data = tmp_path / "data"
    models = tmp_path / "models"
    store = tmp_path / "store"
    bind = tmp_path / "bin"
    for path in (home, xdg / "a770-builder", data / "logs", models, store, bind):
        path.mkdir(parents=True, exist_ok=True)
    node = tmp_path / "dri-node"
    node.write_bytes(b"")
    _make_script(
        bind / "docker",
        '#!/bin/bash\nif [ "$1" = ps ]; then exit 0; fi\nexit 1\n',
    )
    env = {
        "HOME": str(home),
        "PATH": f"{bind}:{os.environ.get('PATH', '')}",
        "XDG_CONFIG_HOME": str(xdg),
        "A770B_PROJECT": str(ROOT),
        "A770B_CARD": "a770",
        "A770B_CARD_MODE": "display",
        "A770B_REFUSE": "/nonexistent",
        "A770B_DATA": str(data),
        "A770B_MODELS": str(models),
        "A770B_MODEL_STORE": str(store),
        "A770B_VRAM_CAP_GIB": "14",
        "A770B_CARD_VRAM_TOTAL": "16",
        "A770B_VK_DEVICE_SELECT": "8086:56a0!",
        "A770B_DRM_CARD": str(node),
        "A770B_DRM_RENDER": str(node),
        "A770B_RENDER_GID": "105",
        "A770B_VIDEO_GID": "39",
        "A770B_GPU_MATCH": "unused",
        "A770B_ALLOW_NO_NVTOP": "1",
        "PYTEST_CURRENT_TEST": "status-json",
    }
    env.update(overrides)
    lines = [
        f"{key}={env[key]}"
        for key in (
            "A770B_CARD",
            "A770B_CARD_MODE",
            "A770B_REFUSE",
            "A770B_DATA",
            "A770B_MODELS",
            "A770B_MODEL_STORE",
            "A770B_VRAM_CAP_GIB",
            "A770B_CARD_VRAM_TOTAL",
            "A770B_VK_DEVICE_SELECT",
            "A770B_GPU_MATCH",
            "A770B_ALLOW_NO_NVTOP",
        )
        if env.get(key)
    ]
    (xdg / "a770-builder" / "builder.env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return env


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(LOCAL_BUILD), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_status_json_schema_and_flag_order(tmp_path: Path) -> None:
    seat = tmp_path / "seat"
    repo = tmp_path / "repo"
    seat_sha = _commit_repo(seat, "initial")
    subprocess.run(["git", "clone", "--no-hardlinks", str(seat), str(repo)], check=True, capture_output=True)
    env = _layout(
        tmp_path,
        A770B_SEAT=str(seat),
        A770B_SWITCH="ask",
        A770B_SEAT_PROFILE="sample-profile",
    )

    first = _run(env, "status", "--repo", str(repo), "--json")
    second = _run(env, "status", "--json", "--repo", str(repo))
    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    assert first.stderr == ""
    assert second.stderr == ""

    data = json.loads(first.stdout)
    assert json.loads(second.stdout) == data
    assert data["card"] == "a770"
    assert data["card_mode"] == "display"
    assert data["project"] == str(ROOT)
    assert data["data"] == env["A770B_DATA"]
    assert data["registry"].endswith("config/registry/a770.display.json")
    assert set(data["server"]) == {"state", "kind", "profile", "backend", "host", "port", "health"}
    assert data["server"]["state"] == "down"
    assert data["server"]["kind"] == "none"
    assert data["server"]["profile"] is None
    assert data["server"]["backend"] is None
    assert isinstance(data["server"]["host"], str)
    assert isinstance(data["server"]["port"], int)
    assert set(data["vram"]) == {"used_gib", "cap_gib", "source"}
    assert data["vram"]["cap_gib"] == 14.0
    assert data["locks"] == {
        "run_lock": "free",
        "seat_lock": "sample-profile",
        "seat_lock_source": "environment",
        "switch_policy": "ask",
        "switch_source": None,
    }
    assert data["active_run"] == {"pid": None, "running": False}
    assert data["seat"] == {
        "path": str(seat),
        "exists": True,
        "is_git_clone": True,
        "clean": True,
        "dirty_count": 0,
        "branch": "main",
        "head": seat_sha,
        "repo": str(repo),
        "repo_head": seat_sha,
        "parity": "matches",
    }


def test_status_json_stale_and_uncomparable_seats(tmp_path: Path) -> None:
    seat = tmp_path / "seat"
    repo = tmp_path / "repo"
    seat_sha = _commit_repo(seat, "initial")
    subprocess.run(["git", "clone", "--no-hardlinks", str(seat), str(repo)], check=True, capture_output=True)
    repo_sha = _commit_repo(repo, "advance", content="moved\n")

    env = _layout(tmp_path, A770B_SEAT=str(seat))
    stale = _run(env, "status", "--json", "--repo", str(repo))
    assert stale.returncode == 0, stale.stdout + stale.stderr
    stale_data = json.loads(stale.stdout)
    assert stale_data["seat"]["head"] == seat_sha
    assert stale_data["seat"]["repo_head"] == repo_sha
    assert stale_data["seat"]["parity"] == "stale"

    plain = tmp_path / "plain"
    plain.mkdir()
    env["A770B_SEAT"] = str(plain)
    uncloned = _run(env, "status", "--json", "--repo", str(repo))
    assert uncloned.returncode == 0, uncloned.stdout + uncloned.stderr
    uncloned_data = json.loads(uncloned.stdout)
    assert uncloned_data["seat"]["exists"] is True
    assert uncloned_data["seat"]["is_git_clone"] is False
    assert uncloned_data["seat"]["clean"] is None
    assert uncloned_data["seat"]["dirty_count"] is None
    assert uncloned_data["seat"]["parity"] == "unknown"


def test_status_json_refusals_and_human_output_unchanged(tmp_path: Path) -> None:
    seat = tmp_path / "seat"
    repo = tmp_path / "repo"
    _commit_repo(seat, "initial")
    subprocess.run(["git", "clone", "--no-hardlinks", str(seat), str(repo)], check=True, capture_output=True)
    short = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=seat,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    env = _layout(tmp_path, A770B_SEAT=str(seat))

    bad_flag = _run(env, "status", "--json", "--nope")
    assert bad_flag.returncode == 2
    assert "unknown arg --nope" in bad_flag.stderr

    missing_dir = _run(env, "status", "--json", "--repo")
    assert missing_dir.returncode == 2
    assert "status --repo needs a directory" in missing_dir.stderr

    human = _run(env, "status", "--repo", str(repo))
    assert human.returncode == 0, human.stdout + human.stderr
    assert f"seat: {seat} clean (HEAD {short}, branch main)" in human.stdout
    assert f"seat vs repo: matches {repo} (HEAD {short})" in human.stdout
    assert "local-build skill release " in human.stdout


def test_status_json_docker_failure_reports_unknown_server(tmp_path: Path) -> None:
    seat = tmp_path / "seat"
    _commit_repo(seat, "initial")
    env = _layout(tmp_path, A770B_SEAT=str(seat))
    _make_script(tmp_path / "bin" / "docker", "#!/bin/bash\nexit 1\n")

    res = _run(env, "status", "--json")
    assert res.returncode == 0, res.stdout + res.stderr
    data = json.loads(res.stdout)
    assert data["server"]["state"] == "unknown"
    assert data["server"]["kind"] == "unknown"
