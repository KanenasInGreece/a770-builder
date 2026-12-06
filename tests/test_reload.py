#!/usr/bin/env python3
"""Tests for reload refuse / cost / rollback decisions.

Helper tests drive harness/live_backend.py. Wiring tests drive serve() in
skills/local-build/scripts/local-build.sh with A770B_DATA in a temp dir and a
stub SERVE that does not start llama-server, bind a GPU, or open the card.
Those wiring tests fail if the bash reload branch is deleted while the Python
helpers stay.
"""

import copy
import importlib.util
import json
import os
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIVE_BACKEND_PY = ROOT / "harness" / "live_backend.py"
LOCAL_BUILD_SH = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
SERVE_COMPOSE_SH = ROOT / "harness" / "serve_compose.sh"
OVERRIDE_PY = ROOT / "harness" / "compose_override.py"
PROFILES_JSON = ROOT / "config" / "registry" / "a770.display.json"

BUSY = "reload refused: the server is busy"
REMOTE = "reload refused: remote URL cannot switch backend"
SENTENCE = (
    "reload: stop the live backend, start sycl, load Qwen3.5-9B-Q4_K_M.gguf"
)
QWEN = "Qwen3.5-9B-Q4_K_M.gguf"

STUB_SERVE = r"""#!/usr/bin/env bash
set -u
log="${SERVE_LOG:?}"
if [ "$1" = start ]; then
  printf 'start profile=%s card=%s backend=%s mode=%s\n' \
    "${A770B_LIVE_PROFILE-}" "${A770B_LIVE_CARD-}" \
    "${A770B_LIVE_BACKEND-}" "${A770B_LIVE_MODE-}" >> "$log"
else
  printf '%s\n' "$1" >> "$log"
fi
case "$1" in
  stop) exit 0 ;;
  start)
    if [ "${SERVE_FAIL_START:-0}" = 1 ]; then exit 1; fi
    exit 0
    ;;
  health)
    exec bash "${A770B_PROJECT:?}/harness/serve_compose.sh" health
    ;;
  signature)
    exec bash "${A770B_PROJECT:?}/harness/serve_compose.sh" "$@"
    ;;
  *) exit 2 ;;
esac
"""


def _module():
    spec = importlib.util.spec_from_file_location("live_backend", LIVE_BACKEND_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


live_backend = _module()


def test_reload_blocked_when_lock_held():
    assert live_backend.reload_blocked(True, False) == BUSY


def test_reload_blocked_when_run_pid_alive():
    assert live_backend.reload_blocked(False, True) == BUSY


def test_reload_blocked_when_neither_is_none():
    assert live_backend.reload_blocked(False, False) is None


def test_reload_sentence_for_sycl_qwen():
    assert live_backend.reload_sentence("sycl", "Qwen3.5-9B-Q4_K_M.gguf") == SENTENCE


def test_remote_cannot_switch_non_loopback():
    assert live_backend.remote_cannot_switch("10.0.0.1") is True


def test_remote_cannot_switch_loopback():
    assert live_backend.remote_cannot_switch("127.0.0.1") is False


class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}\n')

    def log_message(self, *_args):
        return


@pytest.fixture
def live_pid():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait()


