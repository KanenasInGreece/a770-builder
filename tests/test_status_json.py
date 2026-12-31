#!/usr/bin/env python3
"""Tests for `local-build.sh status [--repo <dir>] [--json]`."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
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
    assert set(data["server"]) == {"state", "kind", "profile", "model", "backend", "host", "port", "health"}
    assert data["server"]["state"] == "down"
    assert data["server"]["kind"] == "none"
    assert data["server"]["profile"] is None
    assert data["server"]["model"] is None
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
    for needle in (
        "local-build skill release ",
        "a770-builder project ",
        "server: down",
        "builder card: ",
        "profiles:",
        f"project {ROOT} · data {env['A770B_DATA']} · seat {seat}",
        "run lock: free",
        "run: none",
        f"seat: {seat} clean (HEAD {short}, branch main)",
        f"seat vs repo: matches {repo} (HEAD {short})",
    ):
        assert needle in human.stdout, f"missing {needle!r} in:\n{human.stdout}"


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


def test_status_json_running_container_and_held_lock(tmp_path: Path) -> None:
    seat = tmp_path / "seat"
    _commit_repo(seat, "initial")
    env = _layout(tmp_path, A770B_SEAT=str(seat))
    data_dir = Path(env["A770B_DATA"])
    logs_dir = data_dir / "logs"
    pid = os.getpid()
    (logs_dir / "llamacpp-a770.pid").write_text(f"{pid}\n", encoding="utf-8")
    (logs_dir / "live-backend.json").write_text(
        json.dumps(
            {
                "card": "a770",
                "backend": "vulkan",
                "mode": "display",
                "model": "sample.gguf",
                "profile": "sample-profile",
                "pid": pid,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _make_script(
        tmp_path / "bin" / "docker",
        f'#!/bin/bash\n'
        f'if [ "$1" = ps ]; then echo abc123def456; exit 0; fi\n'
        f'if [ "$1" = inspect ]; then echo {pid}; exit 0; fi\n'
        f'exit 1\n',
    )
    lock_path = logs_dir / "local-build.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = _run(env, "status", "--json")
    assert res.returncode == 0, res.stdout + res.stderr
    data = json.loads(res.stdout)
    assert data["server"]["state"] == "up"
    assert data["server"]["kind"] == "container"
    assert data["server"]["profile"] == "sample-profile"
    assert data["server"]["model"] == "sample.gguf"
    assert data["server"]["backend"] == "vulkan"
    assert data["locks"]["run_lock"] == "held"


def test_status_json_strata_starting_and_up(tmp_path: Path) -> None:
    sys.path.insert(0, str(ROOT / "harness"))
    import strata_managed

    seat = tmp_path / "seat"
    _commit_repo(seat, "initial")
    env = _layout(tmp_path, A770B_SEAT=str(seat))
    data_dir = Path(env["A770B_DATA"])
    logs_dir = data_dir / "logs"
    run_dir = data_dir / "strata-run"
    run_dir.mkdir(parents=True, exist_ok=True)
    key_file = data_dir / "api.key"
    api_key = "test-strata-key"
    key_file.write_text(api_key + "\n", encoding="utf-8")
    env["A770B_API_KEY_FILE"] = str(key_file)
    pid = os.getpid()
    ident = strata_managed.process_identity(pid)
    model_id = "strata-test-model"
    inst_id = "inst-001"
    attestation = "att-secret"

    state_doc = {
        "pid": pid,
        "start": ident,
        "server_pid": pid,
        "server_start": ident,
        "run": str(run_dir),
        "port": 1,
        "model_id": model_id,
        "ctx": 16384,
        "attestation": attestation,
    }
    inst_path = logs_dir / "strata-instance.json"
    inst_path.write_text(json.dumps(state_doc) + "\n", encoding="utf-8")

    starting = _run(env, "status", "--json")
    assert starting.returncode == 0, starting.stdout + starting.stderr
    starting_data = json.loads(starting.stdout)
    assert starting_data["server"]["state"] == "starting"
    assert starting_data["server"]["kind"] == "strata"
    assert starting_data["server"]["backend"] == "strata"
    assert starting_data["server"]["model"] == model_id
    assert starting_data["server"]["profile"] is None

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            if self.path == "/health":
                body = {
                    "service": "strata",
                    "loaded": True,
                    "model": model_id,
                    "max_context": 16384,
                }
            else:
                if self.headers.get("Authorization") != f"Bearer {api_key}":
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/v1/models":
                    body = {
                        "data": [
                            {
                                "id": model_id,
                                "architecture": {"output_modalities": ["text"]},
                                "status": {"value": "loaded"},
                                "meta": {"n_ctx": 16384},
                            }
                        ]
                    }
                elif self.path == "/v1/telemetry":
                    body = {"instance": {"id": inst_id, "launch_attestation": attestation}}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        (run_dir / "ready.json").write_text(
            json.dumps(
                {
                    "pid": pid,
                    "bound_host": "127.0.0.1",
                    "bound_port": port,
                    "model_id": model_id,
                    "model_state": "ready",
                    "instance_id": inst_id,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        state_doc["port"] = port
        inst_path.write_text(json.dumps(state_doc) + "\n", encoding="utf-8")
        env["A770B_HOST"] = "127.0.0.1"
        env["A770B_PORT"] = str(port)

        up = _run(env, "status", "--json")
        assert up.returncode == 0, up.stdout + up.stderr
        up_data = json.loads(up.stdout)
        assert up_data["server"]["state"] == "up"
        assert up_data["server"]["kind"] == "strata"
        assert up_data["server"]["backend"] == "strata"
        assert up_data["server"]["model"] == model_id
        assert up_data["server"]["profile"] is None
        assert json.loads(up_data["server"]["health"])["max_context"] == 16384
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
