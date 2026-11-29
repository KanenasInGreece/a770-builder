"""Slow work is recorded, not failed; a limit the caller sets is still honoured. No GPU and no model server.

Slowness is simulated: a stub client is told how long the server "takes" (SLOW_S) and times out only if the
limit it was given is shorter. Nothing here waits that long.
"""
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import types
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "harness"
sys.path.insert(0, str(HARNESS))
sys.path.insert(0, str(ROOT / "tests"))

import prompt_budget  # noqa: E402
import qualify_lib  # noqa: E402
from test_strata_managed import config, launch  # noqa: E402,F401  fixtures: a stand-in terminal

SLOW = "100000"  # seconds the stub server takes: longer than any limit this harness ever had

CURL = """#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
with open(os.environ["CURL_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
url = next((a for a in args if a.startswith("http") or a.startswith("127.")), "")
if url.endswith("/health"):
    print('{"status":"ok"}'); sys.exit(0)
limit = 0.0
for i, a in enumerate(args):
    if a in ("--max-time", "-m"):
        limit = float(args[i + 1])
slow = 0.0 if url.endswith("/models") else float(os.environ.get("SLOW_S", "0"))
if limit and slow > limit:
    sys.exit(28)
sys.stdout.write(open(os.environ["REPLY_FILE"]).read())
"""

# Loaded by every python3 child through PYTHONPATH: urlopen "takes" SLOW_S and honours its timeout.
SITE = """
import io, json, os, socket, urllib.request

def urlopen(req, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kw):
    if isinstance(timeout, (int, float)) and float(os.environ.get("SLOW_S", "0")) > timeout:
        raise TimeoutError("timed out")
    return io.BytesIO(open(os.environ["REPLY_FILE"], "rb").read())

urllib.request.urlopen = urlopen
"""


def _exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _world(tmp_path: Path, reply: dict, **extra) -> dict:
    bin_ = tmp_path / "bin"
    _exe(bin_ / "curl", CURL)
    (tmp_path / "reply.json").write_text(json.dumps(reply))
    key = tmp_path / "api.key"
    key.write_text("k\n")
    key.chmod(0o600)
    env = {k: v for k, v in os.environ.items() if not k.endswith(("_MAX_TIME", "_TIMEOUT", "_TRIES", "_READY_S"))}
    env.update(
        PATH=f"{bin_}:{env['PATH']}", CURL_LOG=str(tmp_path / "curl.log"), REPLY_FILE=str(tmp_path / "reply.json"),
        SLOW_S=SLOW, A770B_PROJECT=str(ROOT), A770B_DATA=str(tmp_path / "data"), A770B_API_KEY_FILE=str(key),
        A770B_REFUSE="/nonexistent", A770B_HOST="127.0.0.1", A770B_PORT="9", XDG_CONFIG_HOME=str(tmp_path / "xdg"),
    )
    env.update(extra)
    return env


REPLY = {
    "data": [{"id": "local-builder"}],
    "usage": {"prompt_tokens": 990, "completion_tokens": 8},
    "timings": {"prompt_ms": 12000, "prompt_per_second": 500, "predicted_per_second": 20},
    "choices": [{"message": {"content": "xor of position, 4171, 65521 Adler", "tool_calls": [{"id": "1"}]}}],
}


# ── smoke ────────────────────────────────────────────────────────────────────────────────────────────────

def _smoke(tmp_path, **extra):
    job = tmp_path / "job"
    (job / "phases").mkdir(parents=True)
    env = _world(tmp_path, REPLY, **extra)
    run = subprocess.run(["bash", str(HARNESS / "qualify_smoke.sh"), str(job)], env=env, capture_output=True, text=True)
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_smoke_slow_reply_passes(tmp_path):
    assert _smoke(tmp_path) == {"models": True, "completion": True, "tool": True}


def test_smoke_set_limit_still_fails(tmp_path):
    assert _smoke(tmp_path, A770B_SMOKE_MAX_TIME="5") == {"models": True, "completion": False, "tool": False}


# ── window sweep and depth probe ─────────────────────────────────────────────────────────────────────────

