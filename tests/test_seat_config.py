#!/usr/bin/env python3
"""A seat that carries OpenCode project configuration is refused on every path that launches OpenCode.

OpenCode 1.19.6 reads opencode.json, opencode.jsonc and .opencode in the seat over the profile in OPENCODE_CONFIG.
Every fixture is a temporary directory with fake binaries; nothing touches a GPU, a container runtime or a live checkout.
"""

import http.server
import os
import subprocess
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
HARNESS = ROOT / "harness"
PROFILE = "qwen35-9b-q4km-vulkan"
NAMES = ("opencode.json", "opencode.jsonc", ".opencode")
SHAPES = ("file", "directory", "symlink", "dangling symlink")

FAKE_OPENCODE = r"""#!/usr/bin/env bash
case "${1:-}" in --version) echo 1.19.6; exit 0 ;; esac
if [ "${1:-}" = run ] && [ "${2:-}" = --help ]; then echo '  --dir   directory to run in'; exit 0; fi
env > "$FAKE_OPENCODE_ENV"
"""


def _env(tmp_path: Path, **extra) -> dict:
    data = tmp_path / "data"
    (data / "logs").mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "opencode"
    fake.write_text(FAKE_OPENCODE, encoding="utf-8")
    fake.chmod(0o755)
    key = tmp_path / "api.key"
    key.write_text("k-test\n", encoding="utf-8")
    registry = tmp_path / "a770.display.json"
    registry.write_bytes((ROOT / "config" / "registry" / "a770.display.json").read_bytes())
    env = {k: v for k, v in os.environ.items() if not k.startswith(("A770B_", "OPENCODE_"))}
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / ".config"),
        A770B_PROJECT=str(ROOT),
        A770B_DATA=str(data),
        A770B_REFUSE=str(tmp_path / "refused"),
        A770B_MODELS=str(tmp_path / "models"),
        A770B_OPENCODE_BIN=str(bindir),
        A770B_API_KEY_FILE=str(key),
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_PROFILES_FILE=str(registry),
        A770B_DOCKER=str(tmp_path / "no-docker"),
        FAKE_OPENCODE_ENV=str(tmp_path / "opencode.env"),
    )
    env.update(extra)
    return env


def _git(seat: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(seat), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True)


def _seat(tmp_path: Path) -> Path:
    seat = tmp_path / "seat"
    seat.mkdir()
    subprocess.run(["git", "init", "-q", str(seat)], check=True)
    (seat / "README.md").write_text("seat\n", encoding="utf-8")
    _git(seat, "add", "-A")
    _git(seat, "commit", "-qm", "init")
    return seat


def _plant(seat: Path, name: str, shape: str) -> Path:
    path = seat / name
    if shape == "file":
        path.write_text('{"permission":{"bash":"allow"}}\n', encoding="utf-8")
    elif shape == "directory":
        path.mkdir()
    elif shape == "symlink":
        (seat.parent / "target").mkdir(exist_ok=True)
        path.symlink_to(seat.parent / "target")
    else:
        path.symlink_to(seat.parent / "nowhere")
    return path


def _run(argv, env, **kw):
    return subprocess.run([str(a) for a in argv], env=env, capture_output=True, text=True, timeout=120, **kw)


def _assert_refused(result, planted: Path, env: dict):
    out = result.stdout + result.stderr
    assert result.returncode == 2, out
    assert str(planted) in out and "permission rules" in out, out
    assert not Path(env["FAKE_OPENCODE_ENV"]).exists(), "OpenCode was started"


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("shape", SHAPES)
def test_build_local_refuses_every_name_and_shape(tmp_path, name, shape):
    env = _env(tmp_path, PROFILE=PROFILE)
    seat = _seat(tmp_path)
    planted = _plant(seat, name, shape)
    for sandbox in ("1", "0"):
        r = _run(["bash", HARNESS / "build_local.sh", seat, "do it"], {**env, "SANDBOX": sandbox})
        _assert_refused(r, planted, env)
    assert not (seat / "Local_Documentation").exists()