def _chmod_x(path: Path) -> Path:
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _write_docker_stub(path: Path) -> None:
    path.write_text(
        "#!/usr/bin/env bash\n"
        "case \" $* \" in\n"
        "  *\" ps -q \"*)\n"
        "    if [ \"${SERVE_PS_FAIL:-0}\" = 1 ]; then exit 1; fi\n"
        "    if [ \"${SERVE_PS_TWO:-0}\" = 1 ]; then printf '%s\\n' cid123; printf '%s\\n' cid456; exit 0; fi\n"
        "    if [ \"${SERVE_CONTAINER_UP:-0}\" = 1 ]; then printf '%s\\n' cid123; fi\n"
        "    exit 0 ;;\n"
        "  *\" image inspect \"*)\n"
        "    printf '%s\\n' \"${SERVE_IMAGE_ID:-sha256:same}\"\n"
        "    exit 0 ;;\n"
        "  *\" inspect \"*)\n"
        "    case \" $* \" in\n"
        "      *.Image*) printf '%s\\n' \"${SERVE_CONTAINER_IMAGE:-sha256:same}\" ;;\n"
        "      *State.Pid*) printf '%s\\n' \"${SERVE_INSPECT_PID:-}\" ;;\n"
        "      *config_files*)\n"
        "        if [ -n \"${SERVE_CONFIG_FILES+x}\" ]; then printf '%s\\n' \"$SERVE_CONFIG_FILES\"\n"
        "        else printf '%s\\n' \"$A770B_COMPOSE_FILE\"; fi ;;\n"
        "    esac\n"
        "    exit 0 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    _chmod_x(path)


def _registry_with_sycl(path: Path) -> Path:
    data = json.loads(PROFILES_JSON.read_text(encoding="utf-8"))
    row = copy.deepcopy(data["profiles"]["qwen35-9b-q4km-vulkan"])
    row["backend"] = "sycl"
    # The copied recipe names vulkan, so a sycl row must not keep it.
    row.pop("engine_tested", None)
    data["profiles"]["qwen35-9b-q4km-sycl"] = row
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _write_models(models: Path, registry: Path) -> None:
    data = json.loads(registry.read_text(encoding="utf-8"))
    models.mkdir(parents=True, exist_ok=True)
    for prof in data["profiles"].values():
        (models / prof["model"]).write_text("dummy\n", encoding="utf-8")


def _serve_env(tmp_path: Path, *, fail_start: bool = False) -> dict:
    data = tmp_path / "data"
    models = tmp_path / "models"
    xdg = tmp_path / "xdg"
    logs = data / "logs"
    logs.mkdir(parents=True)
    xdg.mkdir()
    registry = _registry_with_sycl(tmp_path / "profiles.json")
    _write_models(models, registry)
    stub = tmp_path / "stub-serve.sh"
    stub.write_text(STUB_SERVE, encoding="utf-8")
    _chmod_x(stub)
    llama = tmp_path / "llama-server"
    llama.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    _chmod_x(llama)
    serve_log = tmp_path / "serve.log"
    serve_log.write_text("", encoding="utf-8")
    docker = tmp_path / "docker"
    _write_docker_stub(docker)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("A770B_") and k != "GGML_VK_DISABLE_COOPMAT"
    }
    env.update(
        A770B_PROJECT=str(ROOT),
        A770B_DATA=str(data),
        A770B_MODELS=str(models),
        A770B_REFUSE="/nonexistent",
        A770B_CARD_MODE="display",
        A770B_PROFILES_FILE=str(registry),
        A770B_SERVE="compose",   # a sycl row is container-only; the reload tests drive a sycl profile
        A770B_HOST="127.0.0.1",
        A770B_PORT="9",
        A770B_LLAMA_BIN=str(llama),
        A770B_API_KEY_FILE=str(xdg / "api.key"),
        A770B_ALLOW_NO_NVTOP="1",
        A770B_LLAMA_IMAGE="example.invalid/llama:test",
        A770B_DOCKER=str(docker),
        A770B_COMPOSE_PROJECT="seat-test",
        XDG_CONFIG_HOME=str(xdg),
        SERVE=str(stub),
        SERVE_LOG=str(serve_log),
        SERVE_FAIL_START="1" if fail_start else "0",
        SERVE_CONTAINER_UP="0",
    )
    return env


def _write_live_sidecar(env: dict, pid: int) -> None:
    logs = Path(env["A770B_DATA"]) / "logs"
    live_backend.write(
        str(logs / "live-backend.json"),
        {
            "card": "a770",
            "backend": "vulkan",
            "mode": "display",
            "model": QWEN,
            "profile": "qwen35-9b-q4km-vulkan",
            "pid": pid,
        },
    )
    (logs / "llamacpp-a770.pid").write_text(f"{pid}\n", encoding="utf-8")


