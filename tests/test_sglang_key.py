#!/usr/bin/env python3
"""SGLang is started with the server key, off every command line and out of every log, or not served at all.

A fake `sglang` package stands in for the server and a loopback stub for a running one; nothing touches a GPU or a
container runtime.
"""

import json
import os
import secrets
import signal
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import test_serve_compose as compose

ROOT = Path(__file__).resolve().parents[1]
LAUNCH = ROOT / "harness" / "sglang_launch.py"
CHECK = ROOT / "harness" / "sglang_key_check.py"
LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"

FAKE_SERVER = textwrap.dedent('''
    import argparse, multiprocessing, os, signal, subprocess, sys, time

    def worker(key):
        print("worker holds", key, flush=True)
        time.sleep(0.5)

    def clean(pid, key):
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            return key.encode() not in handle.read()

    def main():
        parser = argparse.ArgumentParser()
        parser.add_argument("--api-key")
        parser.add_argument("--mode", default="log")
        args = parser.parse_args()
        key = args.api_key
        if args.mode == "wait":
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(5))
            print("ready", flush=True)
            time.sleep(60)
        if args.mode == "orphan":
            subprocess.Popen(["sleep", "30"])
            print("left one behind")
            sys.exit(3)
        print(f"server_args=ServerArgs(api_key='{key}')")
        print("stderr", key, file=sys.stderr)
        sys.stdout.flush()
        os.write(1, ("split " + key[:7]).encode())
        time.sleep(0.5)
        os.write(1, (key[7:] + "\\n").encode())
        sys.stdout.write(f"progress {key}\\r")
        child = multiprocessing.get_context("spawn").Process(target=worker, args=(key,))
        child.start()
        print("command lines clean:", all(clean(p, key) for p in (os.getpid(), os.getppid(), child.pid)))
        child.join()
        sys.stdout.write(f"last words {key}")
        raise SystemExit(7)

    if __name__ == "__main__":
        main()
''')


def _package(tmp_path: Path, key: str):
    pkg = tmp_path / "pkg" / "sglang"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "launch_server.py").write_text(FAKE_SERVER, encoding="utf-8")
    key_file = tmp_path / "api.key"
    key_file.write_text(key + "\n", encoding="utf-8")
    return tmp_path / "pkg", dict(os.environ, A770B_SGLANG_KEY_FILE=str(key_file))


