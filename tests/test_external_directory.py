#!/usr/bin/env python3
"""A tool call outside the seat is refused and the run goes on; OpenCode's saved tool output stays readable.

The template is rendered as a run renders it. The behaviour is checked with the real OpenCode 1.19.6 against a recording
stub server, in a network namespace with loopback only; without that binary or bubblewrap the behaviour test is skipped.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "config" / "opencode.profile.template.jsonc"
OUTSIDE = "OUTSIDE-CONTENT-" + "NOT-FOR-THE-MODEL"

# Serves one scripted tool call per request, records every request, then runs the client against itself.
DRIVER = textwrap.dedent(r'''
    import json, re, subprocess, sys, threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    root, opencode, work, seat, env = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], json.loads(sys.argv[5])
    calls = json.load(open(work + "/calls.json"))
    done = [0]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            with open(work + "/requests.jsonl", "a") as log:
                log.write(json.dumps(body) + "\n")
            delta, finish = {"content": "done"}, "stop"
            if body.get("tools") and done[0] < len(calls):
                name, args = calls[done[0]]
                done[0] += 1
                saved = re.findall(r'(/[^\s"\\]*tool-output/tool_[A-Za-z0-9]+)', json.dumps(body["messages"]))
                args = json.dumps(args).replace("SAVED_OUTPUT", saved[-1] if saved else "NONE")
                delta = {"tool_calls": [{"index": 0, "id": "c%d" % done[0], "type": "function",
                                         "function": {"name": name, "arguments": args}}]}
                finish = "tool_calls"
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for chunk in ({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                          {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}):
                chunk.update(id="x", object="chat.completion.chunk", created=0, model="local-builder")
                self.wfile.write(("data: %s\n\n" % json.dumps(chunk)).encode())
            self.wfile.write(b"data: [DONE]\n\n")

    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    subprocess.run([sys.executable, root + "/harness/render_profile.py", "render",
                    "--template", root + "/config/opencode.profile.template.jsonc", "--out", env["OPENCODE_CONFIG"],
                    "--baseurl", "http://127.0.0.1:%d/v1" % server.server_port, "--apikey", "x", "--ctx", "100000",
                    "--output", "8000", "--name", "t", "--model-id", "local-builder"], check=True)
    subprocess.run([opencode, "run", "--dir", seat, "-m", "local-a770/local-builder", "--agent", "local-builder",
                    "Do the task."], cwd=seat, env=env, stdin=subprocess.DEVNULL, timeout=180)
''')


def _opencode():
    found = os.environ.get("A770B_OPENCODE_BIN")
    path = Path(found) / "opencode" if found else shutil.which("opencode")
    if not path or not Path(path).is_file():
        return None
    version = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=60).stdout.strip()
    return str(path) if version == "1.19.6" else None


def test_the_template_denies_paths_outside_the_project():
    assert re.search(r'^\s*"external_directory": "deny",$', TEMPLATE.read_text(encoding="utf-8"), re.M)


def test_outside_calls_are_refused_the_run_continues_and_saved_output_is_readable(tmp_path):
    opencode = _opencode()
    if not opencode or not shutil.which("bwrap"):
        pytest.skip("needs OpenCode 1.19.6 and bubblewrap")
    seat, outside, home = tmp_path / "seat", tmp_path / "outside", tmp_path / "home"
    for path in (seat, outside, home):
        path.mkdir()
    subprocess.run(["git", "init", "-q", str(seat)], check=True)
    subprocess.run(["git", "-C", str(seat), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "init"], check=True)
    secret = outside / "secret.txt"
    secret.write_text(OUTSIDE + "\n", encoding="utf-8")
    calls = [
        ["read", {"filePath": str(secret)}],
        ["bash", {"command": f"cat {secret}", "description": "x"}],
        ["grep", {"pattern": "OUTSIDE", "path": str(outside)}],
        ["bash", {"command": "python3 -c \"print('SAVEDLINE\\\\n' * 4000)\"", "description": "x"}],
        ["read", {"filePath": "SAVED_OUTPUT", "limit": 3}],
        ["bash", {"command": "grep -c SAVEDLINE SAVED_OUTPUT", "description": "x"}],
        ["bash", {"command": "touch continued", "description": "x"}],
    ]
    (tmp_path / "calls.json").write_text(json.dumps(calls), encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "OPENCODE_CONFIG": str(home / "profile.jsonc"),
           "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1"}
    for name in ("CONFIG", "DATA", "CACHE", "STATE"):
        env[f"XDG_{name}_HOME"] = str(home / name.lower())
    subprocess.run(["bwrap", "--dev-bind", "/", "/", "--unshare-net", "--unshare-pid", "--die-with-parent", "--",
                    sys.executable, "-I", "-c", DRIVER, str(ROOT), opencode, str(tmp_path), str(seat),
                    json.dumps(env)], check=True, capture_output=True, timeout=240)
    requests = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_text().splitlines()]
    assert not any(OUTSIDE in json.dumps(body) for body in requests), "outside content reached the model"
    longest = max(requests, key=lambda body: len(body["messages"]))
    results = [str(m["content"]) for m in longest["messages"] if m["role"] == "tool"]
    assert len(results) == len(calls), results
    assert all("prevents you from using this specific tool call" in r for r in results[:3]), results[:3]
    assert "SAVEDLINE" in results[4] and "4000" in results[5], results[4:6]
    assert (seat / "continued").exists()