def _run_serve(env: dict, profile: str, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(LOCAL_BUILD_SH), "serve", profile],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env,
        timeout=timeout,
    )


def _log_lines(env: dict) -> list[str]:
    path = Path(env["SERVE_LOG"])
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def test_serve_busy_reload_prints_busy_and_does_not_stop(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    run_sh = tmp_path / "sandbox_run.sh"
    run_sh.write_text("#!/usr/bin/env bash\nsleep 60\n", encoding="utf-8")
    busy = subprocess.Popen(
        ["timeout", "60", "bash", str(run_sh)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        (Path(env["A770B_DATA"]) / "logs" / "run.pid").write_text(
            f"{busy.pid}\n", encoding="utf-8"
        )
        result = _run_serve(env, "qwen35-9b-q4km-sycl")
    finally:
        busy.kill()
        busy.wait()
    assert BUSY in result.stdout
    assert result.returncode != 0
    lines = _log_lines(env)
    assert "stop" not in lines
    assert not any(line.startswith("start ") for line in lines)


def test_serve_remote_backend_switch_refuses_and_does_not_stop(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    env["A770B_HOST"] = "10.0.0.1"
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    result = _run_serve(env, "qwen35-9b-q4km-sycl")
    assert REMOTE in result.stdout
    assert result.returncode != 0
    lines = _log_lines(env)
    assert "stop" not in lines
    assert not any(line.startswith("start ") for line in lines)


def test_serve_failed_reload_stops_before_starting_the_old_profile(tmp_path, live_pid):
    env = _serve_env(tmp_path, fail_start=True)
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    result = _run_serve(env, "qwen35-9b-q4km-sycl")
    assert "reload failed: rolling back to qwen35-9b-q4km-vulkan" in result.stdout
    assert "rollback failed: server is down" in result.stdout
    assert result.returncode != 0
    lines = _log_lines(env)
    i_new = next(
        i for i, line in enumerate(lines)
        if line.startswith("start ") and "profile=qwen35-9b-q4km-sycl" in line
    )
    i_old = next(
        i for i, line in enumerate(lines)
        if line.startswith("start ") and "profile=qwen35-9b-q4km-vulkan " in line
    )
    assert i_old > i_new
    assert any(lines[i] == "stop" for i in range(i_new + 1, i_old))
    assert "stop" in lines[i_old + 1 :]


def test_serve_exports_live_identity_on_successful_stub_start(tmp_path):
    env = _serve_env(tmp_path)
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    starts = [line for line in _log_lines(env) if line.startswith("start ")]
    assert starts
    last = starts[-1]
    assert "card=a770" in last
    assert "backend=vulkan" in last
    assert "mode=display" in last
    assert "profile=qwen35-9b-q4km-vulkan" in last


def _sidecar(env: dict, pid: int) -> Path:
    path = Path(env["A770B_DATA"]) / "logs" / "live-backend.json"
    live_backend.write(
        str(path),
        {
            "card": "a770",
            "backend": "vulkan",
            "mode": "display",
            "model": QWEN,
            "profile": "qwen35-9b-q4km-vulkan",
            "pid": pid,
        },
    )
    return path


def test_serve_refuses_a_running_container_when_the_pidfile_is_missing(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    env["SERVE_CONTAINER_UP"] = "1"
    sidecar = _sidecar(env, live_pid)
    result = _run_serve(env, "qwen35-9b-q4km-vulkan")
    assert result.returncode != 0
    assert "serve refused: the container is running and the pidfile is missing" in result.stdout
    assert sidecar.is_file()
    lines = _log_lines(env)
    assert "stop" not in lines
    assert not any(line.startswith("start ") for line in lines)


def test_serve_refuses_when_the_matching_server_does_not_answer_health(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    sidecar = Path(env["A770B_DATA"]) / "logs" / "live-backend.json"
    result = _run_serve(env, "qwen35-9b-q4km-vulkan")
    assert result.returncode != 0
    assert "serve refused: 127.0.0.1:9 did not answer /health" in result.stdout
    assert sidecar.is_file()
    lines = _log_lines(env)
    assert "stop" not in lines
    assert not any(line.startswith("start ") for line in lines)


def test_serve_does_not_keep_a_health_answer_with_no_project_container(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert "already up" not in result.stdout
    assert "not this project's container" in result.stdout


def test_serve_does_not_keep_when_two_project_containers_are_up(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    env["SERVE_CONTAINER_UP"] = "1"
    env["SERVE_PS_TWO"] = "1"
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert "already up" not in result.stdout
    assert "could not be read" in result.stdout


def test_serve_restarts_when_the_running_image_is_not_the_pinned_one(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    env["A770B_LLAMA_IMAGE"] = "example.invalid/llama:pinned"
    env["SERVE_CONTAINER_UP"] = "1"
    env["SERVE_CONTAINER_IMAGE"] = "sha256:old"
    env["SERVE_IMAGE_ID"] = "sha256:new"
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "not the pinned image" in result.stdout
    assert "already up" not in result.stdout
    lines = _log_lines(env)
    assert "stop" in lines
    assert any(line.startswith("start ") for line in lines)


def test_serve_keeps_a_container_whose_image_is_the_one_the_gate_resolved(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    env["SERVE_CONTAINER_UP"] = "1"
    env["SERVE_CONTAINER_IMAGE"] = "sha256:same"
    env["SERVE_IMAGE_ID"] = "sha256:same"
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "already up" in result.stdout
    lines = _log_lines(env)
    assert "stop" not in lines


def test_serve_does_not_keep_a_container_when_docker_ps_fails(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    env["SERVE_CONTAINER_UP"] = "1"
    env["SERVE_PS_FAIL"] = "1"
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert "already up" not in result.stdout
    assert "could not be read" in result.stdout


def test_serve_does_not_keep_a_refused_trust_image(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    refused = (
        "ghcr.io/ggml-org/llama.cpp@sha256:"
        "33ed2a8936e94ac893a50eed3d2958141d352198233d107e58c1c7ee3b96a9b4"
    )
    env["A770B_LLAMA_IMAGE"] = refused
    env["SERVE_CONTAINER_UP"] = "1"
    env["SERVE_CONTAINER_IMAGE"] = (
        "sha256:33ed2a8936e94ac893a50eed3d2958141d352198233d107e58c1c7ee3b96a9b4"
    )
    env["SERVE_IMAGE_ID"] = env["SERVE_CONTAINER_IMAGE"]
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    _write_live_sidecar(env, live_pid)
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert "already up" not in result.stdout
    assert "emSign ECC Root CA - G3" in result.stderr


def test_serve_with_no_container_and_no_pidfile_still_starts(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    sidecar = _sidecar(env, live_pid)
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert sidecar.is_file()
    lines = _log_lines(env)
    assert "stop" in lines
    assert any(line.startswith("start ") for line in lines)


def _bash_unquote(word: str) -> str:
    result = subprocess.run(
        ["bash", "-c", 'eval "v=$1"; printf %s "$v"', "bash", word],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _candidate_signature_row(env: dict) -> dict:
    """Candidate fields serve() reads from the environment. Not a registry row."""
    return {
        "model": env.get("A770B_CANDIDATE_MODEL") or "",
        "ctx": env.get("A770B_CANDIDATE_CTX") or "",
        "kv": env.get("A770B_CANDIDATE_KV") or "",
        "kv_v": env.get("A770B_CANDIDATE_KV_V") or env.get("A770B_CANDIDATE_KV") or "",
        "extra": env.get("A770B_CANDIDATE_EXTRA") or "",
        "backend": env.get("A770B_CANDIDATE_BACKEND") or "",
        "reasoning": env.get("A770B_CANDIDATE_REASONING") or "",
        "quant": env.get("A770B_CANDIDATE_QUANT") or "",
        "tool_parser": env.get("A770B_CANDIDATE_TOOL_PARSER") or "",
        "reasoning_parser": env.get("A770B_CANDIDATE_REASONING_PARSER") or "",
    }


def _signature_call(env: dict, profile: str = "qwen35-9b-q4km-vulkan"):
    """The env and argv serve() passes to serve_compose.sh signature for this profile."""
    if profile == "candidate":
        row = _candidate_signature_row(env)
    else:
        row = json.loads(Path(env["A770B_PROFILES_FILE"]).read_text(encoding="utf-8"))["profiles"][profile]
    thinking = row.get("thinking") or {}
    preserve = thinking.get("preserve")
    model = str(row["model"])
    if profile == "candidate" and model.startswith("/"):
        gguf = model
    else:
        gguf = str(Path(env["A770B_MODELS"]) / model)
    ctx = str(row["ctx"])
    extra = str(row.get("extra") or "").split()
    sig_env = dict(env)
    io_val = row.get("image_options")
    io_json = (
        json.dumps(io_val, sort_keys=True, separators=(",", ":"))
        if isinstance(io_val, dict)
        else ""
    )
    sig_env.update(
        A770B_SERVED_BACKEND=str(row.get("backend") or "vulkan"),
        A770B_IMAGE_OPTIONS=io_json,
        KV_K=str(row.get("kv") or ""),
        KV_V=str(row.get("kv_v", row.get("kv") or "")),
        REASONING=str(row.get("reasoning") or ""),
        QUANT=str(row.get("quant") or "") if row.get("backend") in ("vllm", "sglang") else "",
        TOOL_PARSER=str(row.get("tool_parser") or ""),
        REASONING_PARSER=str(row.get("reasoning_parser") or ""),
        THINKING_MODE=str(thinking.get("mode") or ""),
        THINKING_EFFORT=str(thinking.get("effort") or ""),
        THINKING_BUDGET="" if thinking.get("budget") is None else str(thinking.get("budget")),
        THINKING_BUDGET_MESSAGE=str(thinking.get("budget_message") or ""),
        THINKING_PRESERVE=("true" if preserve else "false") if isinstance(preserve, bool) else "",
    )
    return sig_env, gguf, ctx, extra


def _run_serve_compose(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), *args],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env,
    )


def _write_mark_and_override(env: dict, profile: str = "qwen35-9b-q4km-vulkan") -> str:
    """Write matching mark and compose-argv.override.json for profile; return signature hex."""
    logs = Path(env["A770B_DATA"]) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    sig_env, gguf, ctx, extra = _signature_call(env, profile)
    signature = _run_serve_compose(sig_env, "signature", gguf, ctx, *extra)
    assert signature.returncode == 0, signature.stdout + signature.stderr
    sig_lines = signature.stdout.splitlines()
    assert len(sig_lines) == 2 and sig_lines[0] == ctx and sig_lines[1]
    (logs / "llamacpp-a770.model").write_text(
        gguf + "\n" + sig_lines[0] + "\n" + sig_lines[1] + "\n",
        encoding="utf-8",
    )
    plan = _run_serve_compose(sig_env, "plan", gguf, ctx, *extra)
    assert plan.returncode == 0, plan.stdout + plan.stderr
    entrypoint = ""
    env_pairs = []
    argv = []
    for line in plan.stdout.splitlines():
        if line.startswith("entrypoint: "):
            entrypoint = line[len("entrypoint: "):]
        elif line.startswith("env: "):
            env_pairs.append(line[len("env: "):])
        elif line.startswith("argv: "):
            argv.append(_bash_unquote(line[len("argv: "):]))
    override = logs / "compose-argv.override.json"
    cmd = [sys.executable, str(OVERRIDE_PY), "--out", str(override)]
    if entrypoint:
        cmd.extend(["--entrypoint", entrypoint])
    for pair in env_pairs:
        cmd.extend(["--env", pair])
    cmd.append("--")
    cmd.extend(argv)
    written = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert written.returncode == 0, written.stderr
    spec = importlib.util.spec_from_file_location("compose_override", OVERRIDE_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    document = json.loads(override.read_text(encoding="utf-8"))
    assert mod.llama_service_signature(document["services"]["llama"]) == sig_lines[1]
    return sig_lines[1]


def _ready_marked_server(env: dict, live_pid: int, profile: str = "qwen35-9b-q4km-vulkan"):
    """Pidfile, mark, and override matching signature, plus a container inspect.

    The sidecar is not claimed to name this pid.
    """
    logs = Path(env["A770B_DATA"]) / "logs"
    (logs / "llamacpp-a770.pid").write_text(f"{live_pid}\n", encoding="utf-8")
    _write_mark_and_override(env, profile)
    env["SERVE_CONTAINER_UP"] = "1"
    env["SERVE_INSPECT_PID"] = str(live_pid)
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def test_serve_keeps_a_ready_server_when_the_sidecar_is_missing(tmp_path, live_pid):
    """The ladder's load leaves a pidfile and a mark and no sidecar. serve() must not start again."""
    env = _serve_env(tmp_path)
    httpd, thread = _ready_marked_server(env, live_pid)
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "already up" in result.stdout
    lines = _log_lines(env)
    assert "stop" not in lines
    assert not any(line.startswith("start ") for line in lines)
    sidecar = json.loads(
        (Path(env["A770B_DATA"]) / "logs" / "live-backend.json").read_text(encoding="utf-8")
    )
    assert sidecar["model"] == QWEN
    assert sidecar["backend"] == "vulkan"
    assert sidecar["profile"] == "qwen35-9b-q4km-vulkan"
    assert sidecar["pid"] == live_pid


CANDIDATE_GGUF = "bare-candidate.gguf"
CANDIDATE_CTX = "4096"
CANDIDATE_CARD = "b70"
CANDIDATE_MODE = "inference"
CANDIDATE_BACKEND = "sycl"


def _arm_candidate(env: dict) -> None:
    """Export the ephemeral profile so env.sh's ${VAR:=…} assignments leave it in place."""
    data = json.loads(Path(env["A770B_PROFILES_FILE"]).read_text(encoding="utf-8"))
    names = list(data["profiles"])
    if "candidate" not in names:
        names.append("candidate")
    env["A770B_PROFILES"] = " ".join(names)
    (Path(env["A770B_MODELS"]) / CANDIDATE_GGUF).write_text("dummy\n", encoding="utf-8")
    env.update(
        A770B_CANDIDATE_MODEL=CANDIDATE_GGUF,
        A770B_CANDIDATE_CTX=CANDIDATE_CTX,
        A770B_CANDIDATE_KV="q8_0",
        A770B_CANDIDATE_KV_V="q8_0",
        A770B_CANDIDATE_REASONING="off",
        A770B_CANDIDATE_CARD=CANDIDATE_CARD,
        A770B_CANDIDATE_MODE=CANDIDATE_MODE,
        A770B_CANDIDATE_BACKEND=CANDIDATE_BACKEND,
    )


def test_serve_keeps_a_ready_candidate_when_the_sidecar_is_missing(tmp_path, live_pid):
    """No registry row. The keep writes the sidecar from the candidate card, mode and backend."""
    env = _serve_env(tmp_path)
    _arm_candidate(env)
    httpd, thread = _ready_marked_server(env, live_pid, "candidate")
    try:
        result = _run_serve(env, "candidate", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "already up" in result.stdout
    lines = _log_lines(env)
    assert "stop" not in lines
    assert not any(line.startswith("start ") for line in lines)
    sidecar = json.loads(
        (Path(env["A770B_DATA"]) / "logs" / "live-backend.json").read_text(encoding="utf-8")
    )
    assert sidecar["profile"] == "candidate"
    assert sidecar["card"] == CANDIDATE_CARD
    assert sidecar["mode"] == CANDIDATE_MODE
    assert sidecar["backend"] == CANDIDATE_BACKEND
    assert sidecar["model"] == CANDIDATE_GGUF
    assert sidecar["pid"] == live_pid
    mark = (Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.model").read_text(encoding="utf-8").splitlines()
    assert mark[0].endswith("/" + CANDIDATE_GGUF)
    assert mark[1] == CANDIDATE_CTX


def test_serve_does_not_keep_a_ready_candidate_when_the_card_is_empty(tmp_path, live_pid):
    """The same ready server is not kept when the candidate card is empty."""
    env = _serve_env(tmp_path)
    _arm_candidate(env)
    httpd, thread = _ready_marked_server(env, live_pid, "candidate")
    env.pop("A770B_CANDIDATE_CARD", None)
    try:
        result = _run_serve(env, "candidate", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert "already up" not in result.stdout
    assert not (Path(env["A770B_DATA"]) / "logs" / "live-backend.json").is_file()
    lines = _log_lines(env)
    assert "stop" in lines
    assert "start profile=candidate card= backend=sycl mode=inference" in lines


def test_serve_keeps_a_ready_server_when_the_sidecar_names_an_older_pid(tmp_path, live_pid):
    """A sidecar from the previous server must not reload the container the pidfile names now."""
    env = _serve_env(tmp_path)
    live_backend.write(
        str(Path(env["A770B_DATA"]) / "logs" / "live-backend.json"),
        {
            "card": "a770",
            "backend": "vulkan",
            "mode": "display",
            "model": "not-this.gguf",
            "profile": "qwen35-9b-q4km-vulkan",
            "pid": 1,
        },
    )
    httpd, thread = _ready_marked_server(env, live_pid)
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "already up" in result.stdout
    assert "reload:" not in result.stdout
    lines = _log_lines(env)
    assert "stop" not in lines
    assert not any(line.startswith("start ") for line in lines)
    sidecar = json.loads(
        (Path(env["A770B_DATA"]) / "logs" / "live-backend.json").read_text(encoding="utf-8")
    )
    assert sidecar["model"] == QWEN
    assert sidecar["pid"] == live_pid


def test_serve_restarts_when_the_mark_matches_but_the_envelope_does_not(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    httpd, thread = _ready_marked_server(env, live_pid)
    env["SERVE_CONFIG_FILES"] = "/not/the/envelope.yaml"
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "already up" not in result.stdout
    lines = _log_lines(env)
    assert "stop" in lines
    assert any(line.startswith("start ") for line in lines)


def test_serve_does_not_keep_a_different_file_of_the_same_base_name(tmp_path, live_pid):
    """A ready server whose mark resolves to another file is not already this profile's weights."""
    env = _serve_env(tmp_path)
    httpd, thread = _ready_marked_server(env, live_pid)
    other = tmp_path / "other-weights"
    other.mkdir()
    copy = other / QWEN
    copy.write_text("other\n", encoding="utf-8")
    env["A770B_SWITCH"] = "ask"
    env["A770B_QWEN35_9B_Q4KM_VULKAN_MODEL"] = str(copy)
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "already up" not in result.stdout
    assert "switch refused" in result.stderr
    assert str(copy) in result.stderr
    lines = _log_lines(env)
    assert not any(line.startswith("start ") for line in lines)


def test_serve_restarts_when_the_mark_context_differs(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    httpd, thread = _ready_marked_server(env, live_pid)
    mark = Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.model"
    mark_lines = mark.read_text(encoding="utf-8").splitlines()
    assert len(mark_lines) == 3
    mark_lines[1] = "1"
    mark.write_text("\n".join(mark_lines) + "\n", encoding="utf-8")
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "already up" not in result.stdout
    lines = _log_lines(env)
    assert "stop" in lines
    assert any(line.startswith("start ") for line in lines)


def test_serve_restarts_when_the_mark_hash_differs(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    httpd, thread = _ready_marked_server(env, live_pid)
    mark = Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.model"
    mark_lines = mark.read_text(encoding="utf-8").splitlines()
    assert len(mark_lines) == 3
    mark_lines[2] = "0" * 64
    mark.write_text("\n".join(mark_lines) + "\n", encoding="utf-8")
    try:
        result = _run_serve(env, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "already up" not in result.stdout
    lines = _log_lines(env)
    assert "stop" in lines
    assert any(line.startswith("start ") for line in lines)
