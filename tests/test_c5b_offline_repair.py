#!/usr/bin/env python3
"""Repair round for C5b: unconfined OpenCode must not fetch or replace itself, the matrix row gates first, and verify does not need the binary.

Every check runs the real script. The OpenCode binary is a fake that records the environment it was started with.
Nothing here touches a GPU, a container runtime, or a live checkout.
"""

import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "harness"
ENV_SH = HARNESS / "env.sh"
PROFILE = "qwen35-9b-q4km-vulkan"

# --version and `run --help` are the gate. A later invocation is the client start and records its environment.
_FAKE = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_OPENCODE_LOG"
case "${1:-}" in
  --version) printf '%s\n' '1.19.6'; exit 0 ;;
esac
if [ "${1:-}" = run ] && [ "${2:-}" = --help ]; then
  printf '%s\n' '  --dir   directory to run in'
  exit 0
fi
env > "$FAKE_OPENCODE_ENV"
exit 0
"""


class _Models(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data":[]}')


def _git(seat: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(seat), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
    )


def _seat(tmp_path: Path) -> Path:
    seat = tmp_path / "seat"
    seat.mkdir()
    subprocess.run(["git", "init", "-q", str(seat)], check=True)
    (seat / "README.md").write_text("seat\n", encoding="utf-8")
    (seat / "AGENTS.md").write_text("agents\n", encoding="utf-8")
    _git(seat, "add", "-A")
    _git(seat, "commit", "-qm", "init")
    return seat


def _env(tmp_path: Path, **extra) -> dict:
    data = tmp_path / "data"
    (data / "logs").mkdir(parents=True, exist_ok=True)
    (data / "results").mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "opencode"
    fake.write_text(_FAKE, encoding="utf-8")
    fake.chmod(0o755)
    key = tmp_path / "api.key"
    key.write_text("k-test\n", encoding="utf-8")
    key.chmod(0o600)
    registry = tmp_path / "a770.display.json"
    registry.write_bytes((ROOT / "config" / "registry" / "a770.display.json").read_bytes())
    cache = tmp_path / "uv-cache"
    cache.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("A770B_", "OPENCODE_"))}
    env.update(
        HOME=str(home),
        PATH=f"{bindir}:{os.environ['PATH']}",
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
        A770B_UV_CACHE=str(cache),
        A770B_DOCKER=str(tmp_path / "no-docker"),
        FAKE_OPENCODE_ENV=str(tmp_path / "opencode.env"),
        FAKE_OPENCODE_LOG=str(tmp_path / "opencode.log"),
        # A caller that turns the switches off must still lose: the start forces both on.
        OPENCODE_DISABLE_MODELS_FETCH="0",
        OPENCODE_DISABLE_AUTOUPDATE="0",
    )
    env.update(extra)
    return env


def _run(argv, env) -> subprocess.CompletedProcess:
    return subprocess.run([str(a) for a in argv], env=env, capture_output=True, text=True, timeout=120)


def _assert_offline_client(env: dict) -> None:
    lines = Path(env["FAKE_OPENCODE_ENV"]).read_text(encoding="utf-8").splitlines()
    got = dict(line.split("=", 1) for line in lines if "=" in line)
    assert got.get("OPENCODE_DISABLE_MODELS_FETCH") == "1"
    assert got.get("OPENCODE_DISABLE_AUTOUPDATE") == "1"


@pytest.fixture
def models_server():
    server = HTTPServer(("127.0.0.1", 0), _Models)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()


def test_unconfined_build_sets_fetch_and_autoupdate_off(tmp_path, models_server):
    env = _env(
        tmp_path,
        PROFILE=PROFILE,
        SANDBOX="0",
        A770B_PORT=str(models_server.server_port),
        A770B_HOST="127.0.0.1",
    )
    seat = _seat(tmp_path)
    result = _run(["bash", HARNESS / "build_local.sh", seat, "do it"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_offline_client(env)
    rendered = Path(env["A770B_DATA"]) / "logs" / f"opencode.{PROFILE}.jsonc"
    assert '"autoupdate": false' in rendered.read_text(encoding="utf-8")


def test_measure_overhead_sets_fetch_and_autoupdate_off(tmp_path):
    env = _env(tmp_path, A770B_SEAT=str(tmp_path / "seat"))
    seat = _seat(tmp_path)
    env["A770B_SEAT"] = str(seat)
    (Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.log").write_text("", encoding="utf-8")
    result = _run(["bash", HARNESS / "measure_overhead.sh"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_offline_client(env)
    rendered = Path(env["A770B_DATA"]) / "logs" / "opencode.overhead.jsonc"
    assert '"autoupdate": false' in rendered.read_text(encoding="utf-8")


def test_version_probe_environment_is_recorded(tmp_path):
    """The real version check must pass both switches into the binary, even when the caller set them to 0."""
    env = _env(tmp_path)
    # Replace the fake so --version records the environment instead of exiting first.
    bindir = Path(env["A770B_OPENCODE_BIN"])
    (bindir / "opencode").write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$*" >> "$FAKE_OPENCODE_LOG"\n'
        'env > "$FAKE_OPENCODE_ENV"\n'
        'if [ "${1:-}" = --version ]; then printf \'%s\\n\' 1.19.6; exit 0; fi\n'
        'if [ "${1:-}" = run ] && [ "${2:-}" = --help ]; then printf \'%s\\n\' \'  --dir   directory to run in\'; exit 0; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    (bindir / "opencode").chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", f'. "{ENV_SH}"; a770b_opencode_v1_ok'],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    _assert_offline_client(env)


def test_qualify_version_probe_sets_fetch_and_autoupdate_off(tmp_path):
    env = _env(tmp_path)
    bindir = Path(env["A770B_OPENCODE_BIN"])
    (bindir / "opencode").write_text(
        "#!/usr/bin/env bash\n"
        'env > "$FAKE_OPENCODE_ENV"\n'
        'if [ "${1:-}" = --version ]; then printf \'%s\\n\' 1.19.6; exit 0; fi\n'
        'if [ "${1:-}" = run ] && [ "${2:-}" = --help ]; then printf \'%s\\n\' \'  --dir   directory to run in\'; exit 0; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    (bindir / "opencode").chmod(0o755)
    env["PYTHONPATH"] = str(HARNESS)
    result = subprocess.run(
        ["python3", "-c", "import qualify_lib,sys; print(qualify_lib.opencode_version(sys.argv[1]))", str(ROOT)],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "1.19.6"
    _assert_offline_client(env)


def test_run_one_gates_before_the_server_and_before_moving_agents(tmp_path):
    seat = _seat(tmp_path)
    agents = (seat / "AGENTS.md").read_text(encoding="utf-8")
    serve_log = tmp_path / "serve.log"
    serve = tmp_path / "serve.sh"
    serve.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$*" >> "$SERVE_LOG"\n'
        "exit 1\n",
        encoding="utf-8",
    )
    serve.chmod(0o755)
    # OpenCode 2 fails the gate. The server and the rename must not have started.
    bindir = tmp_path / "bin"
    env = _env(
        tmp_path,
        A770B_SEAT=str(seat),
        PROFILE=PROFILE,
        A770B_SERVE_SCRIPT=str(serve),
        SERVE_LOG=str(serve_log),
    )
    (bindir / "opencode").write_text("#!/bin/sh\nprintf '%s\\n' '2.2.0'\nexit 0\n", encoding="utf-8")
    (bindir / "opencode").chmod(0o755)
    refused = _run(["bash", HARNESS / "run_one.sh", "row", "m.gguf", "4096"], env)
    assert refused.returncode == 2, refused.stdout + refused.stderr
    assert not serve_log.exists() or serve_log.read_text(encoding="utf-8") == ""
    assert (seat / "AGENTS.md").read_text(encoding="utf-8") == agents
    assert not (seat / "AGENTS.md.local-off").exists()

    # A qualified binary is asked before the server is. The rename is still ahead of that server.
    env = _env(
        tmp_path,
        A770B_SEAT=str(seat),
        PROFILE=PROFILE,
        A770B_SERVE_SCRIPT=str(serve),
        SERVE_LOG=str(serve_log),
    )
    serve_log.write_text("", encoding="utf-8")
    accepted = _run(["bash", HARNESS / "run_one.sh", "row", "m.gguf", "4096"], env)
    assert "bench failed" in accepted.stdout + accepted.stderr, accepted.stdout + accepted.stderr
    order = Path(env["FAKE_OPENCODE_LOG"]).read_text(encoding="utf-8")
    assert "--version" in order
    assert serve_log.read_text(encoding="utf-8") != ""
    assert (seat / "AGENTS.md").read_text(encoding="utf-8") == agents
    text = (HARNESS / "run_one.sh").read_text(encoding="utf-8")
    body = text.split("fi\n", 1)[1]
    gate = body.index("a770b_require_opencode_v1")
    assert gate < body.index("bench_model.sh")
    assert gate < body.index("AGENTS.md.local-off")


def test_verify_sandbox_does_not_start_or_require_opencode(tmp_path):
    env = _env(tmp_path, A770B_NO_BRIDGE="1")
    seat = _seat(tmp_path)
    cfg = tmp_path / "profile.jsonc"
    cfg.write_text("{}\n", encoding="utf-8")
    marker = seat / "ran"
    result = _run(
        ["bash", HARNESS / "sandbox_run.sh", seat, cfg, "--", "bash", "-c", "printf ran > ran-marker"],
        env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (seat / "ran-marker").read_text(encoding="utf-8") == "ran"
    assert not Path(env["FAKE_OPENCODE_LOG"]).exists()
    assert not marker.exists()

    # No binary at all: verify still runs the command.
    gone = _env(tmp_path, A770B_NO_BRIDGE="1", A770B_OPENCODE_BIN=str(tmp_path / "missing-oc"))
    gone["PATH"] = os.environ["PATH"]
    (tmp_path / "second").mkdir()
    seat2 = _seat(tmp_path / "second")
    result2 = _run(
        ["bash", HARNESS / "sandbox_run.sh", seat2, cfg, "--", "bash", "-c", "printf ran > ran-marker"],
        gone,
    )
    assert result2.returncode == 0, result2.stdout + result2.stderr
    assert (seat2 / "ran-marker").read_text(encoding="utf-8") == "ran"
