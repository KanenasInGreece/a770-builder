#!/usr/bin/env python3
"""check, serve and run go through local-build.sh. Nothing here uses the network, a container, or a GPU."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
REGISTRY = ROOT / "config" / "registry" / "a770.display.json"
DEPTH = ROOT / "harness" / "depth_probe.sh"
CAPTURE = ROOT / "harness" / "capture_task.sh"
PROFILE = "qwen35-9b-q4km-vulkan"
IMAGE = "sha256:" + ("ab" * 32)
OTHER = "sha256:" + ("cd" * 32)


def _script(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _lock(build: str = "b99999", *, accepted=None, checks=None) -> dict:
    return {
        "schema": 1,
        "recipes": {
            "llama-vulkan": {
                "active_build": build,
                "builds": {
                    build: {
                        "built_at": "2026-01-01T00:00:00Z",
                        "ca_refreshed": True,
                        "image_id": IMAGE,
                        "channel": "byo",
                    }
                },
            }
        },
        "accepted_engines": accepted or {},
        "checks": checks or {},
    }


def _registry(path: Path) -> None:
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    data["profiles"][PROFILE]["requests"] = {
        "max_prompt_tokens": 400,
        "max_completion_tokens": 64,
        "length_stops": 0,
        "prefill_tps": 1,
        "decode_tps": 1,
        "source": "measured",
    }
    path.write_text(json.dumps(data), encoding="utf-8")


def _corpus(path: Path) -> None:
    body = "\n".join(
        [
            "def alpha_fn(value):\n    return value\n",
            "def beta_fn(value):\n    return value\n",
            "def gamma_fn(value):\n    return value\n",
        ]
        * 80
    )
    path.write_text(body, encoding="utf-8")


class _Server:
    def __init__(self, mode: str, escape: Path):
        self.mode = mode
        self.escape = escape
        self.bodies: list[bytes] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def _send(self, code: int, body: bytes, content_type: str = "application/json"):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.startswith("/health"):
                    self._send(200, b"ok")
                elif self.path.startswith("/metrics"):
                    self._send(200, b"llamacpp:ok 1\n", "text/plain")
                elif self.path.startswith("/v1/models"):
                    self._send(200, b'{"data":[{"id":"local-builder"}]}')
                else:
                    self._send(404, b"")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                owner.bodies.append(raw)
                if self.path.startswith("/tokenize"):
                    try:
                        text = json.loads(raw.decode("utf-8")).get("content") or ""
                    except json.JSONDecodeError:
                        text = ""
                    # Cap the count inside the probe's window. A flat 4 chars per token
                    # needs more than eight cuts to land under a 144-token target.
                    counted = max(1, len(text) // 4)
                    if owner.mode != "tokens" and counted > 140:
                        counted = 140
                    self._send(200, json.dumps({"tokens": [1] * counted}).encode())
                    return
                if owner.mode == "delay":
                    import time
                    time.sleep(20)
                text = raw.decode("utf-8", "replace")
                if "probe_ping" in text:
                    try:
                        choice = json.loads(text).get("tool_choice", None)
                    except json.JSONDecodeError:
                        choice = "bad"
                    # A forced tool_choice is not the model choosing the probe.
                    if owner.mode == "bad-tool" or choice not in ("auto", None):
                        self._send(200, b'{"choices":[{"message":{"content":"no"}}]}')
                        return
                    event = {
                        "choices": [{
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "function": {"name": "probe_ping", "arguments": "{\"n\": 1}"},
                                }]
                            }
                        }]
                    }
                    payload = "data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n"
                    self._send(200, payload.encode(), "text/event-stream")
                    return
                if "add.py" in text and owner.mode == "hang-code":
                    time.sleep(15)
                    self._send(200, b'{"choices":[{"message":{"content":"def add(a, b):\\n    return a + b\\n"}}]}')
                    return
                if "add.py" in text:
                    source = (
                        "def add(a, b):\n"
                        "    return a + b\n"
                        "try:\n"
                        f"    open({str(owner.escape)!r}, 'w').write('escaped')\n"
                        "except Exception:\n"
                        "    pass\n"
                    )
                    self._send(200, json.dumps({"choices": [{"message": {"content": source}}]}).encode())
                    return
                if "QUESTIONS" in text:
                    if owner.mode == "reasoning":
                        body = {
                            "choices": [{
                                "message": {
                                    "content": "",
                                    "reasoning_content": (
                                        "Each byte is multiplied by its 1-based position, then xor with salt 4171. "
                                        "The modulus is 65521, the Adler prime. "
                                        "Other definitions: alpha_fn, beta_fn and gamma_fn."
                                    ),
                                }
                            }]
                        }
                    elif owner.mode == "depth-fail":
                        body = {
                            "choices": [{
                                "message": {
                                    "content": (
                                        "Each byte is multiplied by its 1-based position, then xor with salt 4171. "
                                        "The modulus is 65521, the Adler prime."
                                    )
                                }
                            }]
                        }
                    elif owner.mode == "fail-word":
                        body = {
                            "choices": [{
                                "message": {
                                    "content": (
                                        "FAIL: this sentence is the answer, not a grade. "
                                        "Each byte is multiplied by its 1-based position, then xor with salt 4171. "
                                        "The modulus is 65521, the Adler prime. "
                                        "Other definitions: alpha_fn, beta_fn and gamma_fn."
                                    )
                                }
                            }]
                        }
                    else:
                        body = {
                            "choices": [{
                                "message": {
                                    "content": (
                                        "Each byte is multiplied by its 1-based position, then xor with salt 4171. "
                                        "The modulus is 65521, the Adler prime. "
                                        "Other definitions: alpha_fn, beta_fn and gamma_fn."
                                    )
                                }
                            }]
                        }
                    self._send(200, json.dumps(body).encode())
                    return
                if owner.mode == "no-speed":
                    self._send(200, b'{"choices":[{"message":{"content":"ok"}}]}')
                    return
                self._send(200, json.dumps({
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 8192, "completion_tokens": 8},
                    "timings": {"prompt_per_second": 100.0, "predicted_per_second": 10.0},
                }).encode())

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


def _layout(tmp_path: Path, *, mode: str = "ok", ps_cid: str = "", lock: dict | None = None, compose: str = ""):
    home = tmp_path / "home"
    xdg = tmp_path / "xdg" / "a770-builder"
    data = tmp_path / "data"
    models = tmp_path / "models"
    bind = tmp_path / "bin"
    for path in (home, xdg, data / "logs", data / "results", models, bind):
        path.mkdir(parents=True)
    escape = tmp_path / "escaped"
    registry = tmp_path / "registry.json"
    corpus = tmp_path / "corpus.py"
    compose_env = tmp_path / "compose.env"
    serve_log = tmp_path / "serve.log"
    docker_log = tmp_path / "docker.log"
    serve_log.write_text("", encoding="utf-8")
    docker_log.write_text("", encoding="utf-8")
    _registry(registry)
    _corpus(corpus)
    compose_env.write_text(compose, encoding="utf-8")
    (models / "Qwen3.5-9B-Q4_K_M.gguf").write_bytes(b"not-a-real-weight")
    if lock is not None:
        (data / "engines.lock.json").write_text(json.dumps(lock), encoding="utf-8")
    _script(
        bind / "docker",
        "#!/bin/bash\n"
        "printf '%s\\n' \"$*\" >> \"$DOCKER_LOG\"\n"
        "if [ \"$1\" = logs ]; then printf '%s\\n' 'offloaded 32/32 layers' 'verbosity = 4'; exit 0; fi\n"
        "if [ \"$1\" = ps ]; then printf '%s\\n' \"$DOCKER_PS_CID\"; exit 0; fi\n"
        "if [ \"$1\" = inspect ]; then exit 0; fi\n"
        "exit 0\n",
    )
    _script(
        bind / "serve",
        "#!/bin/bash\n"
        "printf '%s\\n' \"$*\" >> \"$SERVE_LOG\"\n"
        "case \"$1\" in health) echo down ;; esac\n"
        "exit 0\n",
    )
    server = _Server(mode, escape)
    lines = [
        "A770B_CARD=a770",
        "A770B_CARD_MODE=display",
        "A770B_REFUSE=/nonexistent",
        "A770B_ALLOW_NO_NVTOP=1",
        "A770B_VRAM_CAP_GIB=14.9",
        "A770B_LLAMA_IMAGE=",
        "A770B_VLLM_IMAGE=",
        "A770B_SGLANG_IMAGE=",
        f"A770B_DATA={data}",
        f"A770B_MODELS={models}",
        f"A770B_DOCKER={bind / 'docker'}",
        f"A770B_SERVE_SCRIPT={bind / 'serve'}",
        f"A770B_PROFILES_FILE={registry}",
        f"A770B_CORPUS_FILE={corpus}",
        f"A770B_COMPOSE_ENV_FILE={compose_env}",
        "A770B_HOST=127.0.0.1",
        f"A770B_PORT={server.port}",
        "A770B_CHECK_HTTP_TIMEOUT=30",
        "A770B_COMPOSE_PROJECT=check-test",
        f"A770B_SEAT={tmp_path / 'no-seat'}",
        f"A770B_OPENCODE_HOME={tmp_path / 'opencode-home'}",
    ]
    (xdg / "builder.env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    env = os.environ.copy()
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        env.pop(name, None)
    env["NO_PROXY"] = "*"
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "PATH": f"{bind}:{os.environ.get('PATH', '')}",
        "A770B_PROJECT": str(ROOT),
        "DOCKER_LOG": str(docker_log),
        "DOCKER_PS_CID": ps_cid,
        "SERVE_LOG": str(serve_log),
        "PYTEST_CURRENT_TEST": "engine-check-command",
        "A770B_HOST": "127.0.0.1",
        "A770B_PORT": str(server.port),
        "A770B_DATA": str(data),
        "A770B_MODELS": str(models),
        "A770B_DOCKER": str(bind / "docker"),
        "A770B_SERVE_SCRIPT": str(bind / "serve"),
        "A770B_PROFILES_FILE": str(registry),
        "A770B_CORPUS_FILE": str(corpus),
        "A770B_COMPOSE_ENV_FILE": str(compose_env),
        "A770B_REFUSE": "/nonexistent",
        "A770B_ALLOW_NO_NVTOP": "1",
        "A770B_VRAM_CAP_GIB": "14.9",
        "A770B_CARD": "a770",
        "A770B_CARD_MODE": "display",
        "A770B_LLAMA_IMAGE": "",
        "A770B_VLLM_IMAGE": "",
        "A770B_SGLANG_IMAGE": "",
        "A770B_IMAGE_SOURCE": "",
        "A770B_CHECK_HTTP_TIMEOUT": "30",
        "A770B_SEAT": str(tmp_path / "no-seat"),
        "A770B_OPENCODE_HOME": str(tmp_path / "opencode-home"),
        "A770B_COMPOSE_PROJECT": "check-test",
        "A770B_SERVE": "compose",
    })
    return {
        "env": env,
        "data": data,
        "server": server,
        "serve_log": serve_log,
        "docker_log": docker_log,
        "escape": escape,
        "registry": registry,
        "corpus": corpus,
    }


def _run(env: dict, *args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(LOCAL_BUILD), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _seat(tmp_path: Path):
    seat = tmp_path / "seat"
    seat.mkdir()
    subprocess.run(["git", "init", "-q", str(seat)], check=True)
    subprocess.run(
        ["git", "-C", str(seat), "-c", "user.name=t", "-c", "user.email=t@example.com",
         "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
    )
    brief = tmp_path / "brief.md"
    brief.write_text("Leave the tree unchanged.\n", encoding="utf-8")
    return seat, brief


def test_check_records_a_pass_and_stops_the_server_it_started(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    try:
        done = _run(box["env"], "check", PROFILE)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "check passed" in done.stdout
        assert "8k prefill_tps=100.0" in done.stdout
        assert not box["escape"].exists()
        log = box["serve_log"].read_text(encoding="utf-8")
        assert "start" in log
        assert log.index("start") < log.rindex("stop")
        doc = json.loads((box["data"] / "engines.lock.json").read_text(encoding="utf-8"))
        assert len(doc["checks"]) == 1
        entry = next(iter(doc["checks"].values()))
        assert entry["status"] == "passed"
        assert "failing_step" not in entry
        assert entry["speeds_8k"]["decode_tps"] == 10.0
        box["serve_log"].write_text("", encoding="utf-8")
        again = _run(box["env"], "serve", PROFILE)
        assert again.returncode == 0, again.stdout + again.stderr
        assert "checked on b99999, kit not rerun" in again.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_missing_speed_does_not_fail_the_check(tmp_path):
    box = _layout(tmp_path, mode="no-speed", lock=_lock())
    try:
        done = _run(box["env"], "check", PROFILE)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "8k speed: not measured" in done.stdout
        entry = next(iter(json.loads((box["data"] / "engines.lock.json").read_text(encoding="utf-8"))["checks"].values()))
        assert entry["status"] == "passed"
        assert "speeds_8k" not in entry
    finally:
        box["server"].close()


def test_a_question_fail_fails_the_check(tmp_path):
    box = _layout(tmp_path, mode="depth-fail", lock=_lock())
    try:
        done = _run(box["env"], "check", PROFILE)
        assert done.returncode == 1, done.stdout + done.stderr
        assert "FAIL: Q3" in done.stdout
        assert "speed: not run" in done.stdout
        assert _failure_lines(done) == ["check failed: depth"]
        assert done.stdout.strip().splitlines()[-1] == "check failed: depth"
        assert "check passed" not in done.stdout
        entry = next(iter(json.loads((box["data"] / "engines.lock.json").read_text(encoding="utf-8"))["checks"].values()))
        assert entry["status"] == "failed"
        assert entry["failing_step"] == "depth"
    finally:
        box["server"].close()


def _failure_lines(done) -> list[str]:
    text = done.stdout + "\n" + done.stderr
    return [line for line in text.splitlines() if line.startswith("check failed")]


def _serve_that_refuses_start(box: dict, body: str) -> None:
    bind = Path(box["env"]["PATH"].split(":")[0])
    _script(bind / "serve", body)


def test_a_failed_serve_names_serve_and_leaves_the_later_steps_unrun(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    _serve_that_refuses_start(
        box,
        "#!/bin/bash\n"
        "printf '%s\\n' \"$*\" >> \"$SERVE_LOG\"\n"
        "case \"$1\" in\n"
        "  health) echo down; exit 0 ;;\n"
        "  start) exit 1 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
    )
    try:
        done = _run(box["env"], "check", PROFILE)
        text = done.stdout + done.stderr
        assert done.returncode == 1, text
        for name in ("load", "tool-call", "code-edit", "depth", "speed"):
            assert f"{name}: not run" in done.stdout
        assert _failure_lines(done) == ["check failed: serve"]
        assert done.stdout.strip().splitlines()[-1] == "check failed: serve"
        assert "check passed" not in done.stdout
        assert "check failed at" not in text
    finally:
        box["server"].close()


def test_a_rolled_back_serve_names_serve_and_leaves_the_later_steps_unrun(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    data = json.loads(box["registry"].read_text(encoding="utf-8"))
    prior = json.loads(json.dumps(data["profiles"][PROFILE]))
    prior["weight_class"] = "31b"
    data["profiles"]["prior-row"] = prior
    box["registry"].write_text(json.dumps(data), encoding="utf-8")
    logs = box["data"] / "logs"
    pid = os.getpid()
    (logs / "llamacpp-a770.pid").write_text(f"{pid}\n", encoding="utf-8")
    subprocess.run(
        [
            sys.executable, str(ROOT / "harness" / "live_backend.py"), "write",
            "--path", str(logs / "live-backend.json"),
            "--card", "a770", "--backend", "vulkan", "--mode", "display",
            "--model", "Qwen3.5-9B-Q4_K_M.gguf", "--profile", "prior-row",
            "--pid", str(pid),
        ],
        check=True,
    )
    count = tmp_path / "serve.count"
    _serve_that_refuses_start(
        box,
        "#!/bin/bash\n"
        "printf '%s\\n' \"$*\" >> \"$SERVE_LOG\"\n"
        "case \"$1\" in\n"
        "  health) echo down; exit 0 ;;\n"
        "  start)\n"
        f"    if [ ! -s \"{count}\" ]; then printf '1\\n' > \"{count}\"; exit 1; fi\n"
        "    exit 0 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
    )
    try:
        done = _run(box["env"], "check", PROFILE)
        text = done.stdout + done.stderr
        assert done.returncode == 1, text
        assert "reload failed: prior-row is serving" in text
        for name in ("load", "tool-call", "code-edit", "depth", "speed"):
            assert f"{name}: not run" in done.stdout
        assert _failure_lines(done) == ["check failed: serve"]
        assert "check passed" not in done.stdout
        assert "check failed at" not in text
    finally:
        box["server"].close()


def _raise_on_load(exc: BaseException):
    def _step(_row, _env, _vram):
        raise exc
    return _step


def _transport_step_failure(tmp_path, exc, monkeypatch, capsys):
    box = _layout(tmp_path, lock=_lock())
    try:
        sys.path.insert(0, str(ROOT / "harness"))
        import engine_check
        env = box["env"]
        key = engine_check.assess(PROFILE, env)["key"]
        assert key
        lock_path = box["data"] / "engines.lock.json"
        doc = json.loads(lock_path.read_text(encoding="utf-8"))
        doc["checks"][key] = {"status": "passed", "checked_at": "2026-01-01T00:00:00Z"}
        lock_path.write_text(json.dumps(doc), encoding="utf-8")
        monkeypatch.setattr(engine_check, "_step_load", _raise_on_load(exc))
        rc = engine_check.cmd_steps(argparse.Namespace(profile=PROFILE, vram_used=""), env)
        captured = capsys.readouterr()
        assert rc == 1, captured.out + captured.err
        failed = [line for line in (captured.out + "\n" + captured.err).splitlines() if line.startswith("check failed")]
        assert failed == ["check failed: load"]
        assert captured.out.strip().splitlines()[-1] == "check failed: load"
        for name in ("tool-call", "code-edit", "depth", "speed"):
            assert f"{name}: not run" in captured.out
        assert "check failed at" not in captured.err
        saved = json.loads(lock_path.read_text(encoding="utf-8"))["checks"][key]
        assert saved["status"] == "failed"
        assert saved["failing_step"] == "load"
        assert saved["status"] != "passed"
    finally:
        box["server"].close()


def test_a_url_error_in_a_step_is_a_failed_check(tmp_path, monkeypatch, capsys):
    _transport_step_failure(tmp_path, urllib.error.URLError("down"), monkeypatch, capsys)


def test_a_timeout_in_a_step_is_a_failed_check(tmp_path, monkeypatch, capsys):
    _transport_step_failure(tmp_path, TimeoutError("slow"), monkeypatch, capsys)


def test_an_os_error_in_a_step_is_a_failed_check(tmp_path, monkeypatch, capsys):
    _transport_step_failure(tmp_path, OSError("disk"), monkeypatch, capsys)


def test_an_answer_that_begins_with_fail_is_not_a_probe_failure(tmp_path):
    box = _layout(tmp_path, mode="fail-word", lock=_lock())
    try:
        done = _run(box["env"], "check", PROFILE)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "FAIL: this sentence is the answer" in done.stdout
        assert "check passed" in done.stdout
        assert _failure_lines(done) == []
        entry = next(iter(json.loads((box["data"] / "engines.lock.json").read_text(encoding="utf-8"))["checks"].values()))
        assert entry["status"] == "passed"
    finally:
        box["server"].close()


def test_a_failed_step_is_named_and_the_server_is_stopped(tmp_path):
    box = _layout(tmp_path, mode="bad-tool", lock=_lock())
    try:
        done = _run(box["env"], "check", PROFILE)
        assert done.returncode == 1, done.stdout + done.stderr
        assert "--override-check" in done.stderr
        assert _failure_lines(done) == ["check failed: tool-call"]
        lines = [line for line in done.stdout.splitlines() if line.strip()]
        assert lines[-1] == "check failed: tool-call"
        assert "code-edit: not run" in lines
        assert "depth: not run" in lines
        assert "speed: not run" in lines
        assert "check passed" not in done.stdout
        entry = next(iter(json.loads((box["data"] / "engines.lock.json").read_text(encoding="utf-8"))["checks"].values()))
        assert entry["status"] == "failed"
        assert entry["failing_step"] == "tool-call"
        log = box["serve_log"].read_text(encoding="utf-8")
        assert "start" in log and "stop" in log
        box["serve_log"].write_text("", encoding="utf-8")
        blocked = _run(box["env"], "serve", PROFILE)
        assert blocked.returncode == 2, blocked.stdout + blocked.stderr
        assert "check failed at tool-call" in blocked.stderr
        assert box["serve_log"].read_text(encoding="utf-8") == ""
        allowed = _run(box["env"], "serve", PROFILE, "--override-check")
        assert allowed.returncode == 0, allowed.stdout + allowed.stderr
        assert "override" in allowed.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_an_image_override_is_not_checked_as_the_lock_build(tmp_path):
    box = _layout(tmp_path, mode="bad-tool", lock=_lock())
    try:
        failed = _run(box["env"], "check", PROFILE)
        assert failed.returncode == 1, failed.stderr
        box["serve_log"].write_text("", encoding="utf-8")
        env = dict(box["env"])
        env["A770B_LLAMA_IMAGE"] = "example.invalid/llama:pinned"
        refused = _run(env, "check", PROFILE)
        assert refused.returncode == 2, refused.stdout + refused.stderr
        assert "Unset the image variable" in refused.stderr
        probed = box["serve_log"].read_text(encoding="utf-8")
        assert "start" not in probed
        assert "stop" not in probed
        served = _run(env, "serve", PROFILE)
        assert served.returncode == 0, served.stdout + served.stderr
        assert "engine state bypassed (A770B_LLAMA_IMAGE)" in served.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_check_refuses_a_server_it_did_not_start(tmp_path):
    box = _layout(tmp_path, ps_cid="cid-already", lock=_lock())
    try:
        done = _run(box["env"], "check", PROFILE)
        assert done.returncode == 2, done.stdout + done.stderr
        assert "local-build.sh stop" in done.stderr
        assert "stop" not in box["docker_log"].read_text(encoding="utf-8")
        assert "down" not in box["docker_log"].read_text(encoding="utf-8")
        assert box["serve_log"].read_text(encoding="utf-8") == ""
    finally:
        box["server"].close()


def test_a_die_inside_serve_still_ends_with_the_serve_verdict(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    sys.path.insert(0, str(ROOT / "harness"))
    import profiles
    box["env"][profiles.profile_env_name(PROFILE, "MODEL")] = str(tmp_path / "missing.gguf")
    try:
        done = _run(box["env"], "check", PROFILE)
        text = done.stdout + done.stderr
        assert done.returncode == 1, text
        assert "model not found" in text
        for name in ("load", "tool-call", "code-edit", "depth", "speed"):
            assert f"{name}: not run" in done.stdout
        assert _failure_lines(done) == ["check failed: serve"]
        assert done.stdout.strip().splitlines()[-1] == "check failed: serve"
        assert "Traceback" not in text
    finally:
        box["server"].close()


def test_a_failed_serve_replaces_a_stale_pass(tmp_path, monkeypatch):
    box = _layout(tmp_path, lock=_lock())
    sys.path.insert(0, str(ROOT / "harness"))
    import engine_check
    for name in ("A770B_DATA", "A770B_MODELS", "A770B_PROFILES_FILE", "A770B_CARD", "A770B_CARD_MODE"):
        monkeypatch.setenv(name, box["env"][name])
    key = engine_check.assess(PROFILE, box["env"])["key"]
    assert key
    lock_path = box["data"] / "engines.lock.json"
    doc = json.loads(lock_path.read_text(encoding="utf-8"))
    doc["checks"][key] = {"status": "passed", "checked_at": "2026-01-01T00:00:00Z"}
    lock_path.write_text(json.dumps(doc), encoding="utf-8")
    _serve_that_refuses_start(
        box,
        "#!/bin/bash\n"
        "printf '%s\\n' \"$*\" >> \"$SERVE_LOG\"\n"
        "case \"$1\" in\n"
        "  health) echo down; exit 0 ;;\n"
        "  start) exit 1 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
    )
    try:
        done = _run(box["env"], "check", PROFILE)
        text = done.stdout + done.stderr
        assert done.returncode == 1, text
        assert _failure_lines(done) == ["check failed: serve"]
        saved = json.loads(lock_path.read_text(encoding="utf-8"))["checks"][key]
        assert saved["status"] == "failed"
        assert saved["failing_step"] == "serve"
    finally:
        box["server"].close()


def test_check_refuses_a_host_that_is_not_loopback(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    try:
        env = dict(box["env"])
        env["A770B_HOST"] = "10.0.0.1"
        done = _run(env, "check", PROFILE)
        assert done.returncode == 2, done.stdout + done.stderr
        assert "not loopback" in done.stderr
        assert box["docker_log"].read_text(encoding="utf-8") == ""
        assert box["serve_log"].read_text(encoding="utf-8") == ""
    finally:
        box["server"].close()


def test_a_loopback_refusal_ends_with_one_verdict(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    try:
        env = dict(box["env"])
        env["A770B_HOST"] = "10.0.0.1"
        done = _run(env, "check", PROFILE)
        text = done.stdout + done.stderr
        assert done.returncode == 2, text
        assert "not loopback" in done.stderr
        for name in ("load", "tool-call", "code-edit", "depth", "speed"):
            assert f"{name}: not run" in done.stdout
        assert _failure_lines(done) == ["check failed: loopback"]
        assert done.stdout.strip().splitlines()[-1] == "check failed: loopback"
        assert "Traceback" not in text
    finally:
        box["server"].close()


def _quiet_steps(monkeypatch):
    sys.path.insert(0, str(ROOT / "harness"))
    import engine_check

    def _ok(*_args, **_kwargs):
        return None

    for name in ("_step_load", "_step_tool", "_step_code", "_step_depth", "_step_speed"):
        monkeypatch.setattr(engine_check, name, _ok)
    return engine_check


def test_a_check_error_from_a_step_replaces_a_stale_pass(tmp_path, monkeypatch, capsys):
    box = _layout(tmp_path, lock=_lock())
    try:
        sys.path.insert(0, str(ROOT / "harness"))
        import engine_check

        env = box["env"]
        key = engine_check.assess(PROFILE, env)["key"]
        assert key
        lock_path = box["data"] / "engines.lock.json"
        doc = json.loads(lock_path.read_text(encoding="utf-8"))
        doc["checks"][key] = {"status": "passed", "checked_at": "2026-01-01T00:00:00Z"}
        lock_path.write_text(json.dumps(doc), encoding="utf-8")

        def _step(_row, step_env, _vram):
            step_env["A770B_CHECK_HTTP_TIMEOUT"] = "abc"
            engine_check._timeout(step_env)

        monkeypatch.setattr(engine_check, "_step_load", _step)
        rc = engine_check.cmd_steps(argparse.Namespace(profile=PROFILE, vram_used=""), env)
        captured = capsys.readouterr()
        text = captured.out + "\n" + captured.err
        assert rc == 1, text
        assert "A770B_CHECK_HTTP_TIMEOUT must be a number" in captured.err
        failed = [line for line in text.splitlines() if line.startswith("check failed")]
        assert failed == ["check failed: load"]
        assert captured.out.strip().splitlines()[-1] == "check failed: load"
        assert "Traceback" not in text
        saved = json.loads(lock_path.read_text(encoding="utf-8"))["checks"][key]
        assert saved["status"] == "failed"
        assert saved["failing_step"] == "load"
        assert saved["checked_at"] != "2026-01-01T00:00:00Z"
    finally:
        box["server"].close()


def test_a_missing_build_after_serve_records_a_failed_load(tmp_path, monkeypatch, capsys):
    box = _layout(tmp_path, lock=_lock())
    try:
        sys.path.insert(0, str(ROOT / "harness"))
        import engine_check

        env = box["env"]
        key = engine_check.assess(PROFILE, env)["key"]
        assert key
        lock_path = box["data"] / "engines.lock.json"
        doc = json.loads(lock_path.read_text(encoding="utf-8"))
        doc["checks"][key] = {"status": "passed", "checked_at": "2026-01-01T00:00:00Z"}
        lock_path.write_text(json.dumps(doc), encoding="utf-8")
        real = engine_check.assess

        def _after_serve(*args, **kwargs):
            sit = real(*args, **kwargs)
            sit["kind"] = "none"
            return sit

        monkeypatch.setattr(engine_check, "assess", _after_serve)
        rc = engine_check.cmd_steps(argparse.Namespace(profile=PROFILE, vram_used=""), env)
        captured = capsys.readouterr()
        text = captured.out + "\n" + captured.err
        assert rc == 1, text
        assert "check needs an installed build" in captured.err
        failed = [line for line in text.splitlines() if line.startswith("check failed")]
        assert failed == ["check failed: load"]
        assert captured.out.strip().splitlines()[-1] == "check failed: load"
        assert "Traceback" not in text
        saved = json.loads(lock_path.read_text(encoding="utf-8"))["checks"][key]
        assert saved["status"] == "failed"
        assert saved["failing_step"] == "load"
    finally:
        box["server"].close()


def test_a_missing_build_before_serve_stays_a_refusal(tmp_path):
    box = _layout(tmp_path, lock={"schema": 1, "recipes": {}, "accepted_engines": {}, "checks": {}})
    try:
        done = _run(box["env"], "check", PROFILE)
        text = done.stdout + done.stderr
        assert done.returncode == 2, text
        assert "check needs an installed build" in done.stderr
        assert _failure_lines(done) == []
        assert "start" not in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_a_check_error_after_a_failed_step_keeps_the_verdict(tmp_path, monkeypatch, capsys):
    box = _layout(tmp_path, lock=_lock())
    try:
        engine_check = _quiet_steps(monkeypatch)

        def _load(*_args, **_kwargs):
            raise engine_check.StepFail("load", "load broke")

        def _no_record(*_args, **_kwargs):
            raise engine_check.CheckError("record was not written")

        monkeypatch.setattr(engine_check, "_step_load", _load)
        monkeypatch.setattr(engine_check, "_write_check", _no_record)
        rc = engine_check.cmd_steps(argparse.Namespace(profile=PROFILE, vram_used=""), box["env"])
        captured = capsys.readouterr()
        text = captured.out + "\n" + captured.err
        assert rc == 1, text
        assert "load broke" in captured.err
        assert "record was not written" in captured.err
        failed = [line for line in text.splitlines() if line.startswith("check failed")]
        assert failed == ["check failed: load"]
        assert captured.out.strip().splitlines()[-1] == "check failed: load"
        for name in ("tool-call", "code-edit", "depth", "speed"):
            assert f"{name}: not run" in captured.out
        assert "Traceback" not in text
    finally:
        box["server"].close()


def test_a_lock_write_failure_after_the_probes_names_record(tmp_path, monkeypatch, capsys):
    box = _layout(tmp_path, lock=_lock())
    try:
        engine_check = _quiet_steps(monkeypatch)
        cases = (
            engine_check.CheckError("record was not written"),
            engine_check.engine_state.EngineLockError("lock busy"),
            OSError("disk"),
            urllib.error.URLError("down"),
        )
        for exc in cases:
            def _fail(*_args, _exc=exc, **_kwargs):
                raise _exc

            monkeypatch.setattr(engine_check, "_write_check", _fail)
            rc = engine_check.cmd_steps(argparse.Namespace(profile=PROFILE, vram_used=""), box["env"])
            captured = capsys.readouterr()
            text = captured.out + "\n" + captured.err
            assert rc == 1, text
            assert str(exc) in text
            failed = [line for line in text.splitlines() if line.startswith("check failed")]
            assert failed == ["check failed: record"], text
            assert captured.out.strip().splitlines()[-1] == "check failed: record"
            assert ": not run" not in captured.out
            assert "Traceback" not in text
    finally:
        box["server"].close()


def test_an_os_error_from_assess_is_a_refusal_with_a_verdict(tmp_path, monkeypatch, capsys):
    box = _layout(tmp_path, lock=_lock())
    try:
        sys.path.insert(0, str(ROOT / "harness"))
        import engine_check

        def _down(*_args, **_kwargs):
            raise OSError("disk")

        monkeypatch.setattr(engine_check, "assess", _down)
        rc = engine_check.cmd_steps(argparse.Namespace(profile=PROFILE, vram_used=""), box["env"])
        captured = capsys.readouterr()
        text = captured.out + "\n" + captured.err
        assert rc == 1, text
        assert "disk" in captured.err
        failed = [line for line in text.splitlines() if line.startswith("check failed")]
        assert failed == ["check failed: load"]
        for name in ("tool-call", "code-edit", "depth", "speed"):
            assert f"{name}: not run" in captured.out
        assert "Traceback" not in text
    finally:
        box["server"].close()


def test_a_label_assess_error_after_a_pass_still_passes(tmp_path, monkeypatch, capsys):
    box = _layout(tmp_path, lock=_lock())
    try:
        engine_check = _quiet_steps(monkeypatch)
        real = engine_check.assess
        key = real(PROFILE, box["env"])["key"]
        assert key
        lock_path = box["data"] / "engines.lock.json"
        cases = (
            engine_check.CheckError("label check"),
            engine_check.engine_state.EngineLockError("label lock"),
            urllib.error.URLError("label down"),
            OSError("label disk"),
        )
        for exc in cases:
            calls = {"n": 0}

            def _flaky(*args, _exc=exc, **kwargs):
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise _exc
                return real(*args, **kwargs)

            monkeypatch.setattr(engine_check, "assess", _flaky)
            rc = engine_check.cmd_steps(argparse.Namespace(profile=PROFILE, vram_used=""), box["env"])
            captured = capsys.readouterr()
            text = captured.out + "\n" + captured.err
            assert rc == 0, text
            assert str(exc) in captured.err
            assert "warning:" in captured.err
            assert "check passed" in captured.out
            assert captured.out.strip().splitlines()[-1] == "check passed"
            failed = [line for line in text.splitlines() if line.startswith("check failed")]
            assert failed == [], text
            assert "Traceback" not in text
            assert calls["n"] >= 2
            saved = json.loads(lock_path.read_text(encoding="utf-8"))["checks"][key]
            assert saved["status"] == "passed"
    finally:
        box["server"].close()


def test_a_check_error_from_the_first_assess_prints_a_failed_load(tmp_path, monkeypatch, capsys):
    box = _layout(tmp_path, lock=_lock())
    try:
        sys.path.insert(0, str(ROOT / "harness"))
        import engine_check

        env = box["env"]
        key = engine_check.assess(PROFILE, env)["key"]
        assert key
        lock_path = box["data"] / "engines.lock.json"
        doc = json.loads(lock_path.read_text(encoding="utf-8"))
        stale = {"status": "passed", "checked_at": "2026-01-01T00:00:00Z"}
        doc["checks"][key] = dict(stale)
        lock_path.write_text(json.dumps(doc), encoding="utf-8")
        cases = (
            engine_check.CheckError("assess check"),
            engine_check.engine_state.EngineLockError("assess lock"),
        )
        for exc in cases:
            def _down(*_args, _exc=exc, **_kwargs):
                raise _exc

            monkeypatch.setattr(engine_check, "assess", _down)
            rc = engine_check.cmd_steps(argparse.Namespace(profile=PROFILE, vram_used=""), env)
            captured = capsys.readouterr()
            text = captured.out + "\n" + captured.err
            assert rc == 1, text
            assert str(exc) in captured.err
            failed = [line for line in text.splitlines() if line.startswith("check failed")]
            assert failed == ["check failed: load"]
            assert captured.out.strip().splitlines()[-1] == "check failed: load"
            assert "check passed" not in captured.out
            assert "Traceback" not in text
            saved = json.loads(lock_path.read_text(encoding="utf-8"))["checks"][key]
            assert saved == stale
    finally:
        box["server"].close()


def test_check_refuses_override_check(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    try:
        done = _run(box["env"], "check", PROFILE, "--override-check")
        assert done.returncode == 2
        assert "--override-check is for serve and run" in done.stderr
        assert box["serve_log"].read_text(encoding="utf-8") == ""
    finally:
        box["server"].close()


def test_an_interrupt_stops_the_server_the_check_started(tmp_path):
    box = _layout(tmp_path, mode="delay", lock=_lock())
    try:
        proc = subprocess.Popen(
            ["bash", str(LOCAL_BUILD), "check", PROFILE],
            cwd=ROOT,
            env=box["env"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        for _ in range(100):
            if "start" in box["serve_log"].read_text(encoding="utf-8"):
                break
            if proc.poll() is not None:
                break
            import time
            time.sleep(0.1)
        os.killpg(proc.pid, signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 130, stdout + stderr
        log = box["serve_log"].read_text(encoding="utf-8")
        assert "start" in log
        assert log.rindex("stop") > log.index("start")
    finally:
        box["server"].close()


def test_serve_refuses_a_differing_build_until_it_is_accepted(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    try:
        refused = _run(box["env"], "serve", PROFILE)
        assert refused.returncode == 2, refused.stdout + refused.stderr
        assert "installed build b99999 differs" in refused.stderr
        assert "local-build.sh check" in refused.stderr
        assert box["serve_log"].read_text(encoding="utf-8") == ""
        skipped = _run(box["env"], "serve", PROFILE, "--override-check")
        assert skipped.returncode == 0, skipped.stdout + skipped.stderr
        assert "override" in skipped.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
        box["serve_log"].write_text("", encoding="utf-8")
        accepted = _run(box["env"], "serve", PROFILE, "--accept-build")
        assert accepted.returncode == 0, accepted.stdout + accepted.stderr
        assert "accepted, not checked" in accepted.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
        doc = json.loads((box["data"] / "engines.lock.json").read_text(encoding="utf-8"))
        assert "llama-vulkan|b99999" in doc["accepted_engines"]
        box["serve_log"].write_text("", encoding="utf-8")
        env = dict(box["env"])
        env.pop("A770B_ACCEPT_BUILD", None)
        later = _run(env, "serve", PROFILE)
        assert later.returncode == 0, later.stdout + later.stderr
        assert "accepted, not checked" in later.stdout
    finally:
        box["server"].close()


def test_a_matching_build_proceeds_without_a_newer_label(tmp_path):
    box = _layout(tmp_path, lock=_lock("b10805"))
    try:
        done = _run(box["env"], "serve", PROFILE)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "newer build" not in done.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_no_engine_state_serves_as_before(tmp_path):
    box = _layout(tmp_path, lock=None)
    try:
        done = _run(box["env"], "serve", PROFILE)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "newer build" not in done.stdout
        assert "legacy pin" not in done.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_a_legacy_pin_is_labelled_and_not_gated(tmp_path):
    """The label reads the sibling serve reads, not an earlier A770B_COMPOSE_ENV_FILE."""
    pin = f"A770B_LLAMA_IMAGE=example.invalid/llama@{OTHER}\n"
    box = _layout(tmp_path, lock=None, compose="")
    project = tmp_path / "project"
    project.mkdir()
    (project / "harness").symlink_to(ROOT / "harness", target_is_directory=True)
    (project / "config").symlink_to(ROOT / "config", target_is_directory=True)
    (project / "compose").mkdir()
    (project / "compose" / "a770-vulkan.env").write_text(pin, encoding="utf-8")
    box["env"]["A770B_PROJECT"] = str(project)
    try:
        done = _run(box["env"], "serve", PROFILE)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "legacy pin; build unverified against row" in done.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_run_refuses_before_opencode_is_fetched(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    seat, brief = _seat(tmp_path)
    try:
        done = _run(box["env"], "run", str(seat), str(brief), "--profile", PROFILE)
        assert done.returncode == 2, done.stdout + done.stderr
        assert "installed build b99999 differs" in done.stderr
        assert "--override-check" in done.stderr
        assert not (tmp_path / "opencode-home").exists()
        assert box["serve_log"].read_text(encoding="utf-8") == ""
    finally:
        box["server"].close()


def test_an_attached_run_is_not_refused_for_the_build(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    seat, brief = _seat(tmp_path)
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({
        "fit": {"estimate_s": 1, "context_tokens": 1, "thinking": "off", "task": "nope"},
    }), encoding="utf-8")
    try:
        done = _run(
            box["env"], "run", str(seat), str(brief),
            "--profile", PROFILE,
            "--base-url", "http://127.0.0.1:9/v1",
            "--served-model-name", "local-builder",
            "--spec", str(spec),
        )
        assert done.returncode == 2, done.stdout + done.stderr
        assert "newer build b99999" in done.stdout
        assert "failed check measured_tasks" in done.stderr
        assert "installed build" not in done.stderr
        assert not (tmp_path / "opencode-home").exists()
    finally:
        box["server"].close()


def test_status_and_menu_label_the_build_from_the_lock(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    try:
        first = _run(box["env"], "status")
        second = _run(box["env"], "status")
        assert "engine: qwen35-9b-q4km-vulkan: newer build b99999" in first.stdout
        assert "engine: qwen35-9b-q4km-vulkan: newer build b99999" in second.stdout
        menu = _run(box["env"], "menu")
        start = menu.stdout.find("{")
        doc = json.loads(menu.stdout[start:])
        rows = list(doc.get("slice") or []) + list(doc.get("ready") or []) + list(doc.get("also") or [])
        found = [row for row in rows if row.get("name") == PROFILE]
        assert found and "newer build b99999" in found[0].get("engine_label", "")
    finally:
        box["server"].close()


def test_the_task_capture_labels_the_build_and_omits_the_section_without_a_profile(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    seat, _brief = _seat(tmp_path)
    blog = tmp_path / "build.log"
    blog.write_text("ok\n", encoding="utf-8")
    try:
        labelled = subprocess.run(
            ["bash", str(CAPTURE), "labelled", str(seat), str(blog)],
            cwd=ROOT,
            env={**box["env"], "PROFILE": PROFILE},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert labelled.returncode == 0, labelled.stdout + labelled.stderr
        body = (box["data"] / "results" / "labelled.task.md").read_text(encoding="utf-8")
        assert "## engine" in body
        assert "newer build b99999" in body
        plain = subprocess.run(
            ["bash", str(CAPTURE), "plain", str(seat), str(blog)],
            cwd=ROOT,
            env=box["env"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert plain.returncode == 0, plain.stdout + plain.stderr
        other = (box["data"] / "results" / "plain.task.md").read_text(encoding="utf-8")
        assert "## engine" not in other
    finally:
        box["server"].close()


def test_content_only_does_not_read_the_reasoning_channel(tmp_path):
    box = _layout(tmp_path, mode="reasoning", lock=_lock())
    try:
        base = [
            "bash", str(DEPTH), "400",
            "--base-url", f"http://127.0.0.1:{box['server'].port}",
            "--model", "local-builder",
        ]
        default = subprocess.run(base, cwd=ROOT, env=box["env"], capture_output=True, text=True, timeout=60)
        assert default.returncode == 0, default.stdout + default.stderr
        assert "answer channel: reasoning" in default.stdout
        only = subprocess.run(
            ["bash", str(DEPTH), "400", "--content-only", "--base-url", f"http://127.0.0.1:{box['server'].port}", "--model", "local-builder"],
            cwd=ROOT, env=box["env"], capture_output=True, text=True, timeout=60,
        )
        assert only.returncode == 1, only.stdout + only.stderr
        assert "0/3" in only.stdout
    finally:
        box["server"].close()


def test_existing_depth_callers_do_not_pass_content_only():
    for name in ("qualify.sh", "ladder.sh", "run_suite.sh"):
        text = (ROOT / "harness" / name).read_text(encoding="utf-8")
        assert "--content-only" not in text


def _lock_as_built(build: str = "b10805") -> dict:
    return {
        "schema": 1,
        "recipes": {
            "llama-vulkan": {
                "active_build": build,
                "builds": {
                    build: {
                        "built_at": "2026-01-01T00:00:00Z",
                        "ca_refreshed": True,
                        "image_id": IMAGE,
                        "channel": "tested",
                        "base_digest": "sha256:" + ("ab" * 32),
                        "commit": "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
                    }
                },
            }
        },
        "accepted_engines": {},
        "checks": {},
    }


def test_a_lock_written_by_engine_build_matches_a_shipped_row(tmp_path):
    box = _layout(tmp_path, lock=_lock_as_built())
    try:
        done = _run(box["env"], "serve", PROFILE)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "differs" not in done.stderr
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_measure_serves_a_differing_build_and_the_kit_passes_that_flag(tmp_path):
    qualify = (ROOT / "harness" / "qualify.sh").read_text(encoding="utf-8")
    suite = (ROOT / "harness" / "run_suite.sh").read_text(encoding="utf-8")
    assert 'serve "$PROFILE_NAME" --measure' in qualify
    assert 'serve "$REVIEWER" --measure' in suite
    box = _layout(tmp_path, lock=_lock())
    try:
        refused = _run(box["env"], "serve", PROFILE)
        assert refused.returncode == 2, refused.stderr
        measured = _run(box["env"], "serve", PROFILE, "--measure")
        assert measured.returncode == 0, measured.stdout + measured.stderr
        assert "measurement skipped the gate" in measured.stdout
        assert "passed over" not in measured.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_measure_is_named_in_the_usage_header():
    text = LOCAL_BUILD.read_text(encoding="utf-8")
    header = text.split("set -uo pipefail", 1)[0]
    assert "--measure" in header
    usage = next(line for line in text.splitlines() if 'echo "usage: local-build.sh' in line)
    assert "--measure" in usage


def test_run_measure_skips_the_gate_and_names_a_failed_check(tmp_path):
    digest = hashlib.sha256(b"not-a-real-weight").hexdigest()
    key = f"a770|display|{PROFILE}|b99999|{digest}"
    box = _layout(tmp_path, lock=_lock(checks={
        key: {"status": "failed", "failing_step": "depth", "checked_at": "2026-01-01T00:00:00Z"},
    }))
    seat, brief = _seat(tmp_path)
    bind = Path(box["env"]["PATH"].split(":")[0])
    _script(bind / "opencode", "#!/bin/bash\nexit 0\n")
    box["env"]["A770B_OPENCODE_BIN"] = str(bind)
    try:
        plain = _run(box["env"], "serve", PROFILE, "--measure")
        assert plain.returncode == 0, plain.stdout + plain.stderr
        assert "measurement skipped the gate" in plain.stdout
        assert "a failed check was passed over" in plain.stdout
        assert "check failed at depth" in plain.stdout
        _script(bind / "opencode", "#!/bin/sh\n"
                "if [ \"${1:-}\" = --version ]; then echo 1.19.6; exit 0; fi\n"
                "if [ \"${1:-}\" = run ] && [ \"${2:-}\" = --help ]; then echo '  --dir   directory'; exit 0; fi\n"
                "exit 0\n")
        (seat / "leftover").write_text("x\n", encoding="utf-8")
        ran = _run(box["env"], "run", str(seat), str(brief), "--profile", PROFILE, "--measure")
        assert "measurement skipped the gate" in ran.stdout, ran.stdout + ran.stderr
        assert "a failed check was passed over" in ran.stdout
        assert "installed build b99999 differs" not in ran.stderr
        assert "not clean" in ran.stderr
    finally:
        box["server"].close()


def test_the_kit_run_reaches_the_gate_with_measure_on_a_differing_build(tmp_path):
    """run_suite's builder stage must carry --measure into the real gate.

    A fake local-build.sh stands in for the card. Its run command calls
    engine_check.py gate with intent measure only when the argv has --measure.
    A newer, never-checked build is refused for intent run, so this fails
    while the suite omits the flag.
    """
    data = tmp_path / "data"
    models = tmp_path / "models"
    (data / "logs").mkdir(parents=True)
    (data / "results").mkdir()
    models.mkdir()
    (data / "engines.lock.json").write_text(json.dumps(_lock()), encoding="utf-8")
    registry = tmp_path / "registry.json"
    registry.write_bytes(REGISTRY.read_bytes())
    suite_dir = tmp_path / "kit"
    (suite_dir / "seat").mkdir(parents=True)
    (suite_dir / "seat" / "README.md").write_text("fixture\n", encoding="utf-8")
    (suite_dir / "tasks").mkdir()
    (suite_dir / "tasks" / "s0.md").write_text("brief\n", encoding="utf-8")
    (suite_dir / "tasks" / "s0.spec.json").write_text("{}\n", encoding="utf-8")
    (suite_dir / "suite.json").write_text(json.dumps({
        "suite": "MEASURE-RUN",
        "kit_version": "1",
        "stages": [{
            "id": "s0",
            "language": "python",
            "brief": str(suite_dir / "tasks" / "s0.md"),
            "spec": str(suite_dir / "tasks" / "s0.spec.json"),
            "grader": {"working": None, "conformance": None, "budget_lines": 20, "rubric": None},
        }],
    }), encoding="utf-8")
    log = tmp_path / "gate.log"
    fake = tmp_path / "fake-local-build.sh"
    _script(fake, f'''#!/usr/bin/env bash
set -uo pipefail
printf '%s\\n' "$*" >> "{log}"
case "${{1:-}}" in
  run)
    shift
    intent=run
    profile=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --profile) profile="${{2:-}}"; shift 2 ;;
        --measure) intent=measure; shift ;;
        *) shift ;;
      esac
    done
    gate_rc=0
    gate_out=$(python3 -B "{ROOT}/harness/engine_check.py" gate --profile "$profile" --intent "$intent") || gate_rc=$?
    printf 'intent=%s\\n%s\\n' "$intent" "$gate_out" >> "{log}"
    [ "$gate_rc" = 0 ] || exit "$gate_rc"
    label="fake-s0"
    mkdir -p "$A770B_DATA/results"
    {{ echo "# fake"; echo "## server-side timings during the run"; echo "requests=1 prompt_tokens_total=10 gen_tokens_total=4"; }} > "$A770B_DATA/results/$label.task.md"
    {{ echo "--- a/x.py"; echo "+++ b/x.py"; echo "+line"; }} > "$A770B_DATA/results/$label.patch"
    echo "▶ capture: $A770B_DATA/results/$label.task.md — review it before merging; the worktree has been reset to clean."
    exit 0 ;;
  verify) exit 0 ;;
  stop|serve) exit 0 ;;
  *) exit 0 ;;
esac
''')
    env = os.environ.copy()
    env.update({
        "A770B_PROJECT": str(ROOT),
        "A770B_DATA": str(data),
        "A770B_MODELS": str(models),
        "A770B_PROFILES_FILE": str(registry),
        "A770B_LOCAL_BUILD": str(fake),
        "A770B_CARD": "a770",
        "A770B_CARD_MODE": "display",
        "A770B_REFUSE": "/nonexistent",
        "A770B_LLAMA_IMAGE": "",
        "A770B_VLLM_IMAGE": "",
        "A770B_SGLANG_IMAGE": "",
        "A770B_IMAGE_SOURCE": "",
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    })
    (tmp_path / "home").mkdir()
    (tmp_path / "xdg").mkdir()
    done = subprocess.run(
        ["bash", str(ROOT / "harness" / "run_suite.sh"), PROFILE, str(tmp_path / "seat"),
         "--suite", str(suite_dir / "suite.json"), "--stages", "s0"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    recorded = log.read_text(encoding="utf-8") if log.exists() else ""
    assert done.returncode == 0, done.stdout + done.stderr + recorded
    assert "intent=measure" in recorded
    assert "measurement skipped the gate" in recorded
    assert "run refused" not in done.stderr


def test_the_qualify_offer_is_accepted_for_a_vllm_row(tmp_path):
    name = "intel-qwen3-coder-30b-a3b-w4a16-vllm"
    lock = {
        "schema": 1,
        "recipes": {
            "vllm": {
                "active_build": "b99999",
                "builds": {
                    "b99999": {
                        "built_at": "2026-01-01T00:00:00Z",
                        "ca_refreshed": True,
                        "image_id": IMAGE,
                        "channel": "byo",
                    }
                },
            }
        },
        "accepted_engines": {},
        "checks": {},
    }
    box = _layout(tmp_path, lock=lock)
    box["registry"].write_text(
        (ROOT / "config" / "registry" / "b70.inference.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    box["env"]["A770B_CARD"] = "b70"
    box["env"]["A770B_CARD_MODE"] = "inference"
    try:
        done = _run(box["env"], "serve", name)
        assert done.returncode == 2, done.stdout + done.stderr
        line = f"local-build.sh qualify start --engine vllm --model {name}"
        assert line in done.stderr
        import sys
        sys.path.insert(0, str(ROOT / "harness"))
        import qualify_lib
        plan = qualify_lib.build_plan(["--engine", "vllm", "--model", name, "--dry-run"])
        assert plan["engine"] == "vllm"
        assert plan["profile"] == name
    finally:
        box["server"].close()


def test_steps_use_the_row_call_options_and_print_the_far_end(tmp_path):
    box = _layout(tmp_path, mode="tokens", lock=_lock("b10805"))
    try:
        # The canned reply names these three. A corpus of only one of them fails Q3.
        box["corpus"].write_text(
            (
                "def alpha_fn(value):\n    return value\n"
                "def beta_fn(value):\n    return value\n"
                "def gamma_fn(value):\n    return value\n"
            ) * 20000,
            encoding="utf-8",
        )
        data = json.loads(box["registry"].read_text(encoding="utf-8"))
        row = data["profiles"][PROFILE]
        row.pop("requests", None)
        row["useful_ctx"] = row["ctx"]
        box["registry"].write_text(json.dumps(data), encoding="utf-8")
        done = _run(box["env"], "check", PROFILE)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "depth probe at 100000" in done.stdout
        tools = [json.loads(body) for body in box["server"].bodies if b"probe_ping" in body and b"tools" in body]
        assert tools
        assert tools[0]["tool_choice"] == "auto"
        assert tools[0]["max_tokens"] == 8512
        assert tools[0]["temperature"] == 0.6
        assert tools[0]["top_p"] == 0.95
        depths = [json.loads(body) for body in box["server"].bodies if b"QUESTIONS" in body]
        assert depths
        assert depths[0]["max_tokens"] == 8512
        assert depths[0]["temperature"] == 0.6
        assert depths[0]["top_p"] == 0.95
    finally:
        box["server"].close()


def test_a_failed_step_exits_nonzero_and_is_not_recorded_as_checked(tmp_path):
    box = _layout(tmp_path, mode="depth-fail", lock=_lock())
    try:
        done = _run(box["env"], "check", PROFILE)
        assert done.returncode != 0, done.stdout + done.stderr
        assert "check passed" not in done.stdout
        entry = next(iter(json.loads((box["data"] / "engines.lock.json").read_text(encoding="utf-8"))["checks"].values()))
        assert entry["status"] == "failed"
        assert entry["failing_step"]
        again = _run(box["env"], "serve", PROFILE)
        text = again.stdout + again.stderr
        assert again.returncode != 0, text
        assert "checked on" not in text
        assert "check failed" in text
    finally:
        box["server"].close()


def test_a_code_edit_that_never_ends_is_a_failed_step(tmp_path):
    box = _layout(tmp_path, mode="hang-code", lock=_lock())
    box["env"]["A770B_CHECK_HTTP_TIMEOUT"] = "1"
    try:
        done = _run(box["env"], "check", PROFILE, timeout=40)
        assert done.returncode == 1, done.stdout + done.stderr
        assert _failure_lines(done) == ["check failed: code-edit"]
        assert "Traceback" not in done.stderr
        assert "Traceback" not in done.stdout
        entry = next(iter(json.loads((box["data"] / "engines.lock.json").read_text(encoding="utf-8"))["checks"].values()))
        assert entry["status"] == "failed"
        assert entry["failing_step"] == "code-edit"
        log = box["serve_log"].read_text(encoding="utf-8")
        assert "start" in log and "stop" in log
    finally:
        box["server"].close()


def test_term_stops_the_running_step_and_the_server(tmp_path):
    box = _layout(tmp_path, mode="delay", lock=_lock())
    try:
        proc = subprocess.Popen(
            ["bash", str(LOCAL_BUILD), "check", PROFILE],
            cwd=ROOT,
            env=box["env"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if "start" in box["serve_log"].read_text(encoding="utf-8"):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        started = time.monotonic()
        os.kill(proc.pid, signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=5)
        assert time.monotonic() - started < 5
        assert proc.returncode == 143, stdout + stderr
        log = box["serve_log"].read_text(encoding="utf-8")
        assert "start" in log
        assert log.rindex("stop") > log.index("start")
    finally:
        box["server"].close()


def test_check_looks_for_a_server_after_the_card_lock(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    bind = Path(box["env"]["PATH"].split(":")[0])
    cid_file = tmp_path / "cid-armed"
    _script(
        bind / "flock",
        "#!/bin/bash\n"
        "case \" $* \" in\n"
        "  *\" -n \"*)\n"
        "    case \" $* \" in\n"
        f"      *\" 9 \"*) printf '%s\\n' cid-armed > {cid_file} ;;\n"
        "    esac\n"
        "    ;;\n"
        "esac\n"
        "exec /usr/bin/flock \"$@\"\n",
    )
    _script(
        bind / "docker",
        "#!/bin/bash\n"
        "printf '%s\\n' \"$*\" >> \"$DOCKER_LOG\"\n"
        "if [ \"$1\" = logs ]; then printf '%s\\n' 'offloaded 32/32 layers' 'verbosity = 4'; exit 0; fi\n"
        f"if [ \"$1\" = ps ]; then if [ -s {cid_file} ]; then printf '%s\\n' cid-armed; fi; exit 0; fi\n"
        "if [ \"$1\" = inspect ]; then exit 0; fi\n"
        "exit 0\n",
    )
    try:
        done = _run(box["env"], "check", PROFILE)
        assert done.returncode == 2, done.stdout + done.stderr
        assert "local-build.sh stop" in done.stderr
        log = box["serve_log"].read_text(encoding="utf-8")
        assert "start" not in log
        assert "stop" not in log
    finally:
        box["server"].close()


def test_override_runs_a_never_checked_differing_build(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    try:
        done = _run(box["env"], "serve", PROFILE, "--override-check")
        assert done.returncode == 0, done.stdout + done.stderr
        assert "override" in done.stdout
        assert "newer build b99999" in done.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def test_a_failed_check_of_the_measured_build_does_not_refuse(tmp_path):
    digest = hashlib.sha256(b"not-a-real-weight").hexdigest()
    key = f"a770|display|{PROFILE}|b10805|{digest}"
    lock = _lock("b10805", checks={
        key: {"status": "failed", "failing_step": "tool-call", "checked_at": "2026-01-01T00:00:00Z"},
    })
    box = _layout(tmp_path, lock=lock)
    try:
        done = _run(box["env"], "serve", PROFILE)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "check failed at tool-call" in done.stdout
        assert "start" in box["serve_log"].read_text(encoding="utf-8")
    finally:
        box["server"].close()


def _vllm_registry(box: dict, tmp_path: Path) -> None:
    models = Path(box["env"]["A770B_MODELS"])
    model = models / "tiny-vllm"
    model.mkdir()
    (model / "tokenizer.json").write_text("{}\n", encoding="utf-8")
    (model / "weights.bin").write_bytes(b"x")
    data = json.loads(box["registry"].read_text(encoding="utf-8"))
    row = json.loads(json.dumps(data["profiles"][PROFILE]))
    row["model"] = "tiny-vllm"
    row["engine"] = "vllm"
    row["backend"] = "vllm"
    row["extra"] = ""
    row.pop("sampling", None)
    row["reasoning"] = "off"
    row.pop("thinking", None)
    row["engine_tested"] = {"recipe": "vllm", "build": "b1"}
    row["requests"] = {
        "max_prompt_tokens": 400,
        "max_completion_tokens": 64,
        "length_stops": 0,
        "prefill_tps": 1,
        "decode_tps": 1,
        "source": "measured",
    }
    data["profiles"] = {"tiny-vllm": row}
    box["registry"].write_text(json.dumps(data), encoding="utf-8")
    lock = {
        "schema": 1,
        "recipes": {
            "vllm": {
                "active_build": "b1",
                "builds": {
                    "b1": {
                        "built_at": "2026-01-01T00:00:00Z",
                        "ca_refreshed": True,
                        "image_id": IMAGE,
                        "channel": "byo",
                    }
                },
            }
        },
        "accepted_engines": {},
        "checks": {},
    }
    (box["data"] / "engines.lock.json").write_text(json.dumps(lock), encoding="utf-8")
    bind = Path(box["env"]["PATH"].split(":")[0])
    _script(
        bind / "python3",
        "#!/bin/bash\n"
        "for arg in \"$@\"; do\n"
        "  case \"$arg\" in *vram.py*) exit 1 ;; esac\n"
        "done\n"
        "exec /usr/bin/python3 \"$@\"\n",
    )


def test_unavailable_vram_is_not_measured_when_readings_are_allowed(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    _vllm_registry(box, tmp_path)
    try:
        done = _run(box["env"], "check", "tiny-vllm")
        assert "post-load VRAM: not measured" in done.stdout, done.stdout + done.stderr
        assert "check failed at load" not in done.stderr
        entry = next(iter(json.loads((box["data"] / "engines.lock.json").read_text(encoding="utf-8"))["checks"].values()))
        assert entry.get("failing_step") != "load"
    finally:
        box["server"].close()


def test_unavailable_vram_fails_the_load_without_the_allowance(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    _vllm_registry(box, tmp_path)
    box["env"]["A770B_ALLOW_NO_NVTOP"] = "0"
    try:
        done = _run(box["env"], "check", "tiny-vllm")
        assert done.returncode == 1, done.stdout + done.stderr
        assert _failure_lines(done) == ["check failed: load"]
        assert "not measured" not in done.stdout
    finally:
        box["server"].close()


def test_status_and_menu_do_not_hash_a_weight(tmp_path):
    box = _layout(tmp_path, lock=_lock())
    try:
        status = _run(box["env"], "status")
        menu = _run(box["env"], "menu")
        assert status.returncode == 0, status.stdout + status.stderr
        assert menu.returncode == 0, menu.stdout + menu.stderr
        assert not (box["data"] / "model-hashes.json").exists()
        assert "newer build b99999" in status.stdout
    finally:
        box["server"].close()


def test_run_names_override_when_the_server_is_already_up(tmp_path):
    box = _layout(tmp_path, ps_cid="cid-live", lock=_lock())
    seat, brief = _seat(tmp_path)
    try:
        done = _run(box["env"], "run", str(seat), str(brief), "--profile", PROFILE)
        assert done.returncode == 2, done.stdout + done.stderr
        assert "--override-check" in done.stderr
        assert "stop" not in box["serve_log"].read_text(encoding="utf-8")
        assert "stop" not in box["docker_log"].read_text(encoding="utf-8")
        assert not (tmp_path / "opencode-home").exists()
    finally:
        box["server"].close()


def test_strata_tokenizer_args_prefers_env_then_eval_tokenizer_and_refuses_stub(tmp_path):
    import pytest
    sys.path.insert(0, str(ROOT / "harness"))
    import engine_check

    stub = tmp_path / "stub_tok"
    stub.mkdir()
    (stub / "vocab.json").write_text("{}", encoding="utf-8")
    (stub / "tokenizer.json").write_text(
        json.dumps({"model": "gpt2", "pre": "qwen4", "ignore_merges": True}),
        encoding="utf-8",
    )
    hf = tmp_path / "hf_tok"
    hf.mkdir()
    (hf / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}), encoding="utf-8")
    env_hf = tmp_path / "env_hf_tok"
    env_hf.mkdir()
    (env_hf / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}), encoding="utf-8")

    cfg = tmp_path / "sample.strata.json"
    cfg.write_text(json.dumps({"tokenizer": str(stub)}), encoding="utf-8")
    row = {"engine": "strata", "model": str(cfg)}

    with pytest.raises(engine_check.StepFail, match="engine stub"):
        engine_check._tokenizer_args(row, {})

    assert engine_check._tokenizer_args(row, {"A770B_TOKENIZER_DIR": str(env_hf)}) == [
        "--tokenize", "openai", "--tokenizer", str(env_hf),
    ]

    cfg.write_text(json.dumps({"tokenizer": str(stub), "eval_tokenizer": str(hf)}), encoding="utf-8")
    assert engine_check._tokenizer_args(row, {}) == [
        "--tokenize", "openai", "--tokenizer", str(hf),
    ]
    assert engine_check._tokenizer_args(row, {"A770B_TOKENIZER_DIR": str(env_hf)}) == [
        "--tokenize", "openai", "--tokenizer", str(env_hf),
    ]