def _launch(cwd, env, *args):
    return subprocess.run([sys.executable, str(LAUNCH), "-m", "sglang.launch_server", *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=60)


def _key():
    return "a770b-" + secrets.token_hex(24)


def test_the_server_gets_the_key_and_neither_the_log_nor_a_command_line_shows_it(tmp_path):
    key = _key()
    cwd, env = _package(tmp_path, key)
    r = _launch(cwd, env)
    assert r.returncode == 7, r.stdout + r.stderr
    assert key not in r.stdout + r.stderr
    for line in ("server_args=ServerArgs(api_key='[api key redacted]')", "split [api key redacted]",
                 "progress [api key redacted]", "worker holds [api key redacted]", "last words [api key redacted]",
                 "command lines clean: True"):
        assert line in r.stdout, (line, r.stdout, r.stderr)
    assert "stderr [api key redacted]" in r.stderr


def test_a_stop_reaches_the_server_and_its_status_comes_back(tmp_path):
    cwd, env = _package(tmp_path, _key())
    p = subprocess.Popen([sys.executable, str(LAUNCH), "-m", "sglang.launch_server", "--mode", "wait"], cwd=cwd,
                         env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ready"
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=30) == 5
    finally:
        p.kill()


def test_a_process_left_behind_does_not_keep_the_launcher_alive(tmp_path):
    cwd, env = _package(tmp_path, _key())
    began = time.monotonic()
    r = _launch(cwd, env, "--mode", "orphan")
    assert r.returncode == 3 and "left one behind" in r.stdout, r.stdout + r.stderr
    assert time.monotonic() - began < 25


@pytest.mark.parametrize("content", ["", "short\n", "has a space in it\n"])
def test_no_server_without_a_usable_key(tmp_path, content):
    cwd, env = _package(tmp_path, _key())
    Path(env["A770B_SGLANG_KEY_FILE"]).write_text(content, encoding="utf-8")
    r = _launch(cwd, env)
    assert r.returncode == 2 and "sglang_launch:" in r.stderr and "server_args" not in r.stdout, r.stdout + r.stderr


@pytest.mark.parametrize("flag", ["--api-key", "--api-key=mine", "--admin-api-key", "--api", "--api=mine", "--ap",
                                  "--a=mine", "--admin", "--admin=mine", "--admin-api", "--admin-api-k=mine"])
def test_the_key_flag_is_not_taken_from_the_caller(tmp_path, flag):
    cwd, env = _package(tmp_path, _key())
    r = _launch(cwd, env, flag, "mine")
    assert r.returncode == 2 and "harness owns" in r.stderr, r.stdout + r.stderr


@pytest.mark.parametrize("flag", ["--attention-backend", "--allow-auto-truncate", "--admin-port", "--", "api"])
def test_other_flags_are_not_taken_for_a_key_flag(flag):
    sys.path.insert(0, str(LAUNCH.parent))
    try:
        from sglang_launch import names_a_key_flag
    finally:
        sys.path.pop(0)
    assert not names_a_key_flag(flag)


class _Server:
    """A running server as the check sees it. `hole` names the one thing it gets wrong."""

    def __init__(self, key: str, hole: str = "", port: int = 0):
        outer = self
        outer.paths = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _say(self, status, body=b"{}"):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _serve(self):
                outer.paths.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                token = self.headers.get("Authorization")
                if self.path == "/health":
                    return self._say(200, b'{"status":"ok"}')
                if self.path in ("/server_info", "/get_server_info"):
                    return self._say(200, json.dumps({"api_key": key if hole == "info" else None}).encode())
                if self.path == "/generate" and hole == "generate":
                    return self._say(200)
                open_to_all = hole == "unkeyed" or (hole == "any-bearer" and token)
                if token == "Bearer " + key or open_to_all:
                    return self._say(200, b'{"data":[]}')
                return self._say(401)

            do_GET = do_POST = _serve

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _check(tmp_path, port, key):
    key_file = tmp_path / "check.key"
    key_file.write_text(key + "\n", encoding="utf-8")
    return subprocess.run([sys.executable, str(CHECK), "127.0.0.1", str(port), str(key_file)],
                          capture_output=True, text=True, timeout=60)


def test_a_closed_server_passes_the_check(tmp_path):
    key = _key()
    with _Server(key) as server:
        r = _check(tmp_path, server.port, key)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("hole", ["unkeyed", "any-bearer", "generate", "info"])
def test_an_open_server_fails_the_check_without_printing_the_key(tmp_path, hole):
    key = _key()
    with _Server(key, hole) as server:
        r = _check(tmp_path, server.port, key)
    assert r.returncode == 1 and r.stdout.strip() and key not in r.stdout + r.stderr, r.stdout + r.stderr


def test_a_key_on_a_command_line_fails_the_check(tmp_path):
    key = _key()
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", key])
    try:
        with _Server(key) as server:
            r = _check(tmp_path, server.port, key)
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode == 1 and f"process {holder.pid}" in r.stdout and key not in r.stdout, r.stdout


def _sglang_env(tmp_path, bin_, port, key):
    profile = compose._sglang_fixture(tmp_path / "fixture.json", compose.SGLANG_MODEL)
    env = compose._env(
        tmp_path, bin_, A770B_SERVED_BACKEND="sglang", A770B_COMPOSE_FILE=str(compose.SGLANG_YAML),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "missing-sglang.env"), A770B_PROFILES_FILE=str(profile),
        A770B_ALIAS="flashnext", A770B_PORT=str(port), A770B_CARD_VRAM_TOTAL="32",
        QUANT="exl3", TOOL_PARSER="qwen3_coder", REASONING_PARSER="qwen3", **compose._sglang_nodes(tmp_path),
    )
    env["A770B_SGLANG_IMAGE"] = "example.invalid/sglang@sha256:" + "0" * 64
    (Path(env["A770B_MODELS"]) / compose.SGLANG_MODEL).mkdir()
    Path(env["A770B_API_KEY_FILE"]).write_text(key + "\n", encoding="utf-8")
    return env


@pytest.mark.parametrize("hole,rc", [("", 0), ("unkeyed", 3)])
def test_a_start_is_kept_only_when_the_server_is_closed(tmp_path, hole, rc):
    key = _key()
    bin_, log = compose._fake_runtime(tmp_path)
    with _Server(key, hole) as server:
        env = _sglang_env(tmp_path, bin_, server.port, key)
        r = subprocess.run(["bash", str(compose.SERVE), "start", compose.SGLANG_MODEL, "8192"], env=env, cwd=ROOT,
                           capture_output=True, text=True, timeout=120)
    out = r.stdout + r.stderr
    assert r.returncode == rc, out
    assert key not in out and key not in log.read_text(encoding="utf-8")
    override = (Path(env["A770B_DATA"]) / "logs" / "compose-argv.override.json").read_text(encoding="utf-8")
    assert key not in override
    assert json.loads(override)["services"]["llama"]["entrypoint"] == ["python3", "/run/a770b/sglang_launch.py"]
    if rc:
        assert "not closed behind the server key" in out and "started server container" not in out
        assert any(" down" in f" {c}" or c.startswith(("stop ", "rm ")) for c in log.read_text().splitlines()[-6:])