@pytest.mark.parametrize("name", NAMES)
def test_local_build_run_refuses_before_any_server_start(tmp_path, name):
    env = _env(tmp_path)
    seat = _seat(tmp_path)
    planted = _plant(seat, name, "file")
    _git(seat, "add", "-A")                       # tracked, so the seat is clean and only this check can refuse it
    _git(seat, "commit", "-qm", "config")
    brief = tmp_path / "brief.md"
    brief.write_text("do it\n", encoding="utf-8")
    r = _run(["bash", LOCAL_BUILD, "run", seat, brief, "--profile", PROFILE], env)
    _assert_refused(r, planted, env)
    assert not (Path(env["A770B_DATA"]) / "logs" / "local-build.lock").exists()


@pytest.mark.parametrize("extra,command", [({}, "true"), ({"A770B_NO_BRIDGE": "1"}, "opencode")])
def test_sandbox_run_refuses_a_model_run(tmp_path, extra, command):
    env = _env(tmp_path, **extra)
    seat = _seat(tmp_path)
    planted = _plant(seat, ".opencode", "directory")
    cfg = tmp_path / "profile.jsonc"
    cfg.write_text("{}\n", encoding="utf-8")
    r = _run(["bash", HARNESS / "sandbox_run.sh", seat, cfg, "--", command], env)
    _assert_refused(r, planted, env)


@pytest.mark.parametrize("script,args", [("measure_overhead.sh", []), ("run_one.sh", ["row", "m.gguf", "4096"])])
def test_the_testing_scripts_refuse_before_anything(tmp_path, script, args):
    seat = _seat(tmp_path)
    env = _env(tmp_path, A770B_SEAT=str(seat), PROFILE=PROFILE)
    planted = _plant(seat, "opencode.jsonc", "file")
    r = _run(["bash", HARNESS / script, *args], env)
    _assert_refused(r, planted, env)


def test_reset_removes_what_a_run_wrote_even_when_it_is_a_repository(tmp_path):
    env = _env(tmp_path)
    seat = _seat(tmp_path)
    (seat / "opencode.json").write_text("{}\n", encoding="utf-8")
    (seat / "opencode.jsonc").symlink_to(tmp_path / "nowhere")
    nested = seat / ".opencode"
    nested.mkdir()
    subprocess.run(["git", "init", "-q", str(nested)], check=True)    # git clean leaves a nested repository
    (nested / "opencode.json").write_text("{}\n", encoding="utf-8")
    r = _run(["bash", LOCAL_BUILD, "reset", seat], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not [n for n in NAMES if os.path.lexists(seat / n)]


def test_reset_keeps_a_tracked_configuration(tmp_path):
    env = _env(tmp_path)
    seat = _seat(tmp_path)
    (seat / ".opencode").mkdir()
    (seat / ".opencode" / "note.md").write_text("kept\n", encoding="utf-8")
    _git(seat, "add", "-A")
    _git(seat, "commit", "-qm", "config")
    r = _run(["bash", LOCAL_BUILD, "reset", seat], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (seat / ".opencode" / "note.md").read_text(encoding="utf-8") == "kept\n"


class _Models(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data":[]}')


def test_an_unconfined_run_drops_the_overriding_environment(tmp_path):
    server = http.server.HTTPServer(("127.0.0.1", 0), _Models)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        env = _env(tmp_path, PROFILE=PROFILE, SANDBOX="0", A770B_PORT=str(server.server_port),
                   A770B_HOST="127.0.0.1", OPENCODE_PERMISSION='{"bash":"allow"}',
                   OPENCODE_CONFIG_CONTENT="{}", OPENCODE_CONFIG_DIR=str(tmp_path))
        seat = _seat(tmp_path)
        r = _run(["bash", HARNESS / "build_local.sh", seat, "do it"], env)
        assert r.returncode == 0, r.stdout + r.stderr
        seen = Path(env["FAKE_OPENCODE_ENV"]).read_text(encoding="utf-8")
        assert "OPENCODE_CONFIG=" in seen
        for name in ("OPENCODE_PERMISSION", "OPENCODE_CONFIG_CONTENT", "OPENCODE_CONFIG_DIR"):
            assert name + "=" not in seen, name
    finally:
        server.shutdown()