class _Tokenize(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        out = json.dumps({"tokens": [0] * (len(body["content"]) // 4)}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


@contextmanager
def _tokenizer_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Tokenize)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield str(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


def _probe_script(tmp_path, script, args, **extra):
    corpus = tmp_path / "corpus.py"
    corpus.write_text("def one():\n    return 1\n" * 2000)
    with _tokenizer_server() as port:
        env = _world(tmp_path, REPLY, A770B_PORT=port, A770B_CORPUS_FILE=str(corpus), **extra)
        return subprocess.run(["bash", str(HARNESS / script), *args], env=env, capture_output=True, text=True, timeout=120)


def test_sweep_slow_point_is_measured(tmp_path):
    run = _probe_script(tmp_path, "ctx_sweep.sh", ["1000"])
    assert run.returncode == 0, run.stdout + run.stderr
    assert "NO ANSWER" not in run.stdout


def test_sweep_set_limit_still_fails(tmp_path):
    run = _probe_script(tmp_path, "ctx_sweep.sh", ["1000"], A770B_SWEEP_MAX_TIME="5")
    assert run.returncode == 1, run.stdout + run.stderr
    assert "the 5s limit (A770B_SWEEP_MAX_TIME) cut the request off" in run.stdout


def test_depth_slow_reply_is_graded(tmp_path):
    run = _probe_script(tmp_path, "depth_probe.sh", ["1000"])
    assert run.returncode in (0, 1), run.stdout + run.stderr
    assert "not measured —" not in run.stdout and "/3" in run.stdout


def test_depth_set_limit_still_fails(tmp_path):
    run = _probe_script(tmp_path, "depth_probe.sh", ["1000"], A770B_PROBE_MAX_TIME="5")
    assert run.returncode == 3, run.stdout + run.stderr
    assert "the 5s limit (A770B_PROBE_MAX_TIME) cut the request off" in run.stdout


# ── tokenizer calls ──────────────────────────────────────────────────────────────────────────────────────

def _slow_urlopen(monkeypatch):
    def urlopen(req, timeout=None, **kw):
        if timeout is not None and float(SLOW) > timeout:
            raise TimeoutError("timed out")
        import io
        return io.BytesIO(b'{"tokens": [1]}')

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def test_slow_tokenize_is_counted_and_a_set_limit_fails(monkeypatch):
    _slow_urlopen(monkeypatch)
    monkeypatch.delenv("A770B_TOKENIZE_MAX_TIME", raising=False)
    assert prompt_budget._post("http://127.0.0.1:9", "", "/tokenize", {}) == {"tokens": [1]}
    monkeypatch.setenv("A770B_TOKENIZE_MAX_TIME", "5")
    with pytest.raises(TimeoutError):
        prompt_budget._post("http://127.0.0.1:9", "", "/tokenize", {})


def test_slow_uv_token_count_is_kept_and_a_set_limit_fails(monkeypatch):
    def run(argv, timeout=None, **kw):
        if timeout is not None and float(SLOW) > timeout:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0, stdout="[7]", stderr="")

    monkeypatch.setitem(sys.modules, "tokenizers", None)  # force the uv child
    monkeypatch.setattr(qualify_lib.shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(qualify_lib.subprocess, "run", run)
    monkeypatch.delenv("A770B_QUALIFY_TOKENIZERS_CHILD", raising=False)
    monkeypatch.delenv("A770B_TOKENIZE_MAX_TIME", raising=False)
    assert qualify_lib._token_counts("t.json", ["x"]) == [7]
    monkeypatch.setenv("A770B_TOKENIZE_MAX_TIME", "5")
    assert qualify_lib._token_counts("t.json", ["x"]) is None


# ── bench_model ──────────────────────────────────────────────────────────────────────────────────────────

def _bench_model(tmp_path, health_after=0, **extra):
    data = tmp_path / "data"
    (data / "logs").mkdir(parents=True)
    (data / "logs" / "llamacpp-a770.pid").write_text(f"{os.getpid()}\n")
    (data / "logs" / "llamacpp-a770.log").write_text("")
    serve = _exe(tmp_path / "serve.sh", "#!/bin/sh\necho started\n")
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(SITE)
    env = _world(tmp_path, REPLY, A770B_SERVE_SCRIPT=str(serve), A770B_ALLOW_NO_NVTOP="1", PYTHONPATH=str(site),
                 A770B_SUMMARY_CORPUS=str(serve), A770B_HEALTH_PAUSE="0", **extra)
    if health_after:
        count = tmp_path / "polls"
        _exe(tmp_path / "bin" / "curl", textwrap.dedent(f"""\
            #!/bin/bash
            echo x >> {count}
            [ "$(wc -l < {count})" -gt {health_after} ] || exit 22
            echo '{{"status":"ok"}}'
            """))
        _exe(tmp_path / "bin" / "sleep", "#!/bin/sh\nexit 0\n")
    # env.sh resolves the serve script itself, so the stub is put in a copy of the tree
    tree = tmp_path / "tree"
    shutil.copytree(HARNESS, tree / "harness")
    shutil.copytree(ROOT / "config", tree / "config")
    (tree / "harness" / "serve_compose.sh").write_text("#!/bin/sh\necho started\n")
    env["A770B_PROJECT"] = str(tree)
    run = subprocess.run(["bash", str(tree / "harness" / "bench_model.sh"), "lbl", "m.gguf", "4096"],
                         env=env, capture_output=True, text=True, timeout=120)
    return run, data / "results" / "lbl.json"


def test_bench_model_slow_replies_are_recorded(tmp_path):
    run, out = _bench_model(tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert json.loads(out.read_text())["quality"]


def test_bench_model_set_limit_still_fails(tmp_path):
    run, out = _bench_model(tmp_path, A770B_BENCH_MAX_TIME="5")
    assert run.returncode != 0 and not out.exists()
    assert "timed out" in run.stderr


def test_bench_model_slow_load_is_waited_for(tmp_path):
    run, _ = _bench_model(tmp_path, health_after=160)
    assert "not ready" not in run.stdout, run.stdout + run.stderr
    assert "summary corpus" in run.stdout, run.stdout + run.stderr


def test_bench_model_set_tries_still_fail(tmp_path):
    run, _ = _bench_model(tmp_path, health_after=160, A770B_HEALTH_TRIES="3")
    assert run.returncode == 1 and "not ready" in run.stdout, run.stdout + run.stderr


# ── container load ───────────────────────────────────────────────────────────────────────────────────────

def _load(tmp_path, **extra):
    from test_serve_compose import GGUF, _env, _fake_runtime, _make_bin, _run

    bin_, _ = _fake_runtime(tmp_path)
    count = tmp_path / "polls"
    _make_bin(bin_, "curl", f'echo x >> {count}\n'
              f'if [ "$(wc -l < {count})" -gt 160 ]; then echo \'{{"status":"ok"}}\'; else echo \'{{"status":"loading"}}\'; fi')
    return _run(_env(tmp_path, bin_, A770B_HEALTH_PAUSE="0", **extra), "start", GGUF, "8192")


def test_container_slow_load_is_waited_for(tmp_path, monkeypatch):
    monkeypatch.delenv("A770B_HEALTH_TRIES", raising=False)
    run = _load(tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


def test_container_set_tries_still_fail(tmp_path):
    run = _load(tmp_path, A770B_HEALTH_TRIES="3")
    assert run.returncode == 3 and "did not answer /health" in run.stderr, run.stdout + run.stderr


# ── managed Strata ───────────────────────────────────────────────────────────────────────────────────────

def _strata_ready_args(tmp_path, **extra):
    """The arguments serve_strata.sh gives strata_managed.py start."""
    text = (HARNESS / "serve_strata.sh").read_text()
    block = text[text.index("    # The load has no limit") if "# The load has no limit" in text
                 else text.index('    evidence=$("${managed[@]}" start'):text.index("    id=$(")]
    script = f'. "{HARNESS}/env.sh"\n' + 'set -u\nfake() { printf "%s\\n" "$*" >&2; echo ev; }\nmanaged=(fake)\nconfig=c\nctx=1\n' + block
    env = _world(tmp_path, REPLY, **extra)
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True).stderr.strip()


def test_strata_ready_limit_is_sent_only_when_set(tmp_path):
    assert _strata_ready_args(tmp_path) == "start c --ctx 1"
    assert _strata_ready_args(tmp_path, A770B_STRATA_READY_S="9") == "start c --ctx 1 --timeout 9"
    assert "A770B_STRATA_READY_S must be a number" in _strata_ready_args(tmp_path, A770B_STRATA_READY_S="soon")


def test_strata_start_command_has_no_default_ready_timeout(monkeypatch, tmp_path):
    import strata_managed

    seen = []
    monkeypatch.setattr(strata_managed, "start", lambda path, config, ctx, timeout: seen.append(timeout) or {"run": "r"})
    monkeypatch.setenv("A770B_DATA", str(tmp_path))
    for extra in ([], ["--timeout", "9"]):
        monkeypatch.setattr(sys, "argv", ["strata_managed.py", "start", "c", "--ctx", "1", *extra])
        assert strata_managed.main() == 0
    assert seen == [None, 9.0]


# ── Strata probe ─────────────────────────────────────────────────────────────────────────────────────────

def _slow_http(monkeypatch):
    import http.client

    import strata_attach

    real = http.client.HTTPConnection

    class Slow(real):
        def getresponse(self):
            if self.command_is_post and self.timeout is not None and float(SLOW) > self.timeout:
                raise TimeoutError("timed out")
            return super().getresponse()

        def request(self, method, *args, **kwargs):
            self.command_is_post = method == "POST"
            return super().request(method, *args, **kwargs)

    fake_client = types.SimpleNamespace(HTTPConnection=Slow, HTTPException=http.client.HTTPException)
    monkeypatch.setattr(strata_attach, "http", types.SimpleNamespace(client=fake_client))
    return strata_attach


def _strata_probe(tmp_path, monkeypatch, **kw):
    from test_strata_attach import FakeStrata, MODEL, _ep, _tok, _words

    attach = _slow_http(monkeypatch)
    with FakeStrata() as fake:
        return attach.probe(_ep(fake, "sekret"), MODEL, "key", _tok(tmp_path), "fixture@0", local_count=_words, **kw)


def test_strata_probe_slow_replies_pass(tmp_path, monkeypatch):
    ev = _strata_probe(tmp_path, monkeypatch)
    assert not [name for name, c in ev["checks"].items() if c["ok"] is False], json.dumps(ev["checks"], indent=2)


def test_strata_probe_set_post_limit_still_fails(tmp_path, monkeypatch):
    ev = _strata_probe(tmp_path, monkeypatch, post_timeout=5)
    assert not ev["checks"]["tool_call"]["ok"]


def test_strata_probe_set_abort_limit_still_fails(tmp_path, monkeypatch):
    ev = _strata_probe(tmp_path, monkeypatch, abort_timeout=0.3)
    assert ev["checks"]["tool_call"]["ok"]
    assert not ev["checks"]["abort"]["ok"]


def _abort_probe(tmp_path, monkeypatch, healthy_polls=None, **fake_args):
    from test_strata_attach import FakeStrata, MODEL, _ep, _tok, _words

    import strata_attach

    if healthy_polls is not None:
        polls = iter([True] * healthy_polls)
        monkeypatch.setattr(strata_attach, "_healthy", lambda ep: next(polls, False), raising=False)
    monkeypatch.setattr(strata_attach.time, "sleep", lambda s: None)
    with FakeStrata(**fake_args) as fake:
        return strata_attach.probe(_ep(fake, "sekret"), MODEL, "key", _tok(tmp_path), "fixture@0", local_count=_words)


def test_strata_abort_without_a_limit_is_recorded_and_not_judged(tmp_path, monkeypatch):
    ev = _abort_probe(tmp_path, monkeypatch)
    assert ev["checks"]["abort"]["ok"] is None
    assert ev["checks"]["abort"]["followup_http_200_after_s"] >= 0
    assert ev["ok"] is None and ev["smoke_ok"], json.dumps(ev["checks"], indent=2)


def test_strata_abort_keeps_asking_a_healthy_server(tmp_path, monkeypatch):
    done = json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}).encode()
    # more refusals than any count the probe ever had, then the answer
    ev = _abort_probe(tmp_path, monkeypatch, followup_responses=[(503, b"{}")] * 200 + [(200, done)])
    assert ev["checks"]["abort"]["followup_status"] == 200
    assert ev["checks"]["abort"]["followup_http_200_after_s"] is not None


def test_strata_unjudged_probe_exits_apart_from_pass_and_failure(monkeypatch, capsys):
    import strata_attach

    codes = {}
    for result in (True, False, None):
        monkeypatch.setattr(strata_attach, "probe", lambda *a, **k: {"ok": result})
        codes[result] = strata_attach.main(["probe", "--base-url", "http://127.0.0.1:9", "--model", "m",
                                            "--tokenizer", "t", "--checkpoint", "c"])
    assert codes == {True: 0, False: 1, None: 3}
    assert "not judged" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        strata_attach.main(["probe", "--help"])
    assert "3 not judged" in " ".join(capsys.readouterr().out.split())


def test_strata_abort_fails_when_health_is_lost(tmp_path, monkeypatch):
    ev = _abort_probe(tmp_path, monkeypatch, healthy_polls=3, followup_status=503)
    assert ev["checks"]["abort"]["ok"] is False and not ev["ok"]


# ── rubric reviewer, run_one, measure_overhead, OpenCode ─────────────────────────────────────────────────

def _review(tmp_path, **extra):
    text = (HARNESS / "run_suite.sh").read_text()
    body = text[text.index("review_stage(){"):text.index("# process_task <srcfile>")]
    reply = {"choices": [{"message": {"content": "maintainable: 5\nusable: 3"}}]}
    stub = _exe(tmp_path / "lb.sh", "#!/bin/sh\nexit 0\n")
    for name in ("rubric", "artefact"):
        (tmp_path / name).write_text(name)
    env = _world(tmp_path, reply, **extra)
    script = "\n".join([
        "set -uo pipefail",
        'a770b_curl(){ curl "$@"; }',
        "a770b_profile_var(){ echo 1; }",
        f"REVIEWER=r; LOCAL_BUILD={stub}",
        body,
        f"review_stage {tmp_path}/rubric {tmp_path}/artefact",
    ])
    run = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_slow_review_is_scored(tmp_path):
    assert _review(tmp_path)["maintainable"] == 5


def test_set_review_limit_still_fails(tmp_path):
    assert _review(tmp_path, A770B_REVIEW_MAX_TIME="5")["maintainable"] is None


def _run_one_fence(tmp_path, **extra):
    text = (HARNESS / "run_one.sh").read_text()
    line = next(row for row in text.splitlines() if "export LOCAL_TIMEOUT=" in row)
    env = _world(tmp_path, REPLY, **extra)
    env.pop("LOCAL_TIMEOUT", None)
    env.pop("BUILD_TIMEOUT", None)
    env.update(extra)
    return subprocess.run(["bash", "-c", f'set -u\n{line}\necho "${{LOCAL_TIMEOUT:-none}}"'],
                          env=env, capture_output=True, text=True).stdout.strip()


def test_run_one_has_a_clock_only_when_set(tmp_path):
    assert _run_one_fence(tmp_path) == "none"
    assert _run_one_fence(tmp_path, BUILD_TIMEOUT="7") == "7"


def _overhead(tmp_path, **extra):
    text = (HARNESS / "measure_overhead.sh").read_text()
    body = text[text.index("run(){"):text.index('run "V1')]
    log = tmp_path / "log"
    log.write_text("")
    # real timeout(1) cannot be told the server is slow, so the stub does what it would
    _exe(tmp_path / "bin" / "timeout", '#!/bin/sh\n[ "$1" = 0 ] || [ "$1" -ge "$SLOW_S" ] || exit 124\n'
         f'touch {tmp_path}/finished\n')
    env = _world(tmp_path, REPLY, **extra)
    subprocess.run(["bash", "-c", f'set -u\nWT={tmp_path}\nLOG={log}\nOC_RUN=true\n{body}\nrun V1'],
                   env=env, capture_output=True, text=True)
    return (tmp_path / "finished").exists()


def test_overhead_slow_request_finishes(tmp_path):
    assert _overhead(tmp_path)


def test_overhead_set_limit_still_fails(tmp_path):
    assert not _overhead(tmp_path, A770B_OVERHEAD_TIMEOUT="5")


def test_opencode_provider_has_no_request_limit():
    # OpenCode cuts a reply after 300 s without response headers or a stream chunk unless these are false.
    template = (ROOT / "config" / "opencode.profile.template.jsonc").read_text()
    for name in ("timeout", "headerTimeout", "chunkTimeout"):
        assert f'"{name}": false' in template


def _fetch(tmp_path, **extra):
    env = _world(tmp_path, {}, **extra)
    env.update(A770B_OPENCODE_BIN="", A770B_OPENCODE_HOME=str(tmp_path / "oc"), A770B_OPENCODE_URL="http://x.invalid/t")
    _exe(tmp_path / "bin" / "opencode", "#!/bin/sh\necho opencode v2.0.0\n")
    run = subprocess.run(["bash", "-c", f'. "{HARNESS}/env.sh"; a770b_prepare_opencode_v1 --fetch'],
                         env=env, capture_output=True, text=True)
    return run.returncode, (tmp_path / "curl.log").read_text()


def test_slow_download_is_not_cut_and_a_set_limit_is(tmp_path):
    _, log = _fetch(tmp_path)
    assert "--max-time 0 " in log and "--speed-time 180" in log
    (tmp_path / "curl.log").unlink()
    _, log = _fetch(tmp_path, A770B_OPENCODE_FETCH_MAX_TIME="5")
    assert "--max-time 5 " in log


# ── llama-benchy ─────────────────────────────────────────────────────────────────────────────────────────

def _benchy(tmp_path, runner=None, **extra):
    stubs = tmp_path / "stubs"
    (stubs / "llama_benchy").mkdir(parents=True)
    (stubs / "aiohttp.py").write_text(textwrap.dedent("""\
        class ClientTimeout:
            def __init__(self, total=None):
                self.total = total
        """))
    (stubs / "llama_benchy" / "__init__.py").write_text("")
    (stubs / "llama_benchy" / "runner.py").write_text(runner or (
        "import aiohttp\n\ndef session():\n    return aiohttp.ClientTimeout(total=3600)\n"))
    (stubs / "llama_benchy" / "__main__.py").write_text(textwrap.dedent(f"""\
        import sys
        from llama_benchy import runner

        def main():
            limit = runner.session().total
            if limit is not None and {SLOW} > limit:
                sys.exit("request timed out")
            print("done", *sys.argv[1:])
        """))
    env = _world(tmp_path, {}, PYTHONPATH=str(stubs), **extra)
    return subprocess.run([sys.executable, str(HARNESS / "bench_benchy.py"), "--pp", "8192"],
                          env=env, capture_output=True, text=True)


def test_benchy_slow_request_finishes(tmp_path):
    run = _benchy(tmp_path)
    assert run.returncode == 0 and "done --pp 8192" in run.stdout, run.stderr


def test_benchy_set_limit_still_fails(tmp_path):
    run = _benchy(tmp_path, A770B_BENCH_HTTP_MAX_TIME="5")
    assert run.returncode != 0 and "request timed out" in run.stderr


def test_bench_http_enters_llama_benchy_through_the_wrapper(tmp_path):
    env = _world(tmp_path, {})
    seen = tmp_path / "uvx.args"
    _exe(tmp_path / "bin" / "uvx", '#!/bin/sh\ncase "$1" in --version) echo "uvx 0.13.5"; exit 0;; esac\n'
         f'printf "%s\\n" "$*" > {seen}\nexit 9\n')
    subprocess.run(["bash", str(HARNESS / "bench_http.sh"), "--base-url", "http://127.0.0.1:9",
                    "--served-model-name", "m", "--tokenizer", "/models/tok"], env=env, capture_output=True, text=True)
    args = seen.read_text()
    assert args.startswith(f"--from llama-benchy python {HARNESS}/bench_benchy.py --base-url ")


# ── qualify wait and the watchdog ────────────────────────────────────────────────────────────────────────

def _wait(tmp_path, *args):
    data = tmp_path / "data"
    sleeper = subprocess.Popen(["sleep", "60"])
    job = data / "qualify" / "20260101-000000-abcdef"
    job.mkdir(parents=True)
    status = {"state": "running", "pid": sleeper.pid, "pid_starttime": qualify_lib.proc_starttime(sleeper.pid)}
    (job / "status.json").write_text(json.dumps(status))
    env = _world(tmp_path, {})
    # every look at the clock is a day and more later
    _exe(tmp_path / "bin" / "date", f'#!/bin/bash\nif [ "$*" = +%s ]; then echo x >> {tmp_path}/ticks; '
         f'echo $(( $(wc -l < {tmp_path}/ticks) * 100000 )); else exec /usr/bin/date "$@"; fi\n')

    def finish():
        time.sleep(2)
        (job / "status.json.tmp").write_text(json.dumps({**status, "state": "finished"}))
        os.replace(job / "status.json.tmp", job / "status.json")

    thread = threading.Thread(target=finish)
    thread.start()
    try:
        return subprocess.run(["bash", str(HARNESS / "qualify.sh"), "wait", job.name, *args],
                              env=env, capture_output=True, text=True, timeout=60)
    finally:
        thread.join()
        sleeper.kill()
        sleeper.wait()


def test_qualify_wait_has_no_default_limit(tmp_path):
    run = _wait(tmp_path)
    assert run.returncode == 0, f"{run.returncode} {run.stdout}{run.stderr}"


def test_qualify_wait_set_limit_still_ends(tmp_path):
    assert _wait(tmp_path, "--timeout", "5").returncode == 124


def _watch_a_long_stage_without_edits(tmp_path, expect):
    from test_qualify_watch import VARIED, arm_clock, run_case, vl

    arm_clock()
    run_case(tmp_path, "long", [[vl(i, 19.7, 1)] for i in range(1, 18)], build=VARIED, step=900, expect=expect)


def test_watchdog_leaves_a_long_progressing_stage(tmp_path, monkeypatch):
    monkeypatch.delenv("A770B_WATCH_BACKSTOP_S", raising=False)
    _watch_a_long_stage_without_edits(tmp_path, expect=0)


def test_watchdog_set_backstop_still_stops(tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_WATCH_BACKSTOP_S", "10800")
    _watch_a_long_stage_without_edits(tmp_path, expect=1)


# ── a waiting start can be ended ─────────────────────────────────────────────────────────────────────────

def _until(what, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        if what():
            return True
        time.sleep(0.1)
    return False


@pytest.mark.parametrize("verb,torn_down", [("stop", True), ("stop-run", True), ("stop", False), ("stop-run", False)])
def test_stop_ends_a_waiting_container_start(tmp_path, verb, torn_down):
    from test_serve_compose import GGUF, SERVE, _env, _fake_runtime, _make_bin

    bin_, log = _fake_runtime(tmp_path, stop_fails=not torn_down, rm_fails=not torn_down)
    _make_bin(bin_, "curl", "echo '{\"status\":\"loading\"}'")
    env = _env(tmp_path, bin_, A770B_HEALTH_PAUSE="0.1", XDG_CONFIG_HOME=str(tmp_path / "xdg"))
    env.pop("A770B_HEALTH_TRIES", None)
    record = Path(env["A770B_DATA"]) / "logs" / "start-wait"
    start = subprocess.Popen(["bash", str(SERVE), "start", GGUF, "8192"], env=env, cwd=ROOT,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert _until(lambda: record.exists() or (tmp_path / "data/logs/llamacpp-a770.cid").exists())
        time.sleep(0.5)
        stop = subprocess.run(["bash", str(ROOT / "skills/local-build/scripts/local-build.sh"), verb], env=env,
                              cwd=ROOT, capture_output=True, text=True, timeout=150)
        _, err = start.communicate(timeout=60)
        assert start.returncode == 3 and "ended by a stop request" in err, err
        containers = json.loads((tmp_path / "docker.state.json").read_text())["containers"]
        if torn_down:
            assert stop.returncode == 0 and "ended the waiting start" in stop.stdout, stop.stdout + stop.stderr
            assert containers == []
        else:
            assert stop.returncode == 3, stop.stdout + stop.stderr
            assert "card is NOT free" in stop.stderr and "ended the waiting start" not in stop.stdout
            assert containers
        assert not record.exists() and not record.with_name("start-wait.stop").exists()
    finally:
        if start.poll() is None:
            os.killpg(start.pid, 9)
            start.communicate()


def test_a_request_for_another_start_is_ignored(tmp_path):
    env = _world(tmp_path, {})
    script = "\n".join([
        f'. "{HARNESS}/env.sh"; . "{HARNESS}/guard.sh"',
        "start_wait_begin",
        'echo "1 2" > "$A770B_DATA/logs/start-wait.stop"',
        "start_wait_asked && echo asked || echo ignored",
        "start_wait_done",
        "start_wait_stop; echo stop-rc=$?",
    ])
    run = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    assert run.stdout.split() == ["ignored", "stop-rc=1"], run.stdout + run.stderr


def test_a_stopped_reload_rolls_back(tmp_path):
    from test_reload import LOCAL_BUILD_SH, _serve_env, _write_live_sidecar

    env = _serve_env(tmp_path)
    log = Path(env["SERVE_LOG"])
    # the new profile's load waits; the old one's comes up at once
    _exe(Path(env["SERVE"]), textwrap.dedent(f"""\
        #!/usr/bin/env bash
        . "{HARNESS}/env.sh"; . "{HARNESS}/guard.sh"
        echo "$1" >> "$SERVE_LOG"
        [ "$1" = health ] && {{ echo ready; exit 0; }}
        [ "$1" = start ] || exit 0
        [ "$(grep -c '^start$' "$SERVE_LOG")" = 1 ] || exit 0
        start_wait_begin
        for _ in $(seq 1 600); do
          start_wait_asked && {{ start_wait_result clean; start_wait_done; exit 3; }}
          sleep 0.1
        done
        exit 0
        """))
    live = subprocess.Popen(["sleep", "90"])
    serve = None
    try:
        _write_live_sidecar(env, live.pid)
        serve = subprocess.Popen(["bash", str(LOCAL_BUILD_SH), "serve", "qwen35-9b-q4km-sycl"], env=env, cwd=ROOT,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert _until(lambda: (Path(env["A770B_DATA"]) / "logs" / "start-wait").exists())
        stop = subprocess.run(["bash", str(LOCAL_BUILD_SH), "stop"], env=env, cwd=ROOT,
                              capture_output=True, text=True, timeout=150)
        out, err = serve.communicate(timeout=90)
        assert stop.returncode == 0, stop.stdout + stop.stderr
        assert "reload failed: rolling back to qwen35-9b-q4km-vulkan" in out, out + err
        assert log.read_text().split().count("start") == 2
    finally:
        if serve and serve.poll() is None:
            serve.kill()
            serve.communicate()
        live.kill()
        live.wait()


def test_stop_ends_a_waiting_strata_start(tmp_path, monkeypatch):
    import strata_managed

    record = tmp_path / "data" / "logs" / "start-wait"
    record.parent.mkdir(parents=True)
    mine = f"{os.getpid()} {strata_managed.process_identity(os.getpid())}"
    assert not strata_managed.start_wait_asked(record, mine)
    record.with_name("start-wait.stop").write_text("1 2\n")
    assert not strata_managed.start_wait_asked(record, mine)
    record.with_name("start-wait.stop").write_text(mine + "\n")
    assert strata_managed.start_wait_asked(record, mine)
    assert record.with_name("start-wait.ended").read_text().split("\n")[:2] == [mine, "asked"]


@pytest.mark.parametrize("torn_down", [True, False])
def test_stop_reports_how_a_strata_teardown_ended(config, launch, monkeypatch, tmp_path, torn_down):
    import strata_managed

    record_dir = tmp_path / "data" / "logs"
    record_dir.mkdir(parents=True)
    state_path = record_dir / "strata-instance.json"
    real_stop = strata_managed.stop
    monkeypatch.setattr(strata_managed, "health_matches", lambda state, key: False)  # never ready
    if not torn_down:
        def refuses(path, expected=None):
            raise ValueError("owned Strata processes remain alive; retaining ownership record")
        monkeypatch.setattr(strata_managed, "stop", refuses)
    env = _world(tmp_path, {})
    asked = {}

    def ask():
        _until(lambda: (record_dir / "start-wait").exists())
        asked["run"] = subprocess.run(
            ["bash", "-c", f'. "{HARNESS}/env.sh"; . "{HARNESS}/guard.sh"; start_wait_stop'],
            env=env, capture_output=True, text=True, timeout=150)

    thread = threading.Thread(target=ask)
    thread.start()
    try:
        with pytest.raises(ValueError):
            # the ready limit only keeps a broken build from hanging the test
            strata_managed.start(state_path, config.resolve(), 8192, 60.0)
        thread.join(timeout=150)
        run = asked["run"]
        if torn_down:
            assert run.returncode == 0, run.stdout + run.stderr
        else:
            assert run.returncode == 3 and "card is NOT free" in run.stderr, run.stdout + run.stderr
        assert not (record_dir / "start-wait").exists()
    finally:
        thread.join(timeout=150)
        monkeypatch.setattr(strata_managed, "stop", real_stop)
        real_stop(state_path)


def test_a_stop_after_the_wait_ended_says_so(tmp_path):
    env = _world(tmp_path, {})
    logs = tmp_path / "data" / "logs"
    # a waiter that finishes without reading the request
    script = "\n".join([
        f'. "{HARNESS}/env.sh"; . "{HARNESS}/guard.sh"',
        'bash -c \'. "$1/env.sh"; . "$1/guard.sh"; start_wait_begin; '
        'until [ -f "$A770B_DATA/logs/start-wait.stop" ]; do sleep 0.05; done; start_wait_done; sleep 1\' '
        f'_ "{HARNESS}" >/dev/null 2>&1 &',
        f'for _ in $(seq 1 200); do [ -f "{logs}/start-wait" ] && break; sleep 0.05; done',
        "start_wait_stop; echo rc=$?",
        "wait",
    ])
    run = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert "had already finished waiting" in run.stdout and "rc=1" in run.stdout, run.stdout + run.stderr
    assert not (logs / "start-wait.stop").exists()


def test_a_qualification_whose_load_was_stopped_is_recorded_stopped(tmp_path, monkeypatch):
    from test_qualify_e2e import ROOT as E2E_ROOT, _argv, _lines_until, _serve_engine, _tails, _world as e2e_world

    server = proc = None
    hold = tmp_path / "health-hold"
    hold.write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("E2E_HEALTH_HOLD", str(hold))
    try:
        env = e2e_world(tmp_path, port=9, engine="llama.cpp")
        server = _serve_engine()
        env["A770B_PORT"] = str(server.server_address[1])
        env["A770B_HEALTH_PAUSE"] = "0.2"
        env.pop("A770B_HEALTH_TRIES", None)
        proc = subprocess.Popen(_argv(env, stages="s0-design"), cwd=E2E_ROOT, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        found, early = _lines_until(proc, 90)
        job = Path(found["directory"])
        assert _until(lambda: (Path(env["A770B_DATA"]) / "logs" / "start-wait").exists()), early + _tails(job)
        stop = subprocess.run(["bash", str(E2E_ROOT / "skills/local-build/scripts/local-build.sh"), "stop"],
                              env=env, cwd=E2E_ROOT, capture_output=True, text=True, timeout=150)
        assert stop.returncode == 0, stop.stdout + stop.stderr
        proc.communicate(timeout=120)
        status = json.loads((job / "status.json").read_text(encoding="utf-8"))
        assert (status["state"], status["reason"]) == ("stopped", "stopped"), _tails(job)
        assert (job / "STOPPED").is_file() and not (job / "FAILED").exists()
    finally:
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, 9)
            proc.communicate()
        if server is not None:
            server.shutdown()
            server.server_close()


def test_a_new_wait_leaves_the_last_result_to_be_read(tmp_path):
    env = _world(tmp_path, {})
    script = "\n".join([
        f'. "{HARNESS}/env.sh"; . "{HARNESS}/guard.sh"',
        "start_wait_begin",
        'echo "$A770B_START_WAIT_ID" > "$A770B_DATA/logs/start-wait.stop"',
        "start_wait_asked; start_wait_result clean; start_wait_done",
        "start_wait_begin",
        'cat "$A770B_DATA/logs/start-wait.ended"',
    ])
    run = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    assert run.stdout.split()[-1] == "clean", run.stdout + run.stderr


# ── watchdog: a long decode that logs nothing ────────────────────────────────────────────────────────────

def _decode_watch(tmp_path, monkeypatch, counter, expect):
    from test_qualify_watch import arm_clock, run_case, ts

    arm_clock()
    polls = tmp_path / "metric-polls"
    metrics = _exe(tmp_path / "metrics.sh", f'#!/bin/bash\necho x >> {polls}\n'
                   f'echo "llamacpp:tokens_predicted_total 5"\necho "llamacpp:n_decode_total {counter}"\n')
    monkeypatch.setenv("WD_METRICS_BIN", str(metrics))
    launch = f"{ts(1)} I slot launch_slot_: id  0 | task 1 | processing task, is_child = 0"
    run_case(tmp_path, "decode", [[launch]] * 14, expect=expect)


def test_watchdog_moving_token_counters_are_progress(tmp_path, monkeypatch):
    _decode_watch(tmp_path, monkeypatch, f"$(wc -l < {tmp_path}/metric-polls)", expect=0)


def test_watchdog_still_counters_and_no_lines_is_a_stall(tmp_path, monkeypatch):
    _decode_watch(tmp_path, monkeypatch, "7", expect=1)


# ── a limit that is not a number is refused ──────────────────────────────────────────────────────────────

LIMITS = ["A770B_HEALTH_TRIES", "A770B_WATCH_BACKSTOP_S", "A770B_STRATA_READY_S", "A770B_SMOKE_MAX_TIME",
          "A770B_SWEEP_MAX_TIME", "A770B_PROBE_MAX_TIME", "A770B_BENCH_MAX_TIME", "A770B_BENCH_HTTP_MAX_TIME",
          "A770B_REVIEW_MAX_TIME", "A770B_TOKENIZE_MAX_TIME", "A770B_OVERHEAD_TIMEOUT",
          "A770B_OPENCODE_FETCH_MAX_TIME"]


@pytest.mark.parametrize("name", LIMITS)
def test_qualify_start_refuses_a_limit_that_is_not_a_number(tmp_path, name):
    env = _world(tmp_path, {}, **{name: "2h"})
    run = subprocess.run(["bash", str(HARNESS / "qualify.sh"), "start", "--engine", "llama", "--model", "m.gguf",
                          "--dry-run"], env=env, capture_output=True, text=True)
    assert run.returncode == 2 and f"{name} must be a number" in run.stderr, run.stderr


@pytest.mark.parametrize("name,argv", [
    ("A770B_SMOKE_MAX_TIME", ["qualify_smoke.sh", "{tmp}"]),
    ("A770B_SWEEP_MAX_TIME", ["ctx_sweep.sh", "1000"]),
    ("A770B_PROBE_MAX_TIME", ["depth_probe.sh", "1000"]),
    ("A770B_BENCH_MAX_TIME", ["bench_model.sh", "l", "m.gguf", "4096"]),
    ("A770B_HEALTH_TRIES", ["bench_model.sh", "l", "m.gguf", "4096"]),
    ("A770B_BENCH_HTTP_MAX_TIME", ["bench_http.sh", "--base-url", "http://127.0.0.1:9", "--served-model-name", "m",
                                   "--tokenizer", "/models/t", "--dry-run"]),
    ("A770B_WATCH_BACKSTOP_S", ["qualify_watch.sh", "{tmp}", "{tmp}/cid"]),
])
def test_each_script_refuses_a_limit_that_is_not_a_number(tmp_path, name, argv):
    env = _world(tmp_path, REPLY, **{name: "ten", "A770B_CORPUS_FILE": str(tmp_path / "corpus.py")})
    (tmp_path / "corpus.py").write_text("x = 1\n")
    args = [part.format(tmp=tmp_path) for part in argv]
    run = subprocess.run(["bash", str(HARNESS / args[0]), *args[1:]], env=env, capture_output=True, text=True,
                         timeout=60)
    assert run.returncode == 2 and f"{name} must be a number" in run.stderr, f"{run.returncode} {run.stderr}"


def test_container_start_refuses_tries_that_are_not_a_number(tmp_path):
    run = _load(tmp_path, A770B_HEALTH_TRIES="many")
    assert run.returncode == 2 and "A770B_HEALTH_TRIES must be a number" in run.stderr, run.stderr


def test_python_limit_readers_refuse(monkeypatch):
    monkeypatch.setenv("A770B_TOKENIZE_MAX_TIME", "inf")
    with pytest.raises(SystemExit, match="must be a number"):
        prompt_budget._post("http://127.0.0.1:9", "", "/tokenize", {})


# ── the benchmark wrapper must take ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("runner", [
    "import aiohttp\n\ndef session():\n    return aiohttp.ClientTimeout(total=3600)\n\nEXTRA = 'ClientTimeout('\n",
    "from aiohttp import ClientTimeout\n\ndef session():\n    return ClientTimeout(total=3600)\n",
])
def test_benchy_refuses_a_package_it_cannot_patch(tmp_path, runner):
    run = _benchy(tmp_path, runner=runner)
    assert run.returncode != 0 and "llama-benchy changed" in run.stderr, run.stdout + run.stderr
    assert "done" not in run.stdout


def test_bench_http_recorded_command_names_the_wrapper(tmp_path):
    run = subprocess.run(["bash", str(HARNESS / "bench_http.sh"), "--base-url", "http://127.0.0.1:9",
                          "--served-model-name", "m", "--tokenizer", "/models/tok", "--dry-run"],
                         env=_world(tmp_path, {}), capture_output=True, text=True)
    assert "bench_benchy.py" in run.stdout, run.stdout + run.stderr