@pytest.mark.parametrize("backend,hole,rc", [("sglang", "", 0), ("sglang", "unkeyed", 1), ("vllm", "unkeyed", 0)])
def test_a_running_server_is_kept_only_when_it_is_closed(tmp_path, backend, hole, rc):
    key = _key()
    key_file = tmp_path / "api.key"
    key_file.write_text(key + "\n", encoding="utf-8")
    with _Server(key, hole) as server:
        env = compose._env(tmp_path, A770B_SERVED_BACKEND=backend, A770B_PORT=str(server.port))
        r = subprocess.run(["bash", "-c", '. "$1"; A770B_SERVED_BACKEND=$2; _sglang_keyed', "_",
                            str(LOCAL_BUILD), backend], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == rc, r.stdout + r.stderr
    assert key not in r.stdout + r.stderr


def test_both_ways_a_running_server_is_kept_ask_that_question():
    source = LOCAL_BUILD.read_text(encoding="utf-8")
    assert source.count("! _sglang_keyed") == 2


def test_bench_http_puts_no_key_on_the_client_command_line(tmp_path):
    key = _key()
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    seen = tmp_path / "uvx.seen"
    compose._make_bin(bin_, "curl", "exit 0")                      # the health poll before the client
    compose._make_bin(bin_, "uvx", 'case "$1" in --version) echo "uvx 0.13.5"; exit 0;; esac\n'
                      f'printf "%s\\n" "$*" "$A770B_BENCH_KEY_FILE" > {seen}\nexit 9')
    env = compose._env(tmp_path, bin_)
    Path(env["A770B_API_KEY_FILE"]).write_text(key + "\n", encoding="utf-8")
    r = subprocess.run(["bash", str(ROOT / "harness" / "bench_http.sh"), "--base-url", "http://127.0.0.1:9",
                        "--served-model-name", "m", "--tokenizer", "/models/tok"], env=env,
                       capture_output=True, text=True, timeout=60)
    args, key_file = seen.read_text(encoding="utf-8").splitlines()
    assert key not in args and "--api-key" not in args and key_file == env["A770B_API_KEY_FILE"]
    assert key not in r.stdout + r.stderr


def test_bench_benchy_adds_the_key_inside_its_interpreter(tmp_path):
    key = _key()
    stubs = tmp_path / "stubs"
    (stubs / "llama_benchy").mkdir(parents=True)
    (stubs / "aiohttp.py").write_text("class ClientTimeout:\n    def __init__(self, total=None): pass\n")
    (stubs / "llama_benchy" / "__init__.py").write_text("")
    (stubs / "llama_benchy" / "runner.py").write_text(
        "import aiohttp\ndef session():\n    return aiohttp.ClientTimeout(total=3600)\n")
    (stubs / "llama_benchy" / "__main__.py").write_text(textwrap.dedent('''
        import sys
        def main():
            with open("/proc/self/cmdline", "rb") as handle:
                line = handle.read()
            key = sys.argv[sys.argv.index("--api-key") + 1]
            print("got", len(key), "on the command line:", key.encode() in line)
        '''))
    key_file = tmp_path / "api.key"
    key_file.write_text(key + "\n", encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(stubs), A770B_BENCH_KEY_FILE=str(key_file))
    env.pop("A770B_BENCH_HTTP_MAX_TIME", None)
    r = subprocess.run([sys.executable, str(ROOT / "harness" / "bench_benchy.py"), "--pp", "8192"], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == f"got {len(key)} on the command line: False", r.stdout + r.stderr


def test_rendering_the_profile_puts_no_key_on_a_command_line(tmp_path):
    key = _key()
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    seen = tmp_path / "python.argv"
    compose._make_bin(bin_, "python3", f'printf "%s\\n" "$*" >> {seen}\nexec {sys.executable} "$@"')
    env = compose._env(tmp_path, bin_)
    Path(env["A770B_API_KEY_FILE"]).write_text(key + "\n", encoding="utf-8")
    out = tmp_path / "profile.jsonc"
    r = subprocess.run(["bash", "-c", '. "$A770B_PROJECT/harness/env.sh" && a770b_render_profile p 32768 "$1"', "_",
                        str(out)], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert key in out.read_text(encoding="utf-8")
    assert "render_profile.py render" in seen.read_text(encoding="utf-8")
    assert key not in seen.read_text(encoding="utf-8")
