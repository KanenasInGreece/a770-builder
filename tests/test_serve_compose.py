#!/usr/bin/env python3
"""Tests for the container backend (A770B_SERVE=compose): harness/serve_compose.sh and harness/compose_override.py.

They never run docker, never open the card and never bind a port. A fake `docker`, `curl`, `pgrep` and `nvtop` on
PATH record what the script asked for and answer the canned lines it reads, so the wiring rules can be checked
offline: the profile row becomes llama-server argv, the envelope is the compose file, the VRAM cap and the
live-backend sidecar stay on the host, the start path recreates behind the server entrypoint, and a bench is a
one-shot /app/llama-bench in the same image.
"""

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVE = ROOT / "harness" / "serve_compose.sh"
OVERRIDE_PY = ROOT / "harness" / "compose_override.py"
ENVELOPE = ROOT / "compose" / "a770-vulkan.yaml"
ENV_EXAMPLE = ROOT / "compose" / "a770-vulkan.env.example"
SYCL_ENVELOPE = ROOT / "compose" / "a770-sycl.yaml"
SYCL_ENV_EXAMPLE = ROOT / "compose" / "a770-sycl.env.example"
VLLM_ENVELOPE = ROOT / "compose" / "vllm.yaml"
VLLM_ENV_EXAMPLE = ROOT / "compose" / "vllm.env.example"
GGUF = "Qwen3.5-9B-Q4_K_M.gguf"


def _make_bin(dir_: Path, name: str, body: str) -> Path:
    p = dir_ / name
    p.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return p


def _fake_runtime(tmp_path: Path, *, ps_id: str = "cid123", host_pid: str = "4242", running: bool = True,
                  down_clears: bool = True, up_fails: bool = False, exited: bool = False,
                  stop_fails: bool = False, rm_fails: bool = False, partial_create: bool = False,
                  replace_with_id: str = "", daemon_unreachable: bool = False,
                  inspect_error: str = ""):
    """A bin dir with fake docker/curl/pgrep/nvtop; returns (bin_dir, docker_log_path).

    The fake docker uses exact argv parsing (no bash string-globbing against `docker run -c`),
    models container state, `--no-trunc` full IDs, `--filter label=...`, `compose up` labels
    from the JSON override file, partial creation, container replacement, and daemon errors.
    """
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    state_file = tmp_path / "docker.state.json"
    init_containers = []
    if running:
        init_containers.append({
            "id": ps_id,
            "name": "a770-builder-llama-1",
            "project": "a770-builder",
            "service": "llama",
            "running": not exited,
            "pid": "0" if exited else host_pid,
            "labels": {
                "com.docker.compose.project": "a770-builder",
                "com.docker.compose.service": "llama",
            },
        })
    state_file.write_text(json.dumps({"containers": init_containers}), encoding="utf-8")
    cfg_file = tmp_path / "docker.cfg.json"
    cfg_file.write_text(json.dumps({
        "ps_id": ps_id,
        "host_pid": host_pid,
        "down_clears": down_clears,
        "up_fails": up_fails,
        "exited": exited,
        "stop_fails": stop_fails,
        "rm_fails": rm_fails,
        "partial_create": partial_create,
        "replace_with_id": replace_with_id,
        "daemon_unreachable": daemon_unreachable,
        "inspect_error": inspect_error,
    }), encoding="utf-8")
    docker_script = f'''#!/usr/bin/env python3
import json, os, re, sys, time
from pathlib import Path

args = sys.argv[1:]
log_path = Path({str(log)!r})
state_path = Path({str(state_file)!r})
cfg = json.loads(Path({str(cfg_file)!r}).read_text(encoding="utf-8"))

with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")

state = json.loads(state_path.read_text(encoding="utf-8"))

def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")

def daemon_down():
    return cfg.get("daemon_unreachable") or os.environ.get("FAKE_DOCKER_UNREACHABLE") == "1"

def split_compose(rest):
    project = "a770-builder"
    files = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--env-file" and i + 1 < len(rest):
            i += 2
        elif a == "-p" and i + 1 < len(rest):
            project = rest[i + 1]
            i += 2
        elif a == "-f" and i + 1 < len(rest):
            files.append(rest[i + 1])
            i += 2
        else:
            break
    return project, files, rest[i:]

def override_labels(files):
    labels = {{}}
    for fp in files:
        try:
            doc = json.loads(Path(fp).read_text(encoding="utf-8"))
        except Exception:
            continue
        lbls = ((doc.get("services") or {{}}).get("llama") or {{}}).get("labels")
        if isinstance(lbls, dict):
            labels.update(lbls)
    return labels

def match_cid(cid):
    for c in state["containers"]:
        if c["id"] == cid or c.get("name") == cid or (len(cid) >= 4 and c["id"].startswith(cid)):
            return c
    return None

if args[:2] == ["compose", "version"]:
    print("Docker Compose version v2.30.0")
    sys.exit(0)

if args and args[0] == "compose":
    if daemon_down():
        print("Cannot connect to the Docker daemon at unix:///var/run/docker.sock", file=sys.stderr)
        sys.exit(1)
    project, files, tail = split_compose(args[1:])
    cmd = tail[0] if tail else ""
    if cmd == "down":
        if cfg["down_clears"]:
            state["containers"] = [c for c in state["containers"] if c.get("project") != project]
            save()
        sys.exit(0)
    if cmd == "up":
        lbls = {{
            "com.docker.compose.project": project,
            "com.docker.compose.service": "llama",
            "com.docker.compose.project.config_files": ",".join(files),
        }}
        lbls.update(override_labels(files))
        if cfg["partial_create"]:
            state["containers"] = [c for c in state["containers"] if c.get("project") != project]
            state["containers"].append({{
                "id": cfg["ps_id"],
                "name": f"{{project}}-llama-1",
                "project": project,
                "service": "llama",
                "running": False,
                "pid": "0",
                "labels": lbls,
            }})
            save()
            print("docker compose up failed after creating container", file=sys.stderr)
            sys.exit(1)
        if cfg["up_fails"]:
            print("docker compose up failed", file=sys.stderr)
            sys.exit(1)
        state["containers"] = [c for c in state["containers"] if c.get("project") != project]
        if cfg["replace_with_id"]:
            state["containers"].append({{
                "id": cfg["replace_with_id"],
                "name": f"{{project}}-llama-1",
                "project": project,
                "service": "llama",
                "running": True,
                "pid": cfg["host_pid"],
                "labels": {{"com.docker.compose.project": project, "com.docker.compose.service": "llama"}},
            }})
        else:
            state["containers"].append({{
                "id": cfg["ps_id"],
                "name": f"{{project}}-llama-1",
                "project": project,
                "service": "llama",
                "running": not cfg["exited"],
                "pid": "0" if cfg["exited"] else cfg["host_pid"],
                "labels": lbls,
            }})
        save()
        sys.exit(0)
    if cmd == "ps":
        show_all = "--all" in tail or "-a" in tail
        for c in state["containers"]:
            if c.get("project") != project:
                continue
            if not show_all and not c.get("running"):
                continue
            print(c["id"])
        sys.exit(0)
    sys.exit(0)

if args and args[0] == "ps":
    if daemon_down():
        print("Cannot connect to the Docker daemon at unix:///var/run/docker.sock", file=sys.stderr)
        sys.exit(1)
    show_all = any(a == "--all" or (a.startswith("-") and not a.startswith("--") and "a" in a) for a in args[1:])
    no_trunc = "--no-trunc" in args[1:]
    want_labels = {{}}
    want_id = None
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--filter" and i + 1 < len(args):
            flt = args[i + 1]
            if flt.startswith("label="):
                k, v = flt[len("label="):].split("=", 1)
                want_labels[k] = v
            elif flt.startswith("id="):
                want_id = flt[len("id="):]
            i += 2
            continue
        if a.startswith("--filter="):
            flt = a[len("--filter="):]
            if flt.startswith("label="):
                k, v = flt[len("label="):].split("=", 1)
                want_labels[k] = v
            elif flt.startswith("id="):
                want_id = flt[len("id="):]
        i += 1
    for c in state["containers"]:
        if not show_all and not c.get("running"):
            continue
        clbls = c.get("labels") or {{}}
        if any(clbls.get(k) != v for k, v in want_labels.items()):
            continue
        if want_id is not None and not (c["id"] == want_id or c["id"].startswith(want_id)):
            continue
        print(c["id"] if no_trunc else c["id"][:12])
    sys.exit(0)

if args[:2] == ["image", "inspect"]:
    if daemon_down():
        print("Cannot connect to the Docker daemon at unix:///var/run/docker.sock", file=sys.stderr)
        sys.exit(1)
    if args[-1] in os.environ.get("FAKE_DOCKER_MISSING_IMAGES", "").split():
        print(f"Error: No such image: {{args[-1]}}", file=sys.stderr)
        sys.exit(1)
    print("sha256:0000000000000000000000000000000000000000000000000000000000000000")
    sys.exit(0)

if args and args[0] == "inspect":
    if daemon_down():
        print("Cannot connect to the Docker daemon at unix:///var/run/docker.sock", file=sys.stderr)
        sys.exit(1)
    inspect_err = os.environ.get("FAKE_DOCKER_INSPECT_ERROR") or cfg.get("inspect_error")
    if inspect_err:
        print(inspect_err, file=sys.stderr)
        sys.exit(1)
    fmt = ""
    cid = args[-1]
    if "-f" in args:
        idx = args.index("-f")
        if idx + 1 < len(args):
            fmt = args[idx + 1]
    elif "--format" in args:
        idx = args.index("--format")
        if idx + 1 < len(args):
            fmt = args[idx + 1]
    c = match_cid(cid)
    if c is None:
        print(f"Error: No such object: {{cid}}", file=sys.stderr)
        sys.exit(1)
    lbl_m = re.search(r'index \\.Config\\.Labels "([^"]+)"', fmt)
    if lbl_m:
        print((c.get("labels") or {{}}).get(lbl_m.group(1), ""))
    elif "{{{{.Id}}}}" in fmt:
        print(c["id"])
    elif "{{{{.Name}}}}" in fmt:
        print("/" + c.get("name", f"{{c.get('project', 'a770-builder')}}-{{c.get('service', 'llama')}}-1"))
    elif "{{{{.Image}}}}" in fmt:
        print(c.get("image", ""))
    elif "{{{{.State.Running}}}}" in fmt:
        print("true" if c.get("running") else "false")
    elif "{{{{.State.Pid}}}}" in fmt:
        print(c.get("pid", "0"))
    else:
        print("")
    sys.exit(0)

if args and args[0] == "run":
    sys.exit(0)

if args and args[0] == "logs":
    if daemon_down():
        print("Cannot connect to the Docker daemon at unix:///var/run/docker.sock", file=sys.stderr)
        sys.exit(1)
    cid = args[-1]
    c = match_cid(cid)
    if c is None:
        print(f"Error: No such container: {{cid}}", file=sys.stderr)
        sys.exit(1)
    print(os.environ.get("FAKE_DOCKER_LOG_TEXT", "engine refused the model"))
    sys.exit(0)

if args and args[0] == "stop":
    delay = os.environ.get("FAKE_DOCKER_STOP_SLEEP", "")
    if delay:
        try:
            time.sleep(float(delay))
        except ValueError:
            pass
    if cfg["stop_fails"] or daemon_down():
        sys.exit(1)
    cid = args[-1]
    c = match_cid(cid)
    if c is None:
        sys.exit(1)
    if cfg["down_clears"]:
        c["running"] = False
        save()
    sys.exit(0)

if args and args[0] == "rm":
    if cfg["rm_fails"] or daemon_down():
        sys.exit(1)
    cid = args[-1]
    before = len(state["containers"])
    if cfg["down_clears"]:
        state["containers"] = [c for c in state["containers"] if not (c["id"] == cid or c["id"].startswith(cid))]
        save()
        sys.exit(0 if len(state["containers"]) < before else 1)
    sys.exit(0)

sys.exit(0)
'''
    dp = bin_ / "docker"
    dp.write_text(docker_script, encoding="utf-8")
    dp.chmod(dp.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    _make_bin(bin_, "curl", 'echo \'{"ok": true}\'; exit 0')
    _make_bin(bin_, "pgrep", 'printf "%s\\n" ${FAKE_PGREP:-}')
    _make_bin(bin_, "nvtop", 'echo \'[{"device_name": "Intel Arc A770 DG2", "mem_total": 17179869184, "mem_used": 0, "mem_free": 17179869184}]\'')
    return bin_, log


def _env(tmp_path: Path, bin_=None, **overrides) -> dict:
    models = tmp_path / "models"
    models.mkdir(exist_ok=True)
    (models / GGUF).write_text("dummy\n", encoding="utf-8")
    env = dict(os.environ)
    for _name in (
        "A770B_MODEL_STORE", "A770B_MODEL_SHA256", "A770B_MODEL_MOUNT_DIR",
        "A770B_MODEL_VOLUME_OPTS", "A770B_SGLANG_MOUNT_AT", "A770B_SGLANG_MOUNT_SPEC",
        "A770B_RESOLVED_MODEL",
        "A770B_MODEL_IN_CONTAINER",
    ):
        env.pop(_name, None)
    env.update(
        A770B_PROJECT=str(ROOT),
        A770B_DATA=str(tmp_path / "data"),
        A770B_REFUSE="/nonexistent",
        A770B_SERVE="compose",
        A770B_CARD_MODE="inference",
        A770B_MODELS=str(models),
        A770B_ALLOW_NO_NVTOP="1",
        A770B_GPU_MATCH="DG2",                  # matches the fake nvtop's "Intel Arc A770 DG2"
        A770B_VRAM_CAP_GIB="15.3",              # the card knob serve's post-load cap check reads
        A770B_MIN_AVAIL_MB="1",                 # keep the budget-gate tests hermetic on a small CI box
        A770B_API_KEY_FILE=str(tmp_path / "api.key"),
        A770B_COMPOSE_FILE=str(ENVELOPE),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "a770-vulkan.env"),
        A770B_SERVED_BACKEND="vulkan",
        # the envelope's image/DRM/GID values, as the gitignored env file would supply them
        A770B_LLAMA_IMAGE="ghcr.io/ggml-org/llama.cpp:full-vulkan",
        A770B_DRM_CARD="/dev/dri/card0",
        A770B_DRM_RENDER="/dev/dri/renderD128",
        A770B_RENDER_GID="105",
        A770B_VIDEO_GID="39",
        A770B_DOCKER="docker",
        A770B_HOST="127.0.0.1",
        A770B_PORT="9",
        A770B_PROFILES_FILE="",
        FAKE_DOCKER_LOG=str(tmp_path / "docker.log"),
        FAKE_PGREP="",
    )
    if bin_ is not None:
        env["PATH"] = f"{bin_}:{env['PATH']}"
    env.update(overrides)
    return env


def _run(env, *args):
    return subprocess.run(["bash", str(SERVE), *args], capture_output=True, text=True, cwd=ROOT, env=env)


def _record_mount_env(bin_dir: Path, log: Path) -> None:
    """Wrap the fake docker so each call records the mount variables it received."""
    real = bin_dir / "docker"
    target = bin_dir / "docker.real"
    real.rename(target)
    wrapper = bin_dir / "docker"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"p = Path({str(log)!r})\n"
        "rows = json.loads(p.read_text(encoding='utf-8')) if p.exists() else []\n"
        "rows.append({\n"
        "    'args': sys.argv[1:],\n"
        "    'mount': os.environ.get('A770B_MODEL_MOUNT_DIR'),\n"
        "    'volume': os.environ.get('A770B_MODEL_VOLUME_OPTS'),\n"
        "})\n"
        "p.write_text(json.dumps(rows), encoding='utf-8')\n"
        f"os.execv({str(target)!r}, [{str(target)!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _argv_lines(stdout: str):
    return [ln[len("argv: "):] for ln in stdout.splitlines() if ln.startswith("argv: ")]


def test_plan_builds_the_container_argv_and_touches_no_docker(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    r = _run(_env(tmp_path, bin_), "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    assert "entrypoint: /app/llama-server" in r.stdout
    argv = _argv_lines(r.stdout)
    # the binary is the ENTRYPOINT; it must not also be an argv word, or compose runs entrypoint + command and
    # execs /app/llama-server /app/llama-server …
    assert argv[0] == "-m" and "/app/llama-server" not in argv
    assert f"/models/{GGUF}" in argv
    assert "/run/a770b/api.key" in argv
    assert argv[argv.index("--host") + 1] == "0.0.0.0"
    assert argv[argv.index("--port") + 1] == "8080"
    assert argv[argv.index("-ub") + 1] == "512"
    # --no-mmap was removed upstream (the image rejects it); --load-mode none is the replacement
    assert "--no-mmap" not in argv
    assert argv[argv.index("--load-mode") + 1] == "none"
    assert not log.exists(), "plan must not invoke docker"


def test_plan_defaults_load_mode_none_and_keeps_a_caller_load_mode(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_)
    default = _run(env, "plan", GGUF, "8192")
    assert default.returncode == 0, default.stderr
    argv = _argv_lines(default.stdout)
    assert argv[argv.index("-fa") + 1] == "on"
    assert argv[argv.index("--load-mode") + 1] == "none"
    assert "--no-mmap" not in argv

    spaced = _run(
        env, "plan", GGUF, "8192",
        "-ot", "per_layer_token_embd=CPU", "--load-mode", "mmap", "--lazy-mode", "on",
    )
    assert spaced.returncode == 0, spaced.stderr
    argv = _argv_lines(spaced.stdout)
    assert argv[argv.index("-fa") + 1] == "on"
    assert argv[argv.index("--load-mode") + 1] == "mmap"
    assert argv.count("--load-mode") == 1
    assert "none" not in argv
    assert argv[argv.index("-ot") + 1] == "per_layer_token_embd=CPU"
    assert argv[argv.index("--lazy-mode") + 1] == "on"
    assert "--no-mmap" not in argv

    short = _run(env, "plan", GGUF, "8192", "-lm", "mmap")
    assert short.returncode == 0, short.stderr
    argv = _argv_lines(short.stdout)
    assert argv[argv.index("-lm") + 1] == "mmap"
    assert "--load-mode" not in argv
    assert "--no-mmap" not in argv

    equals = _run(env, "plan", GGUF, "8192", "--load-mode=mmap")
    assert equals.returncode == 0, equals.stderr
    argv = _argv_lines(equals.stdout)
    assert "--load-mode=mmap" in argv
    assert "--load-mode" not in argv
    assert "--no-mmap" not in argv


def test_bench_speed_dry_run_forwards_llama_bench_extra_without_a_second_load_mode(tmp_path):
    registry = json.loads((ROOT / "config" / "registry" / "a770.display.json").read_text(encoding="utf-8"))
    qwen = "qwen35-9b-q4km-vulkan"
    gemma = "gemma4-8b-e4b-q4km-vulkan"
    registry["profiles"][qwen]["extra"] += (
        " -ncmoe 12 -ot per_layer_token_embd=CPU --load-mode mmap --lazy-mode=on"
    )
    reg_path = tmp_path / "profiles.json"
    reg_path.write_text(json.dumps(registry), encoding="utf-8")
    models = tmp_path / "models"
    models.mkdir()
    (models / registry["profiles"][qwen]["model"]).write_bytes(b"q")
    (models / registry["profiles"][gemma]["model"]).write_bytes(b"g")
    bin_, _log = _fake_runtime(tmp_path)
    env = _env(
        tmp_path, bin_,
        HOME=str(tmp_path / "home"),
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_MODELS=str(models),
        A770B_PROFILES_FILE=str(reg_path),
        A770B_VK_DEVICE_SELECT="8086:56a0!",
        A770B_LLAMA_IMAGE="example.invalid/llama:test",
    )
    (tmp_path / "home").mkdir()
    (tmp_path / "xdg").mkdir()

    forwarded = subprocess.run(
        ["bash", str(ROOT / "harness" / "bench_speed.sh"), qwen, "--dry-run"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert forwarded.returncode == 0, forwarded.stdout + forwarded.stderr
    text = forwarded.stdout
    assert "-ncmoe" in text and "12" in text
    assert "-ot" in text and "per_layer_token_embd=CPU" in text
    assert "--load-mode" in text and "mmap" in text
    assert "--load-mode none" not in text
    assert text.count("--load-mode") == 1
    assert "--lazy-mode" in text and "on" in text

    plain = subprocess.run(
        ["bash", str(ROOT / "harness" / "bench_speed.sh"), gemma, "--dry-run"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert plain.returncode == 0, plain.stdout + plain.stderr
    assert "--load-mode" in plain.stdout and "none" in plain.stdout
    assert plain.stdout.count("--load-mode") == 1


def _bench_ot_values(text: str) -> list[str]:
    words = shlex.split(text)
    values = []
    index = 0
    while index < len(words):
        word = words[index]
        if word == "-ot" and index + 1 < len(words):
            values.append(words[index + 1])
            index += 2
            continue
        if word.startswith("-ot="):
            values.append(word.split("=", 1)[1])
        index += 1
    return values


def test_bench_speed_dry_run_merges_override_tensor_lists_with_semicolons(tmp_path):
    registry = json.loads((ROOT / "config" / "registry" / "a770.display.json").read_text(encoding="utf-8"))
    qwen = "qwen35-9b-q4km-vulkan"
    reg_path = tmp_path / "profiles.json"
    models = tmp_path / "models"
    models.mkdir()
    (models / registry["profiles"][qwen]["model"]).write_bytes(b"q")
    bin_, _log = _fake_runtime(tmp_path)
    env = _env(
        tmp_path, bin_,
        HOME=str(tmp_path / "home"),
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_MODELS=str(models),
        A770B_PROFILES_FILE=str(reg_path),
        A770B_VK_DEVICE_SELECT="8086:56a0!",
        A770B_LLAMA_IMAGE="example.invalid/llama:test",
    )
    (tmp_path / "home").mkdir()
    (tmp_path / "xdg").mkdir()

    base_extra = registry["profiles"][qwen]["extra"]

    def dry_run(extra: str) -> str:
        registry["profiles"][qwen]["extra"] = base_extra + extra
        reg_path.write_text(json.dumps(registry), encoding="utf-8")
        done = subprocess.run(
            ["bash", str(ROOT / "harness" / "bench_speed.sh"), qwen, "--dry-run"],
            cwd=ROOT, env=env, capture_output=True, text=True,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout

    comma = dry_run(" -ncmoe 12 -ot a=CPU,b=CPU --load-mode mmap")
    assert _bench_ot_values(comma) == ["a=CPU;b=CPU"]
    assert "--load-mode none" not in comma
    assert "-ncmoe" in comma

    repeated = dry_run(" -ot a=CPU -ot b=CPU")
    assert _bench_ot_values(repeated) == ["a=CPU;b=CPU"]


def test_bench_speed_dry_run_preserves_override_tensor_brace_quantifiers(tmp_path):
    registry = json.loads((ROOT / "config" / "registry" / "a770.display.json").read_text(encoding="utf-8"))
    qwen = "qwen35-9b-q4km-vulkan"
    registry["profiles"][qwen]["extra"] += (
        r" -ot 'blk\.[0-9]{1,2}\.ffn_exps=CPU,per_layer_token_embd=CPU'"
    )
    reg_path = tmp_path / "profiles.json"
    reg_path.write_text(json.dumps(registry), encoding="utf-8")
    models = tmp_path / "models"
    models.mkdir()
    (models / registry["profiles"][qwen]["model"]).write_bytes(b"q")
    bin_, _log = _fake_runtime(tmp_path)
    env = _env(
        tmp_path, bin_,
        HOME=str(tmp_path / "home"),
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_MODELS=str(models),
        A770B_PROFILES_FILE=str(reg_path),
        A770B_VK_DEVICE_SELECT="8086:56a0!",
        A770B_LLAMA_IMAGE="example.invalid/llama:test",
    )
    (tmp_path / "home").mkdir()
    (tmp_path / "xdg").mkdir()

    done = subprocess.run(
        ["bash", str(ROOT / "harness" / "bench_speed.sh"), qwen, "--dry-run"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert _bench_ot_values(done.stdout) == [
        r"blk\.[0-9]{1,2}\.ffn_exps=CPU;per_layer_token_embd=CPU"
    ]


def test_plan_carries_metrics_and_verbosity_4_on_vulkan_and_sycl_never_on_vllm(tmp_path):
    # C11-W2: --metrics -lv 4 feeds the stage-counter diff and the engine-evidence log parse; both llama.cpp
    # backends this harness serves carry it, and it must never leak into the vLLM argv (a different function,
    # _build_argv_vllm, builds that one)
    bin_, _ = _fake_runtime(tmp_path)
    r_vk = _run(_env(tmp_path, bin_, A770B_SERVED_BACKEND="vulkan"), "plan", GGUF, "8192")
    assert r_vk.returncode == 0, r_vk.stderr
    argv_vk = _argv_lines(r_vk.stdout)
    assert "--metrics" in argv_vk
    assert argv_vk[argv_vk.index("-lv") + 1] == "4"

    d2 = tmp_path / "sycl"; d2.mkdir()
    bin2, _ = _fake_runtime(d2)
    r_sycl = _run(_env(d2, bin2, A770B_SERVED_BACKEND="sycl"), "plan", GGUF, "8192")
    assert r_sycl.returncode == 0, r_sycl.stderr
    argv_sycl = _argv_lines(r_sycl.stdout)
    assert "--metrics" in argv_sycl
    assert argv_sycl[argv_sycl.index("-lv") + 1] == "4"

    d3 = tmp_path / "vllm"; d3.mkdir()
    bin3, _ = _fake_runtime(d3)
    env_vllm = _env(
        d3, bin3, A770B_SERVED_BACKEND="vllm", A770B_CARD_VRAM_TOTAL="32", A770B_VRAM_CAP_GIB="16.0",
        A770B_QUANT="gptq", TOOL_PARSER="qwen3_coder",
    )
    r_vllm = _run(env_vllm, "plan", GGUF, "8192")
    assert r_vllm.returncode == 0, r_vllm.stderr
    argv_vllm = _argv_lines(r_vllm.stdout)
    assert "--metrics" not in argv_vllm and "-lv" not in argv_vllm


def test_plan_carries_the_thinking_controls_and_the_extra_words(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, THINKING_MODE="on", THINKING_EFFORT="low")
    r = _run(env, "plan", GGUF, "4096", "--temp", "1.0")
    assert r.returncode == 0, r.stderr
    argv = _argv_lines(r.stdout)
    assert argv[argv.index("--reasoning") + 1] == "on"
    assert argv[argv.index("--reasoning-effort") + 1] == "low"
    assert argv[argv.index("--temp") + 1] == "1.0"


def test_plan_passes_the_budget_message_when_a_budget_is_set(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, THINKING_MODE="on", THINKING_BUDGET="10000")
    r = _run(env, "plan", GGUF, "4096")
    assert r.returncode == 0, r.stderr
    argv = _argv_lines(r.stdout)
    assert argv[argv.index("--reasoning-budget") + 1] == "10000"
    # the plan prints each argv word with %q, so the spaces (and commas) in the one message word come back escaped
    assert argv[argv.index("--reasoning-budget-message") + 1].replace("\\", "") == "budget spent, answer now"


def test_plan_omits_the_budget_message_when_no_budget_is_set(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, THINKING_MODE="on")
    r = _run(env, "plan", GGUF, "4096")
    assert r.returncode == 0, r.stderr
    argv = _argv_lines(r.stdout)
    assert "--reasoning-budget-message" not in argv


def test_plan_honours_an_explicit_budget_message_override(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, THINKING_MODE="on", THINKING_BUDGET="10000", THINKING_BUDGET_MESSAGE="answer-now")
    r = _run(env, "plan", GGUF, "4096")
    assert r.returncode == 0, r.stderr
    argv = _argv_lines(r.stdout)
    assert argv[argv.index("--reasoning-budget-message") + 1] == "answer-now"


def test_override_is_json_with_the_server_entrypoint_and_the_argv(tmp_path):
    out = tmp_path / "ov.json"
    argv = ["-m", "/models/x.gguf", "--chat-template-kwargs", '{"reasoning_effort":"low"}']
    r = subprocess.run([sys.executable, str(OVERRIDE_PY), "--entrypoint", "/app/llama-server", "--out", str(out), "--", *argv],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["services"]["llama"]["entrypoint"] == ["/app/llama-server"]
    assert doc["services"]["llama"]["command"] == argv

    # when --entrypoint is empty or absent, entrypoint is omitted so the envelope's entrypoint stands
    out_no_ep = tmp_path / "ov_no_ep.json"
    r2 = subprocess.run([sys.executable, str(OVERRIDE_PY), "--out", str(out_no_ep), "--", *argv],
                        capture_output=True, text=True)
    assert r2.returncode == 0, r2.stderr
    doc2 = json.loads(out_no_ep.read_text(encoding="utf-8"))
    assert "entrypoint" not in doc2["services"]["llama"]
    assert doc2["services"]["llama"]["command"] == argv

    out_blank = tmp_path / "ov_blank.json"
    r3 = subprocess.run([sys.executable, str(OVERRIDE_PY), "--entrypoint", "", "--out", str(out_blank), "--", *argv],
                        capture_output=True, text=True)
    assert r3.returncode == 0, r3.stderr
    doc3 = json.loads(out_blank.read_text(encoding="utf-8"))
    assert "entrypoint" not in doc3["services"]["llama"]
    assert doc3["services"]["llama"]["command"] == argv


def test_start_recreates_never_no_recreate_and_writes_the_host_pid(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_)
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    up = [c for c in calls if " up " in f" {c} "]
    assert up, calls
    assert any("--force-recreate" in c for c in up), calls
    assert not any("--no-recreate" in c for c in calls), calls
    ov = json.loads((Path(env["A770B_DATA"]) / "logs" / "compose-argv.override.json").read_text(encoding="utf-8"))
    svc = ov["services"]["llama"]
    cmd = svc["command"]
    # entrypoint + command must be ONE invocation: the binary is the entrypoint, never the first argv word
    assert svc["entrypoint"] == ["/app/llama-server"]
    assert cmd[0] == "-m" and f"/models/{GGUF}" in cmd and "/app/llama-server" not in cmd
    pidf = Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.pid"
    assert pidf.read_text(encoding="utf-8").strip() == "4242"
    _assert_start_line_names_cap_once(r.stdout, env["A770B_VRAM_CAP_GIB"])


def test_stop_runs_compose_down(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    r = _run(_env(tmp_path, bin_), "stop")
    assert r.returncode == 0, r.stderr
    assert any(" down" in f" {c} " for c in log.read_text(encoding="utf-8").splitlines())


def test_stop_sglang_parses_when_the_model_dir_is_empty(tmp_path):
    """compose ps and down both parse the volume. An empty model dir is not a spec, and stop still reaches both."""
    log = tmp_path / "docker.log"
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    _make_bin(bin_, "docker", f'''case " $* " in
  *" compose "*)
    if [ -z "${{A770B_SGLANG_MODEL_DIR:-}}" ]; then exit 1; fi
    printf '%s\\n' "$*" >> "{log}"
    exit 0;;
esac
exit 0''')
    _make_bin(bin_, "curl", "echo '{}'; exit 0")
    _make_bin(bin_, "pgrep", "exit 0")
    _make_bin(bin_, "nvtop", "echo '[]'")
    yaml_before = SGLANG_YAML.read_text(encoding="utf-8")
    example_before = SGLANG_ENV_EXAMPLE.read_text(encoding="utf-8")
    env = _env(
        tmp_path, bin_,
        A770B_SERVED_BACKEND="sglang",
        A770B_COMPOSE_FILE=str(SGLANG_YAML),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "no-sglang.env"),
        A770B_SGLANG_MODEL_DIR="",
        A770B_SGLANG_MODEL_NAME="model",
    )
    r = _run(env, "stop")
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert any(c.startswith("compose ") and " ps " in f" {c} " for c in calls), calls
    assert any(" down" in f" {c} " for c in calls), calls
    assert SGLANG_YAML.read_text(encoding="utf-8") == yaml_before
    assert SGLANG_ENV_EXAMPLE.read_text(encoding="utf-8") == example_before


def test_stop_reports_still_running_when_down_leaves_a_container(tmp_path):
    # a daemon that accepts `down` but leaves the container running must not be reported as a clean stop
    bin_, _ = _fake_runtime(tmp_path, down_clears=False)
    r = _run(_env(tmp_path, bin_), "stop")
    assert r.returncode == 3
    assert "still running" in r.stderr


def test_start_refuses_early_when_the_envelope_values_are_missing(tmp_path):
    # env file absent and none of the five envelope values set: refuse with the named fix, before any docker call
    bin_, log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, A770B_LLAMA_IMAGE="", A770B_DRM_CARD="", A770B_DRM_RENDER="",
               A770B_RENDER_GID="", A770B_VIDEO_GID="")
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 2
    assert "a770-vulkan.env.example" in r.stderr
    assert not log.exists()


def test_start_refuses_an_unset_or_non_numeric_vram_cap(tmp_path):
    # the cap has no default: an empty or non-finite value must refuse before the container starts, never fail
    # open on the float comparison after it is up
    for bad in ("", "abc", "nan", "inf", "15.3.3"):
        d = tmp_path / f"cap-{bad or 'empty'}"
        d.mkdir()
        bin_, log = _fake_runtime(d)
        r = _run(_env(d, bin_, A770B_VRAM_CAP_GIB=bad), "start", GGUF, "8192")
        assert r.returncode == 2, (bad, r.stdout, r.stderr)
        assert "A770B_VRAM_CAP_GIB" in r.stderr, (bad, r.stderr)


def test_start_fails_when_the_container_reports_no_live_pid(tmp_path):
    # `docker inspect` of a dead container prints 0; an empty inspect output is the same class of failure. Neither
    # may be accepted as a live server (a pidfile of 0 makes kill -0 0 always succeed).
    for dead in ("0", ""):
        d = tmp_path / f"dead-{dead or 'empty'}"
        d.mkdir()
        bin_, _ = _fake_runtime(d, host_pid=dead)
        r = _run(_env(d, bin_), "start", GGUF, "8192")
        assert r.returncode == 3, (dead, r.stdout, r.stderr)
        assert not (Path(d) / "data" / "logs" / "llamacpp-a770.pid").exists()


def test_start_reports_a_failed_up_plainly(tmp_path):
    bin_, log = _fake_runtime(tmp_path, up_fails=True)
    r = _run(_env(tmp_path, bin_), "start", GGUF, "8192")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "⛔ docker compose up failed" in r.stderr
    assert any(" up " in f" {c} " for c in log.read_text(encoding="utf-8").splitlines())


def test_bench_is_a_one_shot_llama_bench_in_the_same_image(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    r = _run(_env(tmp_path, bin_), "bench", "--", "-m", "/models/x.gguf", "-ngl", "99", "-o", "json")
    assert r.returncode == 0, r.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    run = [c for c in calls if " run " in f" {c} " and "llama-bench" in c]
    assert run, calls
    assert "--entrypoint /app/llama-bench" in run[0]
    assert "--rm" in run[0] and "--no-deps" in run[0]


def test_status_with_two_model_directories_passes_one_mount(tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    bin_, _log = _fake_runtime(tmp_path, running=False)
    recorded = tmp_path / "mount-env.json"
    _record_mount_env(bin_, recorded)
    done = _run(_env(tmp_path, bin_, A770B_MODELS=f"{first}:{second}"), "status")
    assert done.returncode == 0, done.stdout + done.stderr
    rows = json.loads(recorded.read_text(encoding="utf-8"))
    ps = [row for row in rows if "ps" in row["args"]]
    assert ps
    assert ps[0]["mount"] == str(first)
    assert ":" not in ps[0]["mount"]


def test_bench_mounts_the_directory_that_holds_the_host_model(tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    weight = second / "m.gguf"
    weight.write_bytes(b"m")
    bin_, _log = _fake_runtime(tmp_path)
    recorded = tmp_path / "mount-env.json"
    _record_mount_env(bin_, recorded)
    done = _run(_env(tmp_path, bin_, A770B_MODELS=f"{first}:{second}"), "bench", "--", "-m", str(weight))
    assert done.returncode == 0, done.stdout + done.stderr
    rows = json.loads(recorded.read_text(encoding="utf-8"))
    run = [row for row in rows if "run" in row["args"]]
    assert run
    assert run[-1]["mount"] == str(second)
    assert ":" not in run[-1]["mount"]


def test_start_mounts_only_the_holding_directory(tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    (second / GGUF).write_bytes(b"gguf")
    bin_, _log = _fake_runtime(tmp_path, running=False)
    recorded = tmp_path / "mount-env.json"
    _record_mount_env(bin_, recorded)
    done = _run(_env(tmp_path, bin_, A770B_MODELS=f"{first}:{second}"), "start", GGUF, "8192")
    assert done.returncode == 0, done.stdout + done.stderr
    rows = json.loads(recorded.read_text(encoding="utf-8"))
    ups = [row for row in rows if "up" in row["args"]]
    assert ups
    assert ups[-1]["mount"] == str(second)
    assert ":" not in ups[-1]["mount"]


def test_bench_records_the_volume_of_the_holding_directory(tmp_path):
    models = tmp_path / "nfs-models"
    models.mkdir()
    weight = models / "m.gguf"
    weight.write_bytes(b"m")
    table = tmp_path / "mountinfo"
    mounted = os.path.realpath(models)
    table.write_text(
        "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
        f"2 1 0:2 / {mounted} rw - nfs server:/export rw\n",
        encoding="utf-8",
    )
    bin_, _log = _fake_runtime(tmp_path)
    recorded = tmp_path / "mount-env.json"
    _record_mount_env(bin_, recorded)
    done = _run(
        _env(tmp_path, bin_, A770B_MODELS=str(models), A770B_MOUNTINFO=str(table)),
        "bench", "--", "-m", str(weight),
    )
    assert done.returncode == 0, done.stdout + done.stderr
    rows = json.loads(recorded.read_text(encoding="utf-8"))
    run = [row for row in rows if "run" in row["args"]]
    assert run
    assert run[-1]["mount"] == str(models)
    sys.path.insert(0, str(ROOT / "harness"))
    import model_resolve
    text = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    assert run[-1]["volume"] == model_resolve.volume_opts(str(models), text)
    assert model_resolve.volume_opts(str(models), table.read_text(encoding="utf-8")) == "ro"


def test_bench_ignores_an_inherited_resolved_model(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    secret = elsewhere / "secret.gguf"
    secret.write_bytes(b"s")
    bin_, _log = _fake_runtime(tmp_path)
    recorded = tmp_path / "mount-env.json"
    _record_mount_env(bin_, recorded)
    env = _env(tmp_path, bin_, A770B_RESOLVED_MODEL=str(secret))
    done = _run(env, "bench", "--", "-p", "1", "-n", "1")
    assert done.returncode == 0, done.stdout + done.stderr
    rows = json.loads(recorded.read_text(encoding="utf-8"))
    run = [row for row in rows if "run" in row["args"]]
    assert run
    assert run[-1]["mount"] == env["A770B_MODELS"]
    assert run[-1]["mount"] != str(secret)
    assert run[-1]["mount"] != str(elsewhere)


def test_bench_host_model_is_what_bench_speed_passes(tmp_path):
    text = (ROOT / "harness" / "bench_speed.sh").read_text(encoding="utf-8")
    assert 'bench --host-model "$MODEL"' in text
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    weight = second / "m.gguf"
    weight.write_bytes(b"m")
    inherited = tmp_path / "old.gguf"
    inherited.write_bytes(b"old")
    bin_, _log = _fake_runtime(tmp_path)
    recorded = tmp_path / "mount-env.json"
    _record_mount_env(bin_, recorded)
    done = _run(
        _env(tmp_path, bin_, A770B_MODELS=f"{first}:{second}", A770B_RESOLVED_MODEL=str(inherited)),
        "bench", "--host-model", str(weight), "--", "-m", "/models/m.gguf",
    )
    assert done.returncode == 0, done.stdout + done.stderr
    rows = json.loads(recorded.read_text(encoding="utf-8"))
    run = [row for row in rows if "run" in row["args"]]
    assert run
    assert run[-1]["mount"] == str(second)
    assert str(inherited) not in run[-1]["mount"]


def test_bench_mounts_split_shards_and_not_their_parent(tmp_path):
    models = tmp_path / "models"
    home = tmp_path / "home-files"
    models.mkdir()
    home.mkdir()
    first = home / "weights-00001-of-00002.gguf"
    second = home / "weights-00002-of-00002.gguf"
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    (home / "token").write_text("secret\n", encoding="utf-8")
    bin_, _log = _fake_runtime(tmp_path)
    recorded = tmp_path / "mount-env.json"
    _record_mount_env(bin_, recorded)
    done = _run(
        _env(tmp_path, bin_, A770B_MODELS=str(models)),
        "bench", "--", "-m", str(first),
    )
    assert done.returncode == 0, done.stdout + done.stderr
    rows = json.loads(recorded.read_text(encoding="utf-8"))
    run = [row for row in rows if "run" in row["args"]]
    assert run
    assert run[-1]["mount"] == str(first)
    assert run[-1]["mount"] != str(home)
    override = tmp_path / "data" / "logs" / "compose-shards.override.json"
    assert any(str(override) in arg for arg in run[-1]["args"])
    volumes = json.loads(override.read_text(encoding="utf-8"))["services"]["llama"]["volumes"]
    assert [item["source"] for item in volumes] == [str(second)]


def _split_pair(directory: Path) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    first = directory / "weights-00001-of-00002.gguf"
    second = directory / "weights-00002-of-00002.gguf"
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    return first, second


def test_real_bench_drops_a_stale_shard_override_on_the_early_return(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    bin_, log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, A770B_MODEL_MOUNT_DIR=str(models))
    override = Path(env["A770B_DATA"]) / "logs" / "compose-shards.override.json"
    override.parent.mkdir(parents=True)
    override.write_text('{"stale": true}\n', encoding="utf-8")
    done = _run(env, "bench", "--", "-m", "/models/x.gguf")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not override.exists()
    assert "compose-shards.override.json" not in log.read_text(encoding="utf-8")


def test_dry_bench_leaves_a_stale_shard_override_out_of_the_command(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    bin_, _log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, A770B_MODEL_MOUNT_DIR=str(models))
    override = Path(env["A770B_DATA"]) / "logs" / "compose-shards.override.json"
    override.parent.mkdir(parents=True)
    override.write_text('{"stale": true}\n', encoding="utf-8")
    done = _run(env, "bench", "--dry-run", "--", "-m", "/models/x.gguf")
    assert done.returncode == 0, done.stderr
    assert "compose-shards.override.json" not in done.stdout
    assert override.read_text(encoding="utf-8") == '{"stale": true}\n'


def test_plan_and_signature_do_not_write_or_delete_the_shard_override(tmp_path):
    first, _second = _split_pair(tmp_path / "weights")
    bin_, _log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_)
    override = Path(env["A770B_DATA"]) / "logs" / "compose-shards.override.json"
    override.parent.mkdir(parents=True)
    override.write_text('{"stale": true}\n', encoding="utf-8")
    for mode in ("plan", "signature"):
        done = _run(env, mode, str(first), "8192")
        assert done.returncode == 0, done.stdout + done.stderr
        assert override.read_text(encoding="utf-8") == '{"stale": true}\n'
    dry = _run(env, "bench", "--dry-run", "--", "-m", str(first))
    assert dry.returncode == 0, dry.stderr
    assert "compose-shards.override.json" in dry.stdout
    assert override.read_text(encoding="utf-8") == '{"stale": true}\n'
    absent = Path(env["A770B_DATA"]) / "logs" / "other-override.json"
    assert not absent.exists()


def test_bench_dry_run_names_the_shard_file_it_does_not_create(tmp_path):
    first, _second = _split_pair(tmp_path / "weights")
    bin_, _log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_)
    override = Path(env["A770B_DATA"]) / "logs" / "compose-shards.override.json"
    done = _run(env, "bench", "--dry-run", "--", "-m", str(first))
    assert done.returncode == 0, done.stderr
    assert str(override) in done.stdout
    assert not override.exists()


def test_shard_override_directory_is_refused_on_a_real_bench(tmp_path):
    first, _second = _split_pair(tmp_path / "weights")
    bin_, _log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_)
    override = Path(env["A770B_DATA"]) / "logs" / "compose-shards.override.json"
    override.mkdir(parents=True)
    done = _run(env, "bench", "--", "-m", str(first))
    assert done.returncode == 2
    assert "is a directory" in done.stderr
    assert "serve or bench" in done.stderr
    assert override.is_dir()


def test_early_bench_refuses_a_directory_at_the_shard_override(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    bin_, _log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, A770B_MODEL_MOUNT_DIR=str(models))
    override = Path(env["A770B_DATA"]) / "logs" / "compose-shards.override.json"
    override.mkdir(parents=True)
    done = _run(env, "bench", "--", "-m", "/models/x.gguf")
    assert done.returncode == 2
    assert "is a directory" in done.stderr
    assert override.is_dir()


def test_bench_refuses_an_image_that_still_trusts_the_compromised_root(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    env = _env(
        tmp_path,
        bin_,
        A770B_LLAMA_IMAGE="ghcr.io/ggml-org/llama.cpp@sha256:33ed2a8936e94ac893a50eed3d2958141d352198233d107e58c1c7ee3b96a9b4",
    )
    r = _run(env, "bench", "--", "-m", "/models/x.gguf")
    assert r.returncode == 2
    assert "emSign ECC Root CA - G3" in r.stderr
    assert not log.exists()


def _budget_gate(env):
    return subprocess.run(["bash", "-c", '. harness/env.sh; . harness/guard.sh; budget_gate'],
                          capture_output=True, text=True, cwd=ROOT, env=env)


def test_budget_gate_compose_treats_its_own_container_as_not_foreign(tmp_path):
    bin_, _ = _fake_runtime(tmp_path, ps_id="cid", host_pid="4242")
    receipt = tmp_path / "gate.json"
    r = _budget_gate(_env(tmp_path, bin_, FAKE_PGREP="4242", A770B_BUDGET_GATE_RECEIPT=str(receipt)))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "other llama-server" in r.stdout and "none" in r.stdout
    assert json.loads(receipt.read_text(encoding="utf-8"))["enforcement"] == "launch"


def test_external_budget_gate_does_not_claim_builtin_ram_enforcement(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    gate = tmp_path / "external-gate.sh"
    gate.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    gate.chmod(0o755)
    receipt = tmp_path / "gate.json"
    result = _budget_gate(_env(tmp_path, bin_, A770B_BUDGET_GATE=str(gate),
                               A770B_BUDGET_GATE_RECEIPT=str(receipt)))
    assert result.returncode == 0, result.stdout + result.stderr
    assert not receipt.exists()


def test_budget_gate_compose_flags_a_foreign_llama_server(tmp_path):
    bin_, _ = _fake_runtime(tmp_path, ps_id="cid", host_pid="4242")
    r = _budget_gate(_env(tmp_path, bin_, FAKE_PGREP="9999"))
    assert r.returncode != 0
    assert "other llama-server" in r.stdout and "outside this compose project" in r.stdout


def test_envelope_sets_the_server_entrypoint_binds_loopback_and_bakes_no_model():
    text = ENVELOPE.read_text(encoding="utf-8")
    assert 'entrypoint: ["/app/llama-server"]' in text
    assert "127.0.0.1:${A770B_PORT}:8080" in text
    assert "/run/a770b/api.key" in text
    assert "${A770B_LLAMA_IMAGE}" in text
    assert "${A770B_MODEL}" not in text and "${A770B_CTX}" not in text
    # SELinux: a user-home bind mount is denied without the :z relabel suffix
    assert "${A770B_MODEL_MOUNT_DIR:-${A770B_MODELS}}:${A770B_MODEL_MOUNT_TARGET:-/models}:${A770B_MODEL_VOLUME_OPTS:-ro,z}" in text
    assert "${A770B_API_KEY_FILE}:/run/a770b/api.key:ro,z" in text


def test_envelope_devices_use_long_syntax_for_colon_bearing_paths():
    # the host node is a PCI by-path whose name contains a colon (pci-0000:0b:00.0-render); compose's short
    # `host:container` form is then ambiguous and it refuses with "confusing device mapping, please use long syntax"
    text = ENVELOPE.read_text(encoding="utf-8")
    assert 'source: "${A770B_DRM_CARD}"' in text and "target: /dev/dri/card0" in text
    assert 'source: "${A770B_DRM_RENDER}"' in text and "target: /dev/dri/renderD128" in text
    assert "${A770B_DRM_CARD}:/dev/dri" not in text
    # permissions is the cgroup access field; omitting it leaves runc's rule empty
    assert text.count('permissions: "rwm"') == 2


def test_compose_env_example_bakes_no_model_or_ctx():
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "A770B_MODEL=" not in text and "A770B_CTX=" not in text
    assert "full-vulkan" in text and "getent" in text


def test_compose_env_example_documents_the_pinned_digest_form():
    # the tracked example must make the digest the documented default, not the floating tag: a stranger who copies
    # it pins the exact bytes they pulled, and doctor's warning stops the moment the line carries @sha256:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "A770B_LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp@sha256:" in text
    assert "A770B_LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp:full-vulkan\n" not in text
    assert "RepoDigests" in text


def test_sycl_envelope_sets_the_server_entrypoint_and_bakes_no_model():
    text = SYCL_ENVELOPE.read_text(encoding="utf-8")
    assert 'source /opt/intel/oneapi/setvars.sh --force' in text
    assert 'exec /app/llama-server' in text
    assert "127.0.0.1:${A770B_PORT}:8080" in text
    assert "${A770B_LLAMA_IMAGE}" in text
    assert "${A770B_MODEL}" not in text and "${A770B_CTX}" not in text
    assert "${A770B_MODEL_MOUNT_DIR:-${A770B_MODELS}}:${A770B_MODEL_MOUNT_TARGET:-/models}:${A770B_MODEL_VOLUME_OPTS:-ro,z}" in text
    assert "${A770B_API_KEY_FILE}:/run/a770b/api.key:ro,z" in text


def test_sycl_envelope_uses_the_sycl_device_selector_and_hides_the_neighbour():
    text = SYCL_ENVELOPE.read_text(encoding="utf-8")
    assert "ONEAPI_DEVICE_SELECTOR" in text
    # the Vulkan-only env vars must not leak into the SYCL envelope
    assert "MESA_VK_DEVICE_SELECT" not in text and "GGML_VK_DISABLE_COOPMAT" not in text
    # long-syntax devices, only the A770's two nodes (this is what hides the neighbour card under Level Zero)
    assert 'source: "${A770B_DRM_CARD}"' in text and "target: /dev/dri/card0" in text
    assert 'source: "${A770B_DRM_RENDER}"' in text and "target: /dev/dri/renderD128" in text
    assert text.count('permissions: "rwm"') == 2


def test_sycl_env_example_names_the_sycl_image_and_bakes_no_model():
    text = SYCL_ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "A770B_MODEL=" not in text and "A770B_CTX=" not in text
    assert "full-intel" in text and "getent" in text
    assert "A770B_ONEAPI_DEVICE_SELECTOR" in text


def test_plan_vllm_builds_argv_with_quantization_model_len_gpu_utilization_and_key_value(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        A770B_QUANT="gptq",
        TOOL_PARSER="qwen3_coder",
    )
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    assert "entrypoint: " in r.stdout
    argv = _argv_lines(r.stdout)
    assert f"/models/{GGUF}" in argv
    assert argv[argv.index("--quantization") + 1] == "gptq"
    assert argv[argv.index("--max-model-len") + 1] == "8192"
    assert argv[argv.index("--gpu-memory-utilization") + 1] == "0.9"
    assert "--enable-auto-tool-choice" in argv
    assert argv[argv.index("--tool-call-parser") + 1] == "qwen3_coder"
    assert "--api-key" not in argv, "vLLM API key must not sit in the container argv"
    assert not any("a770b-" in a for a in argv)
    assert argv[argv.index("--host") + 1] == "0.0.0.0"
    assert argv[argv.index("--port") + 1] == "8000"
    assert not log.exists(), "plan must not invoke docker"
    # the envelope carries the shim entrypoint that sources the key from /run/a770b/api.key
    envelope_text = VLLM_ENVELOPE.read_text(encoding="utf-8")
    assert 'entrypoint: ["/bin/bash", "-c", "VLLM_API_KEY=\\"$(cat /run/a770b/api.key)\\" || exit 1; export VLLM_API_KEY; source /opt/intel/oneapi/setvars.sh --force >/dev/null || exit 1; exec vllm serve \\"$@\\"", "vllm-serve"]' in envelope_text
    assert "2>/dev/null" not in envelope_text
    # and the override document generated for vllm omits the entrypoint key so the shim stands
    out_ov = tmp_path / "ov.json"
    r_ov = subprocess.run([sys.executable, str(OVERRIDE_PY), "--out", str(out_ov), "--", *argv],
                          capture_output=True, text=True)
    assert r_ov.returncode == 0, r_ov.stderr
    doc = json.loads(out_ov.read_text(encoding="utf-8"))
    assert "entrypoint" not in doc["services"]["llama"]
    assert doc["services"]["llama"]["command"] == argv
    assert "--api-key" not in doc["services"]["llama"]["command"]
    assert not any("a770b-" in str(x) for x in doc["services"]["llama"]["command"])


def test_plan_vllm_computes_gpu_memory_utilization_fraction_to_three_decimals(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_CARD_VRAM_TOTAL="16.0",
        A770B_VRAM_CAP_GIB="15.3",
        A770B_QUANT="gptq",
        TOOL_PARSER="qwen3_coder",
    )
    r = _run(env, "plan", GGUF, "4096")
    assert r.returncode == 0, r.stderr
    argv = _argv_lines(r.stdout)
    # The engine target stays 0.9. It is not cap/total: flooring 15.3/16 used to yield 0.956,
    # and a tighter cap must not shrink this flag.
    assert argv[argv.index("--gpu-memory-utilization") + 1] == "0.9"
    assert argv[argv.index("--gpu-memory-utilization") + 1] != "1.0"
    assert argv[argv.index("--max-model-len") + 1] == "4096"


def test_dispatch_refuses_an_unknown_served_backend(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, A770B_SERVED_BACKEND="cuda")
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 2
    assert "backend 'cuda' is not one this harness serves" in r.stderr
    assert "must be one of: vulkan, sycl, vllm, sglang" in r.stderr


def test_dispatch_refuses_an_empty_served_backend(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, A770B_SERVED_BACKEND="")
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 2
    assert "A770B_SERVED_BACKEND is unset or empty — must be one of: vulkan, sycl, vllm, sglang" in r.stderr


def test_vllm_envelope_sets_the_server_entrypoint_and_bakes_no_model():
    text = VLLM_ENVELOPE.read_text(encoding="utf-8")
    assert 'entrypoint: ["/bin/bash", "-c", "VLLM_API_KEY=\\"$(cat /run/a770b/api.key)\\" || exit 1; export VLLM_API_KEY; source /opt/intel/oneapi/setvars.sh --force >/dev/null || exit 1; exec vllm serve \\"$@\\"", "vllm-serve"]' in text
    assert "2>/dev/null" not in text
    assert "127.0.0.1:${A770B_PORT}:8000" in text
    assert "${A770B_VLLM_IMAGE:-a770-builder/llm-scaler-vllm-ca:2026-10-25}" in text
    assert "52218ad85513ab6686d4c090c83c2bd8c5b02423c63aa4dabd41837fe641fe3b" in text
    assert "${A770B_MODEL}" not in text and "${A770B_CTX}" not in text
    assert "${A770B_MODEL_MOUNT_DIR:-${A770B_MODELS}}:${A770B_MODEL_MOUNT_TARGET:-/models}:${A770B_MODEL_VOLUME_OPTS:-ro,z}" in text
    assert "${A770B_API_KEY_FILE}:/run/a770b/api.key:ro,z" in text
    assert "${A770B_BY_PATH_DIR}:/dev/dri/by-path:ro" in text


def test_vllm_env_example_documents_filtered_by_path_dir_and_trap():
    text = VLLM_ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "A770B_MODEL=" not in text and "A770B_CTX=" not in text
    assert "A770B_VLLM_IMAGE=a770-builder/llm-scaler-vllm-ca:2026-10-25" in text
    assert "52218ad85513ab6686d4c090c83c2bd8c5b02423c63aa4dabd41837fe641fe3b" in text
    assert "A770B_VLLM_IMAGE=intel/vllm" not in text
    assert "getent" in text
    assert "TRAP" in text
    assert "A770B_BY_PATH_DIR=" in text
    assert "A770B_BY_PATH_DIR=/dev/dri/by-path\n" not in text


def test_vllm_key_shim_fails_closed_when_key_unreadable():
    r = subprocess.run(
        ["/bin/sh", "-c", 'VLLM_API_KEY="$(cat /nonexistent/path/to/api.key)" || exit 1; export VLLM_API_KEY; echo "STARTED_UNAUTHENTICATED"'],
        capture_output=True,
        text=True,
    )
    assert r.returncode != 0
    assert "STARTED_UNAUTHENTICATED" not in r.stdout


def test_plan_vllm_carries_the_tool_choice_flags_when_tool_parser_is_set(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        A770B_QUANT="gptq",
        TOOL_PARSER="qwen3_coder",
    )
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    argv = _argv_lines(r.stdout)
    assert "--enable-auto-tool-choice" in argv
    assert argv[argv.index("--tool-call-parser") + 1] == "qwen3_coder"


def test_plan_vllm_refuses_when_tool_parser_is_unset(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        A770B_QUANT="gptq",
    )
    env.pop("TOOL_PARSER", None)
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 2
    assert (
        "⛔ the vllm backend needs a tool-call parser for the coding agent "
        "(set the row's tool_parser, or A770B_CANDIDATE_TOOL_PARSER for a candidate) "
        "— read the model's chat template" in r.stderr
    )


def test_plan_vllm_refuses_a_malformed_tool_parser(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        A770B_QUANT="gptq",
        TOOL_PARSER="bad;value",
    )
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 2
    assert "needs a tool-call parser" in r.stderr


def _vllm_plan_env(tmp_path, bin_, **overrides):
    """The env the existing vLLM plan tests set, with the reasoning pair unset."""
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        A770B_QUANT="gptq",
        TOOL_PARSER="qwen3_coder",
    )
    env.pop("THINKING_MODE", None)
    env.pop("REASONING", None)
    env.pop("REASONING_PARSER", None)
    env.update(overrides)
    return env


_VLLM_OFF_JSON = r'\{\"enable_thinking\":\ false\}'


def _assert_vllm_reasoning_off(argv):
    assert "--default-chat-template-kwargs" in argv
    flag = argv.index("--default-chat-template-kwargs")
    assert argv[flag + 1] == _VLLM_OFF_JSON
    assert "--reasoning-parser" not in argv
    assert "--reasoning-config" not in argv
    assert "--reasoning-budget" not in argv
    assert argv[argv.index("--gpu-memory-utilization") + 1] == "0.9"
    assert argv[argv.index("--port") + 1] == "8000"


def test_plan_vllm_reasoning_off_sends_the_template_switch(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _vllm_plan_env(tmp_path, bin_, THINKING_MODE="off", REASONING="on")
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    _assert_vllm_reasoning_off(_argv_lines(r.stdout))


def test_plan_vllm_reasoning_off_from_reasoning_when_thinking_mode_is_unset(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _vllm_plan_env(tmp_path, bin_, REASONING="off")
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    _assert_vllm_reasoning_off(_argv_lines(r.stdout))


def test_plan_vllm_unset_reasoning_defaults_off(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _vllm_plan_env(tmp_path, bin_)
    assert "THINKING_MODE" not in env and "REASONING" not in env
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    _assert_vllm_reasoning_off(_argv_lines(r.stdout))


def test_plan_vllm_reasoning_on_names_the_parser(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _vllm_plan_env(tmp_path, bin_, THINKING_MODE="on", REASONING_PARSER="qwen3")
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    argv = _argv_lines(r.stdout)
    assert argv[argv.index("--reasoning-parser") + 1] == "qwen3"
    assert "enable_thinking" not in "\n".join(argv)
    assert "--default-chat-template-kwargs" not in argv
    assert "--reasoning-config" not in argv
    assert "--reasoning-budget" not in argv
    assert argv[argv.index("--gpu-memory-utilization") + 1] == "0.9"
    assert argv[argv.index("--port") + 1] == "8000"


def test_plan_vllm_reasoning_on_refuses_an_empty_parser(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _vllm_plan_env(tmp_path, bin_, THINKING_MODE="on", REASONING_PARSER="")
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode != 0
    assert "vLLM" in r.stderr
    assert "sglang" not in r.stderr


def test_plan_vllm_reasoning_on_refuses_parser_auto(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _vllm_plan_env(tmp_path, bin_, THINKING_MODE="on", REASONING_PARSER="auto")
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode != 0
    assert "vLLM" in r.stderr
    assert "sglang" not in r.stderr
    assert "--reasoning-parser" not in r.stdout


def test_plan_vllm_empty_thinking_mode_falls_through_to_reasoning_on(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _vllm_plan_env(
        tmp_path, bin_, THINKING_MODE="", REASONING="on", REASONING_PARSER="qwen3",
    )
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    argv = _argv_lines(r.stdout)
    assert argv[argv.index("--reasoning-parser") + 1] == "qwen3"
    assert "enable_thinking" not in "\n".join(argv)


def test_plan_vllm_empty_thinking_mode_falls_through_to_reasoning_off(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _vllm_plan_env(tmp_path, bin_, THINKING_MODE="", REASONING="off")
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    _assert_vllm_reasoning_off(_argv_lines(r.stdout))


def test_plan_vllm_reasoning_auto_exits_nonzero(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    for overrides in (
        {"THINKING_MODE": "auto"},
        {"REASONING": "auto"},
        {"THINKING_MODE": "", "REASONING": ""},
        {"THINKING_MODE": "low"},
    ):
        env = _vllm_plan_env(tmp_path, bin_, **overrides)
        r = _run(env, "plan", GGUF, "8192")
        assert r.returncode != 0, overrides
        assert "vLLM" in r.stderr
        assert "sglang" not in r.stderr
        assert "enable_thinking" not in r.stdout
        assert "--reasoning-parser" not in r.stdout


def test_plan_llama_cpp_argv_never_carries_the_tool_choice_flags(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, A770B_SERVED_BACKEND="vulkan", TOOL_PARSER="qwen3_coder")
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 0, r.stderr
    argv = _argv_lines(r.stdout)
    assert "--enable-auto-tool-choice" not in argv
    assert "--tool-call-parser" not in argv


def test_plan_vllm_refuses_empty_quantization(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        A770B_QUANT="",
    )
    env.pop("QUANT", None)
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 2
    assert "quantization must be set for the vllm backend" in r.stderr


def test_plan_vllm_preserves_nested_model_path_relative_to_models_dir(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    nested_dir = tmp_path / "models" / "Qwen" / "Qwen3-32B"
    nested_dir.mkdir(parents=True, exist_ok=True)
    env_vllm = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        A770B_QUANT="gptq",
        TOOL_PARSER="qwen3_coder",
    )
    r_vllm = _run(env_vllm, "plan", "Qwen/Qwen3-32B", "8192")
    assert r_vllm.returncode == 0, r_vllm.stderr
    argv_vllm = _argv_lines(r_vllm.stdout)
    assert argv_vllm[0] == "/models/Qwen/Qwen3-32B"

    # for llama/vulkan, nested directories still collapse to basename
    env_vulkan = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vulkan",
    )
    r_vulkan = _run(env_vulkan, "plan", "Qwen/Qwen3-32B", "8192")
    assert r_vulkan.returncode == 0, r_vulkan.stderr
    argv_vulkan = _argv_lines(r_vulkan.stdout)
    assert f"/models/{nested_dir.name}" in argv_vulkan
    assert "/models/Qwen/Qwen3-32B" not in argv_vulkan


def test_plan_vllm_refuses_vram_cap_exceeding_card_total(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_CARD_VRAM_TOTAL="16.0",
        A770B_VRAM_CAP_GIB="20.0",
        A770B_QUANT="gptq",
    )
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 2
    assert "A770B_VRAM_CAP_GIB must be a number no larger than A770B_CARD_VRAM_TOTAL" in r.stderr


def test_start_vllm_succeeds_with_empty_http_200_health_and_no_entrypoint(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    # vLLM /health returns an empty HTTP 200 (no body)
    _make_bin(bin_, "curl", "exit 0")
    by_path = tmp_path / "by-path"
    by_path.mkdir(exist_ok=True)
    hf_dir = tmp_path / "models" / "Qwen" / "Qwen3-32B"
    hf_dir.mkdir(parents=True, exist_ok=True)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_COMPOSE_FILE=str(VLLM_ENVELOPE),
        A770B_VLLM_IMAGE="example.invalid/vllm@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        A770B_BY_PATH_DIR=str(by_path),
        A770B_QUANT="gptq",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        TOOL_PARSER="qwen3_coder",
    )
    r = _run(env, "start", "Qwen/Qwen3-32B", "8192")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "▶ started server container" in r.stdout
    _assert_start_line_names_cap_once(r.stdout, env["A770B_VRAM_CAP_GIB"], also="0.9 of the card")
    ov = json.loads((Path(env["A770B_DATA"]) / "logs" / "compose-argv.override.json").read_text(encoding="utf-8"))
    assert "entrypoint" not in ov["services"]["llama"]
    assert ov["services"]["llama"]["command"][0] == "/models/Qwen/Qwen3-32B"
    pidf = Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.pid"
    assert pidf.read_text(encoding="utf-8").strip() == "4242"


def test_start_refuses_an_image_that_still_trusts_the_compromised_root(tmp_path):
    bin_, _log = _fake_runtime(tmp_path)
    by_path = tmp_path / "by-path"
    by_path.mkdir()
    hf_dir = tmp_path / "models" / "Qwen" / "Qwen3-32B"
    hf_dir.mkdir(parents=True)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_COMPOSE_FILE=str(VLLM_ENVELOPE),
        A770B_VLLM_IMAGE="intel/llm-scaler-vllm@sha256:52218ad85513ab6686d4c090c83c2bd8c5b02423c63aa4dabd41837fe641fe3b",
        A770B_BY_PATH_DIR=str(by_path),
        A770B_QUANT="gptq",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        TOOL_PARSER="qwen3_coder",
    )
    r = _run(env, "start", "Qwen/Qwen3-32B", "8192")
    assert r.returncode == 2
    assert "emSign ECC Root CA - G3" in r.stderr
    assert "started server container" not in r.stdout


def test_start_refuses_a_compromised_digest_named_only_in_the_env_file(tmp_path):
    bin_, _log = _fake_runtime(tmp_path)
    by_path = tmp_path / "by-path"
    by_path.mkdir()
    hf_dir = tmp_path / "models" / "Qwen" / "Qwen3-32B"
    hf_dir.mkdir(parents=True)
    env_file = tmp_path / "vllm.env"
    env_file.write_text(
        "A770B_VLLM_IMAGE=ghcr.io/ggml-org/llama.cpp@sha256:"
        "b763b3587a8fd40f7575d8a12b38071cc2ed8a88086925e6936da7727723412f\n",
        encoding="utf-8",
    )
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_COMPOSE_FILE=str(VLLM_ENVELOPE),
        A770B_COMPOSE_ENV_FILE=str(env_file),
        A770B_BY_PATH_DIR=str(by_path),
        A770B_QUANT="gptq",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        TOOL_PARSER="qwen3_coder",
    )
    env.pop("A770B_VLLM_IMAGE", None)
    r = _run(env, "start", "Qwen/Qwen3-32B", "8192")
    assert r.returncode == 2
    assert "b763b3587a8fd40f7575d8a12b38071cc2ed8a88086925e6936da7727723412f" in r.stderr
    assert "started server container" not in r.stdout


def test_start_refuses_when_the_image_is_left_to_the_compose_default(tmp_path):
    bin_, _log = _fake_runtime(tmp_path)
    env_file = tmp_path / "a770-vulkan.env"
    env_file.write_text("A770B_DRM_CARD=/dev/dri/card0\n", encoding="utf-8")
    env = _env(tmp_path, bin_, A770B_COMPOSE_ENV_FILE=str(env_file))
    env.pop("A770B_LLAMA_IMAGE", None)
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "will not start the compose file's default tag" in r.stderr
    assert "started server container" not in r.stdout


def test_start_refuses_a_tag_whose_resolved_id_is_a_compromised_digest(tmp_path):
    bin_, _log = _fake_runtime(tmp_path)
    bad = "52218ad85513ab6686d4c090c83c2bd8c5b02423c63aa4dabd41837fe641fe3b"
    _make_bin(
        bin_,
        "docker",
        "case \" $* \" in\n"
        "  *\" image inspect \"*)\n"
        "    case \" $* \" in\n"
        "      *RepoDigests*) printf '%s\\n' \"intel/llm-scaler-vllm@sha256:" + bad + "\" ;;\n"
        "      *) printf '%s\\n' \"sha256:" + bad + "\" ;;\n"
        "    esac\n"
        "    exit 0;;\n"
        "  *) exit 0;;\n"
        "esac\n",
    )
    by_path = tmp_path / "by-path"
    by_path.mkdir()
    hf_dir = tmp_path / "models" / "Qwen" / "Qwen3-32B"
    hf_dir.mkdir(parents=True)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_COMPOSE_FILE=str(VLLM_ENVELOPE),
        A770B_VLLM_IMAGE="intel/llm-scaler-vllm:0.26.0-b2",
        A770B_BY_PATH_DIR=str(by_path),
        A770B_QUANT="gptq",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        TOOL_PARSER="qwen3_coder",
    )
    r = _run(env, "start", "Qwen/Qwen3-32B", "8192")
    assert r.returncode == 2, r.stdout + r.stderr
    assert bad in r.stderr
    assert "started server container" not in r.stdout


def test_start_scans_the_image_it_will_start_even_when_the_name_is_not_measured(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    _make_bin(
        bin_,
        "docker",
        f'printf \'%s\\n\' "$*" >> "{log}"\n'
        'case " $* " in\n'
        '  *" image inspect "*) printf \'%s\\n\' "sha256:2222222222222222222222222222222222222222222222222222222222222222"; exit 0;;\n'
        '  *" run "*) printf \'%s\\n\' "/etc/ssl/certs/ca-certificates.crt"; exit 0;;\n'
        '  *) exit 0;;\n'
        'esac\n',
    )
    env = _env(tmp_path, bin_, A770B_LLAMA_IMAGE="example.invalid/llama:local-ca")
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "example.invalid/llama:local-ca" in r.stderr
    assert "emSign ECC Root CA - G3" in r.stderr
    text = log.read_text(encoding="utf-8")
    assert "sha256:2222222222222222222222222222222222222222222222222222222222222222" in text
    assert "--pull=never" in text
    assert "/tmp/ca-trust-check.sh:ro,z" in text
    assert "started server container" not in r.stdout


def test_start_scans_the_measured_vllm_name_before_starting_it(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    _make_bin(
        bin_,
        "docker",
        f'printf \'%s\\n\' "$*" >> "{log}"\n'
        'case " $* " in\n'
        '  *" image inspect "*) printf \'%s\\n\' "sha256:1111111111111111111111111111111111111111111111111111111111111111"; exit 0;;\n'
        '  *" run "*) printf \'%s\\n\' "/opt/venv/lib/python3.12/site-packages/certifi/cacert.pem"; exit 0;;\n'
        '  *) exit 0;;\n'
        'esac\n',
    )
    by_path = tmp_path / "by-path"
    by_path.mkdir()
    hf_dir = tmp_path / "models" / "Qwen" / "Qwen3-32B"
    hf_dir.mkdir(parents=True)
    env = _env(
        tmp_path,
        bin_,
        A770B_SERVED_BACKEND="vllm",
        A770B_COMPOSE_FILE=str(VLLM_ENVELOPE),
        A770B_VLLM_IMAGE="exl3xpu:b70-15ded2f",
        A770B_BY_PATH_DIR=str(by_path),
        A770B_QUANT="gptq",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0",
        TOOL_PARSER="qwen3_coder",
    )
    r = _run(env, "start", "Qwen/Qwen3-32B", "8192")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "exl3xpu:b70-15ded2f" in r.stderr
    assert "emSign ECC Root CA - G3" in r.stderr
    assert "sha256:1111111111111111111111111111111111111111111111111111111111111111" in log.read_text(encoding="utf-8")
    assert "--pull=never" in log.read_text(encoding="utf-8")
    assert "started server container" not in r.stdout


def _assert_start_line_names_cap_once(stdout: str, cap: str, also: str | None = None) -> None:
    line = next(row for row in stdout.splitlines() if row.startswith("▶ started"))
    assert line.count(f"cap {cap} GiB") == 1
    assert f"cap {cap} GiB · cap" not in line
    if also is not None:
        assert line.count(also) == 1


def _assert_logs_before_a_later_down(log: Path, ps_id: str = "cid123"):
    calls = log.read_text(encoding="utf-8").splitlines()
    logs_at = [i for i, c in enumerate(calls) if f" logs {ps_id} " in f" {c} "]
    assert logs_at, calls
    assert any(" down" in f" {c} " and i > logs_at[0] for i, c in enumerate(calls)), calls


def _assert_log_kept_before_down(log: Path, stderr: str, data: Path, ps_id: str = "cid123"):
    kept = data / "logs" / "llamacpp-a770.log"
    assert kept.is_file(), stderr
    assert "engine refused the model" in kept.read_text(encoding="utf-8")
    assert "serve log kept:" in stderr
    assert str(kept) in stderr
    _assert_logs_before_a_later_down(log, ps_id)


def _assert_logs_before_exact_teardown(log: Path, ps_id: str = "cid123"):
    calls = log.read_text(encoding="utf-8").splitlines()
    up_at = [i for i, c in enumerate(calls) if " up " in f" {c} "]
    assert up_at, calls
    after_up = [(i, c) for i, c in enumerate(calls) if i > up_at[-1]]
    logs_at = [i for i, c in after_up if f" logs {ps_id} " in f" {c} "]
    assert logs_at, calls
    assert any(c.strip() == f"stop {ps_id}" and i > logs_at[0] for i, c in after_up), calls
    assert any(c.strip() == f"rm -f {ps_id}" and i > logs_at[0] for i, c in after_up), calls
    assert not any(" down" in f" {c} " and i > logs_at[0] for i, c in after_up), calls


def _assert_log_kept_before_exact_teardown(log: Path, stderr: str, data: Path, ps_id: str = "cid123"):
    kept = data / "logs" / "llamacpp-a770.log"
    assert kept.is_file(), stderr
    assert "engine refused the model" in kept.read_text(encoding="utf-8")
    assert "serve log kept:" in stderr
    assert str(kept) in stderr
    _assert_logs_before_exact_teardown(log, ps_id)


def test_health_failure_keeps_the_container_log_before_down(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "exit 1")
    env = _env(tmp_path, bin_, A770B_HEALTH_TRIES="1", A770B_HEALTH_PAUSE="0")
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "did not answer /health" in r.stderr
    assert "health: down" in r.stderr
    assert "▶ started server container" not in r.stdout
    _assert_log_kept_before_exact_teardown(log, r.stderr, Path(env["A770B_DATA"]))
    assert not (Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.pid").exists()


def test_health_loading_when_http_succeeds_without_ok(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "echo '{\"status\":\"loading\"}'; exit 0")
    r = _run(_env(tmp_path, bin_, A770B_SERVED_BACKEND="vulkan"), "health")
    assert r.returncode != 0
    assert r.stdout == "loading\n"


def test_health_ready_when_the_body_contains_ok(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    r = _run(_env(tmp_path, bin_, A770B_SERVED_BACKEND="vulkan"), "health")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "ready\n"


def test_health_down_when_curl_fails(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "exit 1")
    r = _run(_env(tmp_path, bin_, A770B_SERVED_BACKEND="sycl"), "health")
    assert r.returncode != 0
    assert r.stdout == "down\n"


def test_health_vllm_or_sglang_http_success_is_ready(tmp_path):
    # Harness contract: HTTP success is ready and the body is not read. Not an image reading.
    bin_, _ = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "exit 0")
    for backend in ("vllm", "sglang"):
        r = _run(_env(tmp_path, bin_, A770B_SERVED_BACKEND=backend), "health")
        assert r.returncode == 0, backend + r.stdout + r.stderr
        assert r.stdout == "ready\n"


def test_start_loading_body_fails_without_the_started_line(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "echo '{\"status\":\"loading\"}'; exit 0")
    env = _env(tmp_path, bin_, A770B_HEALTH_TRIES="1", A770B_HEALTH_PAUSE="0")
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode != 0
    assert "health: loading" in r.stderr
    assert "▶ started server container" not in r.stdout
    assert "did not answer /health" in r.stderr


def test_start_ok_body_prints_health_ready_on_stderr(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, A770B_HEALTH_TRIES="2", A770B_HEALTH_PAUSE="0")
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "health: ready" in r.stderr
    assert "▶ started server container" in r.stdout
    _assert_start_line_names_cap_once(r.stdout, env["A770B_VRAM_CAP_GIB"])


def test_start_prints_an_unchanged_health_class_once(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "echo '{\"status\":\"loading\"}'; exit 0")
    env = _env(tmp_path, bin_, A770B_HEALTH_TRIES="2", A770B_HEALTH_PAUSE="0")
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode != 0
    assert r.stderr.count("health: loading") == 1
    assert "▶ started server container" not in r.stdout


def test_exited_container_log_is_kept_before_down(tmp_path):
    bin_, log = _fake_runtime(tmp_path, exited=True)
    _make_bin(bin_, "curl", "exit 1")
    env = _env(tmp_path, bin_, A770B_HEALTH_TRIES="1", A770B_HEALTH_PAUSE="0")
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "did not answer /health" in r.stderr
    _assert_log_kept_before_exact_teardown(log, r.stderr, Path(env["A770B_DATA"]))
    assert not (Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.pid").exists()


def test_symlink_at_the_log_path_is_replaced(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "exit 1")
    env = _env(tmp_path, bin_, A770B_HEALTH_TRIES="1", A770B_HEALTH_PAUSE="0")
    target = tmp_path / "secret"
    target.write_text("keep me\n", encoding="utf-8")
    dest = Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.log"
    dest.parent.mkdir(parents=True)
    dest.symlink_to(target)
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 3, r.stdout + r.stderr
    assert target.read_text(encoding="utf-8") == "keep me\n"
    assert dest.is_file() and not dest.is_symlink()
    assert "engine refused the model" in dest.read_text(encoding="utf-8")
    _assert_log_kept_before_exact_teardown(log, r.stderr, Path(env["A770B_DATA"]))


def test_directory_at_the_log_path_is_not_a_kept_log(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "exit 1")
    env = _env(tmp_path, bin_, A770B_HEALTH_TRIES="1", A770B_HEALTH_PAUSE="0")
    dest = Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.log"
    dest.parent.mkdir(parents=True)
    dest.mkdir()
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "could not be kept" in r.stderr
    assert "serve log kept:" not in r.stderr
    assert dest.is_dir()
    assert list(dest.iterdir()) == []
    assert list(dest.parent.glob("llamacpp-a770.log.tmp.*")) == []
    _assert_logs_before_exact_teardown(log)


def test_vram_stop_keeps_the_container_log_before_down(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    # 16 GiB used, above the 15.3 GiB cap this env sets. The container is healthy, then stopped.
    _make_bin(
        bin_,
        "nvtop",
        "echo '[{\"device_name\": \"Intel Arc A770 DG2\", \"mem_total\": 17179869184, "
        "\"mem_used\": 17179869184, \"mem_free\": 0}]'",
    )
    env = _env(tmp_path, bin_, A770B_MIN_VRAM_MB="0")
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "VRAM after load" in r.stderr
    _assert_log_kept_before_exact_teardown(log, r.stderr, Path(env["A770B_DATA"]))


def _assert_status_filters(log: Path):
    text = log.read_text(encoding="utf-8")
    assert "label=com.docker.compose.project=" in text
    assert "label=com.docker.compose.service=llama" in text


def test_status_names_a_running_container_when_the_pidfile_is_absent(tmp_path):
    bin_, log = _fake_runtime(tmp_path, running=True)
    _make_bin(bin_, "curl", "echo '{}'; exit 0")
    seat = tmp_path / "seat"
    seat.mkdir()
    env = _env(tmp_path, bin_, A770B_SEAT=str(seat))
    script = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
    r = subprocess.run([str(script), "status"], capture_output=True, text=True, cwd=ROOT, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "server: UP · container cid123" in r.stdout
    assert "server: down" not in r.stdout
    _assert_status_filters(log)


def test_doctor_names_a_running_container_when_the_pidfile_is_absent(tmp_path):
    bin_, log = _fake_runtime(tmp_path, running=True)
    _make_bin(bin_, "curl", "echo '{}'; exit 0")
    seat = tmp_path / "seat"
    seat.mkdir()
    env = _env(tmp_path, bin_, A770B_SEAT=str(seat))
    script = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
    r = subprocess.run([str(script), "doctor"], capture_output=True, text=True, cwd=ROOT, env=env)
    assert "ok   mode: inference, not measured (the seat's server is up)" in r.stdout
    _assert_status_filters(log)


def test_status_says_down_when_no_pidfile_and_no_container(tmp_path):
    bin_, _ = _fake_runtime(tmp_path, running=False)
    _make_bin(bin_, "curl", "echo '{}'; exit 0")
    seat = tmp_path / "seat"
    seat.mkdir()
    env = _env(tmp_path, bin_, A770B_SEAT=str(seat))
    script = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
    r = subprocess.run([str(script), "status"], capture_output=True, text=True, cwd=ROOT, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "server: down" in r.stdout
    assert "server: UP" not in r.stdout


_STATUS_MODEL = "NotARegistryModel.gguf"


def _hold(argv):
    return subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _release(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def _mark_serve(data: Path, pid: int, model: str) -> None:
    logs = data / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "llamacpp-a770.pid").write_text(f"{pid}\n", encoding="utf-8")
    (logs / "llamacpp-a770.model").write_text(model + "\n", encoding="utf-8")


def _status(env):
    script = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
    return subprocess.run([str(script), "status"], capture_output=True, text=True, cwd=ROOT, env=env)


def _status_env(tmp_path, bin_):
    seat = tmp_path / "seat"
    seat.mkdir()
    return _env(tmp_path, bin_, A770B_SEAT=str(seat))


def test_status_names_the_model_when_the_recorded_pid_is_llama_server(tmp_path):
    bin_, _ = _fake_runtime(tmp_path, running=False)
    _make_bin(bin_, "curl", "echo '{}'; exit 0")
    live = tmp_path / "live"
    live.mkdir()
    shutil.copy(shutil.which("sleep"), live / "llama-server")
    proc = _hold([str(live / "llama-server"), "60"])
    try:
        env = _status_env(tmp_path, bin_)
        _mark_serve(Path(env["A770B_DATA"]), proc.pid, _STATUS_MODEL)
        r = _status(env)
    finally:
        _release(proc)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"server: UP · {_STATUS_MODEL} · pid {proc.pid}" in r.stdout
    assert "server: UP · container" not in r.stdout


def test_status_names_the_model_when_the_recorded_pid_is_the_container_host(tmp_path):
    proc = _hold(["sleep", "60"])
    try:
        bin_, log = _fake_runtime(tmp_path, running=True, host_pid=str(proc.pid))
        _make_bin(bin_, "curl", "echo '{}'; exit 0")
        env = _status_env(tmp_path, bin_)
        _mark_serve(Path(env["A770B_DATA"]), proc.pid, _STATUS_MODEL)
        r = _status(env)
        text = log.read_text(encoding="utf-8")
    finally:
        _release(proc)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"server: UP · {_STATUS_MODEL} · pid {proc.pid}" in r.stdout
    assert "server: UP · container" not in r.stdout
    assert "inspect" in text
    assert "pgrep" not in text


def test_status_does_not_name_the_model_for_a_foreign_pid(tmp_path):
    proc = _hold(["sleep", "60"])
    try:
        bin_, _ = _fake_runtime(tmp_path, running=True, host_pid="4242")
        _make_bin(bin_, "curl", "echo '{}'; exit 0")
        env = _status_env(tmp_path, bin_)
        _mark_serve(Path(env["A770B_DATA"]), proc.pid, _STATUS_MODEL)
        r = _status(env)
    finally:
        _release(proc)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "server: UP · container cid123" in r.stdout
    assert _STATUS_MODEL not in r.stdout
    assert f"pid {proc.pid}" not in r.stdout


def test_status_does_not_treat_a_zero_container_pid_as_the_serve(tmp_path):
    proc = _hold(["sleep", "60"])
    try:
        bin_, _ = _fake_runtime(tmp_path, running=True, host_pid="0")
        _make_bin(bin_, "curl", "echo '{}'; exit 0")
        env = _status_env(tmp_path, bin_)
        _mark_serve(Path(env["A770B_DATA"]), proc.pid, _STATUS_MODEL)
        r = _status(env)
    finally:
        _release(proc)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "server: UP · container cid123" in r.stdout
    assert _STATUS_MODEL not in r.stdout


SGLANG_DIGEST = (
    "ghcr.io/0xsero/sglang-exl3-xpu-flashnext@sha256:"
    "24c872759256d4b0d3b9d0419ebdf6f3547e0fdbd3891fbb9f90e32ad255c94f"
)
SGLANG_YAML = ROOT / "compose" / "b70-sglang.yaml"
SGLANG_ENV_EXAMPLE = ROOT / "compose" / "b70-sglang.env.example"
SGLANG_MODEL = "Qwen3.8-Flash-Next-exl3-3.05bpw"
SGLANG_CTX = 131072
SGLANG_EXTRA = (
    "--trust-remote-code --device xpu --host 0.0.0.0 "
    "--disable-shared-experts-fusion --kv-cache-dtype fp8_e4m3 "
    "--mem-fraction-static 0.85 --chunked-prefill-size 8192 "
    f"--max-total-tokens {SGLANG_CTX} --max-running-requests 4 --dtype bfloat16 "
    "--max-mamba-cache-size 32 --cuda-graph-backend-decode full "
    "--cuda-graph-bs-decode 1 2 4"
)


def _sglang_fixture(path: Path, model_name: str) -> Path:
    doc = {
        "schema": 1,
        "card": "b70",
        "mode": "inference",
        "profiles": {
            "flashnext-fixture": {
                "model": model_name,
                "source": "https://example.com/flashnext-fixture",
                "family": "qwen",
                "architecture": "dense",
                "quant": "exl3",
                "kv": "fp8_e4m3",
                "flash_attention": "off",
                "reasoning": "off",
                "extra": SGLANG_EXTRA,
                "capability_source": "none",
                "use_for": "sglang plan fixture",
                "depth_probe_100k": "not run",
                "category": "dense",
                "weight_class": "9b",
                "measured_on": "test",
                "card": "b70",
                "backend": "sglang",
                "mode": "inference",
                "engine": "sglang",
                "tool_parser": "qwen3_coder",
                "reasoning_parser": "qwen3",
                "ctx": SGLANG_CTX,
                "useful_ctx": 8000,
                "timeout_s": 1500,
                "vram_gib_after_load": 31.9,
                "ram_gb_extra": 0,
                "params_b": {"total": 9, "active": 9},
                "speed": {
                    "decode_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
                    "prefill_tps": {"8k": None, "32k": None, "64k": None, "100k": None},
                },
                "capability": {},
                "instrument": "seat: test",
            }
        },
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _sglang_nodes(tmp_path: Path) -> dict:
    dri = tmp_path / "dri"
    by = dri / "by-path"
    by.mkdir(parents=True)
    card = dri / "card1"
    render = dri / "renderD129"
    card.write_text("", encoding="utf-8")
    render.write_text("", encoding="utf-8")
    (by / "pci-0000:0b:00.0-card").symlink_to(card)
    (by / "pci-0000:0b:00.0-render").symlink_to(render)
    return {
        "A770B_DRM_CARD": str(by / "pci-0000:0b:00.0-card"),
        "A770B_DRM_RENDER": str(by / "pci-0000:0b:00.0-render"),
        "A770B_SGLANG_CARD_NODE": str(card.resolve()),
        "A770B_SGLANG_RENDER_NODE": str(render.resolve()),
        "A770B_SGLANG_IMAGE": SGLANG_DIGEST,
        "A770B_RENDER_GID": "105",
        "A770B_VIDEO_GID": "39",
    }


def _plan_sglang_from_fixture(tmp_path, env):
    """Plan through the fixture's exported parsers, quant, ctx, and extra."""
    profile = env["A770B_PROFILES_FILE"]
    model = str(Path(env["A770B_MODELS"]) / SGLANG_MODEL)
    script = f"""
set -euo pipefail
eval "$(python3 "{ROOT}/harness/profiles.py" env --file "{profile}")"
export TOOL_PARSER="$A770B_FLASHNEXT_FIXTURE_TOOL_PARSER"
export REASONING_PARSER="$A770B_FLASHNEXT_FIXTURE_REASONING_PARSER"
export QUANT="$A770B_FLASHNEXT_FIXTURE_QUANT"
# shellcheck disable=SC2086
exec bash "{SERVE}" plan "{SGLANG_MODEL}" "$A770B_FLASHNEXT_FIXTURE_CTX" $A770B_FLASHNEXT_FIXTURE_EXTRA
"""
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT, env=env), model


def test_sglang_envelope_pins_the_trial_contract():
    text = SGLANG_YAML.read_text(encoding="utf-8")
    example = SGLANG_ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "/home/" not in text
    assert "/home/" not in example
    assert SGLANG_DIGEST in text
    assert SGLANG_DIGEST in example
    assert "a770-builder/sglang-flashnext-ca:2026-10-25" in text
    assert "a770-builder/sglang-flashnext-ca:2026-10-25" in example
    assert 'entrypoint: ["python3", "/run/a770b/sglang_launch.py"]' in text
    assert "127.0.0.1:${A770B_PORT}:${A770B_PORT}" in text
    assert "mem_limit: 40g" in text and "memswap_limit: 40g" in text
    assert 'cpuset: "8-23"' in text
    assert "shm_size: 8g" in text
    assert "label=disable" in text
    assert "card0" not in text and "renderD128" not in text
    # the key file is a read-only mount; the key is never a word of the envelope or the argv
    assert "${A770B_API_KEY_FILE:-/dev/null}:/run/a770b/api.key:ro" in text
    assert not [ln for ln in text.splitlines() if "--api-key" in ln and not ln.lstrip().startswith("#")]
    for target in (
        "/xfs:ro",
        "/opt/trellis-serve/xpu/exl3xpu/sglang_plugin.py:ro",
        "/opt/trellis-serve/xpu/exl3xpu/nvtier.py:ro",
        "/opt/trellis-serve/xpu/exl3xpu/moe_offload.py:ro",
        "/n104/_moe_a8.so:ro",
        "/n104/qsa_row_sycl.so:ro",
        "/hc:ro",
        "/n107qsa:ro",
        "/opt/trellis-serve/xpu/exl3xpu/qsa_xpu_base.py:ro",
        "/opt/trellis-serve/xpu/exl3xpu/qsa_xpu.py:ro",
        ":/tcache",
        "/models/${A770B_SGLANG_MODEL_NAME}:ro",
    ):
        assert target in text
    for line in (
        "HOME=/tmp",
        "HF_HUB_OFFLINE=1",
        "ZE_AFFINITY_MASK=0",
        "NEOReadDebugKeys=1",
        "EnableSharedSystemUsmSupport=1",
        "EnableRecoverablePageFaults=1",
        "EXL3_MOE_SLOTS=8000",
        "EXL3_MOE_CACHE=1",
        "EXL3_NVTIER_SVM_PREFETCH=1",
        "EXL3_NVTIER_STAGE=1",
        "EXL3_NVTIER_NO_VICTIM=0",
        "EXL3_NVTIER_ASYNC=1",
        "EXL3_HC_DIR=/hc",
        "EXL3_HC_XPU=1",
        "EXL3_HC_MIX=epilogue",
        "EXL3_HC_COMBINE=torch",
        "TRITON_CACHE_DIR=/tcache",
        "EXL3_NVTIER_STAGE_PROF=0",
        "EXL3_NVTIER_STAGE_HOSTBUF=5",
        "EXL3_NVTIER_PREFILL_M=5",
        "EXL3_NVTIER_PROF_EVERY=48",
        "EXL3_NVTIER_FILL_THREADS=8",
        "EXL3_NVTIER=1",
        "EXL3_NVTIER_STORE=/xfs/qwen_experts.bin",
        "EXL3_NVTIER_RAM_GB=20",
        "EXL3_NVTIER_LAYERS=48",
        "EXL3_NGRAM_TIER=nvme",
        "SGLANG_EXL3_NGRAM_RAM_GB=1",
        "SGLANG_EXL3_KV_BITS=5",
        "EXL3_QSA_DENSE_BYTES=134217728",
        "EXL3_QSA_ROWS=64",
        "EXL3_TORCH_MEM_FRACTION=0.95",
        "TORCHINDUCTOR_COMPILE_THREADS=1",
        "EXL3_QSA_IMPL=sycl_row",
        "EXL3_QSA_SELECT=sycl",
        "EXL3_QSA_TRITON_CHECK=4",
        "EXL3_QSA_SELECT_CHECK=4",
        "EXL3_MOE_LIB=/n104/_moe_a8.so",
        "EXL3_QSA_SYCL_LIB=/n104/qsa_row_sycl.so",
        "EXL3_MODEL_PATH=/models/model",
    ):
        assert line in example


def test_plan_sglang_carries_the_trial_server_flags(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    profile = _sglang_fixture(tmp_path / "fixture.json", SGLANG_MODEL)
    env = _env(
        tmp_path, bin_,
        A770B_SERVED_BACKEND="sglang",
        A770B_COMPOSE_FILE=str(SGLANG_YAML),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "missing-sglang.env"),
        A770B_PROFILES_FILE=str(profile),
        A770B_ALIAS="flashnext",
        A770B_PORT="30260",
        A770B_CARD_VRAM_TOTAL="32",
    )
    (Path(env["A770B_MODELS"]) / SGLANG_MODEL).mkdir()
    r, _model = _plan_sglang_from_fixture(tmp_path, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "entrypoint: python3 /run/a770b/sglang_launch.py" in r.stdout
    argv = _argv_lines(r.stdout)
    assert argv[0] == "-m"
    assert argv[1] == "sglang.launch_server"
    assert "python3" not in argv
    assert "--model-path" in argv
    assert argv[argv.index("--model-path") + 1] == f"/models/{SGLANG_MODEL}"
    assert argv[argv.index("--quantization") + 1] == "exl3"
    assert argv[argv.index("--served-model-name") + 1] == "flashnext"
    assert argv[argv.index("--context-length") + 1] == str(SGLANG_CTX)
    assert argv[argv.index("--port") + 1] == "30260"
    assert argv[argv.index("--tool-call-parser") + 1] == "qwen3_coder"
    assert argv[argv.index("--reasoning-parser") + 1] == "qwen3"
    assert argv[argv.index("--max-total-tokens") + 1] == str(SGLANG_CTX)
    for flag in (
        "--trust-remote-code",
        "--disable-shared-experts-fusion",
    ):
        assert flag in argv
    assert argv[argv.index("--device") + 1] == "xpu"
    assert argv[argv.index("--kv-cache-dtype") + 1] == "fp8_e4m3"
    assert argv[argv.index("--mem-fraction-static") + 1] == "0.85"
    assert argv[argv.index("--chunked-prefill-size") + 1] == "8192"
    assert argv[argv.index("--max-running-requests") + 1] == "4"
    assert argv[argv.index("--dtype") + 1] == "bfloat16"
    assert argv[argv.index("--max-mamba-cache-size") + 1] == "32"
    assert argv[argv.index("--cuda-graph-backend-decode") + 1] == "full"
    bs = argv.index("--cuda-graph-bs-decode")
    assert argv[bs + 1:bs + 4] == ["1", "2", "4"]
    assert "--api-key" not in argv
    assert "compose:" in r.stdout
    # plan prints the compose line; it must not have executed it
    assert not log.exists()


def test_plan_sglang_refuses_auto_and_empty_parsers_before_docker(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    (tmp_path / "models").mkdir(exist_ok=True)
    env = _env(
        tmp_path, bin_,
        A770B_SERVED_BACKEND="sglang",
        A770B_COMPOSE_FILE=str(SGLANG_YAML),
        A770B_QUANT="exl3",
        TOOL_PARSER="auto",
        REASONING_PARSER="qwen3",
    )
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "refuses --tool-call-parser auto" in r.stderr
    assert not log.exists()

    env["TOOL_PARSER"] = "qwen3_coder"
    env["REASONING_PARSER"] = ""
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 2
    assert "reasoning-parser" in r.stderr
    assert not log.exists()

    env["REASONING_PARSER"] = "bad;value"
    r = _run(env, "plan", GGUF, "8192")
    assert r.returncode == 2
    assert "reasoning-parser" in r.stderr
    assert not log.exists()


def test_start_sglang_missing_env_file_names_the_example_before_docker(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    env = _env(
        tmp_path, bin_,
        A770B_SERVED_BACKEND="sglang",
        A770B_COMPOSE_FILE=str(SGLANG_YAML),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "no-sglang.env"),
        A770B_QUANT="exl3",
        TOOL_PARSER="qwen3_coder",
        REASONING_PARSER="qwen3",
    )
    env.pop("A770B_SGLANG_IMAGE", None)
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "no-sglang.env.example" in r.stderr
    assert not log.exists()


def test_start_sglang_refuses_novict_and_a_mismatched_node_before_docker(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    nodes = _sglang_nodes(tmp_path)
    env = _env(
        tmp_path, bin_,
        A770B_SERVED_BACKEND="sglang",
        A770B_COMPOSE_FILE=str(SGLANG_YAML),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "no-sglang.env"),
        A770B_QUANT="exl3",
        TOOL_PARSER="qwen3_coder",
        REASONING_PARSER="qwen3",
        A770B_CARD_VRAM_TOTAL="32",
        NOVICT="1",
        **nodes,
    )
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "victim write-back stays on" in r.stderr
    assert not log.exists()

    env["NOVICT"] = "0"
    env["EXL3_NVTIER_NO_VICTIM"] = "1"
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 2
    assert "victim write-back stays on" in r.stderr
    assert not log.exists()

    env["EXL3_NVTIER_NO_VICTIM"] = "0"
    env["A770B_SGLANG_RENDER_NODE"] = "/dev/dri/renderD128"
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 2
    assert "by-path nodes" in r.stderr
    assert not log.exists()


def test_start_sglang_keeps_a_load_above_the_llama_cap_and_below_the_card(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "exit 0")
    used = 20 * 2**30
    _make_bin(
        bin_, "nvtop",
        "echo '[{\"device_name\": \"Intel Arc A770 DG2\", \"mem_total\": 34359738368, "
        f"\"mem_used\": {used}, \"mem_free\": 0}}]'",
    )
    nodes = _sglang_nodes(tmp_path)
    nodes["A770B_SGLANG_IMAGE"] = (
        "example.invalid/sglang@sha256:"
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    )
    env = _env(
        tmp_path, bin_,
        A770B_SERVED_BACKEND="sglang",
        A770B_COMPOSE_FILE=str(SGLANG_YAML),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "no-sglang.env"),
        A770B_QUANT="exl3",
        TOOL_PARSER="qwen3_coder",
        REASONING_PARSER="qwen3",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="15.3",
        A770B_MIN_VRAM_MB="0",
        EXL3_NVTIER_NO_VICTIM="0",
        **nodes,
    )
    # a healthy server is then asked whether it is closed behind the key
    from test_sglang_key import _Server

    key = "a770b-" + os.urandom(24).hex()      # a fixed word could sit on some other command line
    Path(env["A770B_API_KEY_FILE"]).write_text(key + "\n", encoding="utf-8")
    with _Server(key) as server:
        env["A770B_PORT"] = str(server.port)
        r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "the card total" in r.stdout
    assert "VRAM after load" in r.stdout
    assert "STOPPED" not in r.stderr
    ov = json.loads((Path(env["A770B_DATA"]) / "logs" / "compose-argv.override.json").read_text(encoding="utf-8"))
    assert ov["services"]["llama"]["entrypoint"] == ["python3", "/run/a770b/sglang_launch.py"]
    assert ov["services"]["llama"]["command"][0] == "-m"
    assert "python3" not in ov["services"]["llama"]["command"]


def test_start_sglang_stops_when_used_vram_exceeds_the_card(tmp_path):
    bin_, log = _fake_runtime(tmp_path)
    _make_bin(bin_, "curl", "exit 0")
    used = 33 * 2**30
    _make_bin(
        bin_, "nvtop",
        "echo '[{\"device_name\": \"Intel Arc A770 DG2\", \"mem_total\": 34359738368, "
        f"\"mem_used\": {used}, \"mem_free\": 0}}]'",
    )
    nodes = _sglang_nodes(tmp_path)
    nodes["A770B_SGLANG_IMAGE"] = (
        "example.invalid/sglang@sha256:"
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    )
    env = _env(
        tmp_path, bin_,
        A770B_SERVED_BACKEND="sglang",
        A770B_COMPOSE_FILE=str(SGLANG_YAML),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "no-sglang.env"),
        A770B_QUANT="exl3",
        TOOL_PARSER="qwen3_coder",
        REASONING_PARSER="qwen3",
        A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="15.3",
        A770B_MIN_VRAM_MB="0",
        EXL3_NVTIER_NO_VICTIM="0",
        **nodes,
    )
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "the card total" in r.stderr
    assert "STOPPED" in r.stderr
    _assert_log_kept_before_exact_teardown(log, r.stderr, Path(env["A770B_DATA"]))


FRAMEWORK_NAMES = ("vllm-embed", "vllm-rerank", "neo4j-memory", "postgres-vector")


def test_b70_envelope_keeps_the_measured_limits():
    text = SGLANG_YAML.read_text(encoding="utf-8")
    assert "mem_limit: 40g" in text
    assert "memswap_limit: 40g" in text
    assert "shm_size: 8g" in text
    assert 'cpuset: "8-23"' in text
    assert "${EXL3_NVTIER_RAM_GB:-20}" in text
    example = SGLANG_ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "EXL3_NVTIER_RAM_GB=20" in example
    assert "64 GiB" in example
    assert "32 GiB" in example
    assert "24" + "g" not in text
    assert ":-" + "12" not in text


def _label_docker(tmp_path: Path, state: dict) -> tuple[Path, Path, Path]:
    """A docker that answers from compose labels. It never talks to a live daemon."""
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    state_path = tmp_path / "containers.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    script = r'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path
args = sys.argv[1:]
log = Path(os.environ["FAKE_DOCKER_LOG"])
state_path = Path(os.environ["FAKE_STATE"])
with log.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\n")
state = json.loads(state_path.read_text(encoding="utf-8"))

def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")

def split_compose(rest):
    i = 0
    project = None
    files = []
    while i < len(rest):
        a = rest[i]
        if a == "--env-file" and i + 1 < len(rest):
            i += 2
            continue
        if a == "-p" and i + 1 < len(rest):
            project = rest[i + 1]
            i += 2
            continue
        if a == "-f" and i + 1 < len(rest):
            files.append(rest[i + 1])
            i += 2
            continue
        break
    return project, files, rest[i:], i

if args[:3] == ["image", "inspect", "-f"]:
    print("sha256:" + "0" * 64)
    sys.exit(0)
if args[:2] == ["compose", "version"]:
    print("Docker Compose version v2.30.0")
    sys.exit(0)
if args and args[0] == "compose":
    project, files, tail, _ = split_compose(args[1:])
    cmd = tail[0] if tail else ""
    joined = ",".join(files)
    service = next((t for t in tail[1:] if not t.startswith("-")), "")
    show_all = "--all" in tail
    chosen = []
    for c in state["containers"]:
        if c["project"] != project or c["files"] != joined:
            continue
        if service and c["service"] != service:
            continue
        if not show_all and not c["running"]:
            continue
        chosen.append(c)
    if cmd == "ps":
        for c in chosen:
            print(c["id"])
        sys.exit(0)
    if cmd == "down":
        if state.get("down_exit"):
            print("compose error", file=sys.stderr)
            sys.exit(1)
        if not state.get("down_leaves"):
            for c in chosen:
                c["running"] = False
            save()
        sys.exit(0)
    if cmd == "up":
        lbls = {"com.docker.compose.project": project, "com.docker.compose.service": "llama"}
        for fp in files:
            try:
                doc = json.loads(Path(fp).read_text(encoding="utf-8"))
                ol = ((doc.get("services") or {}).get("llama") or {}).get("labels")
                if isinstance(ol, dict):
                    lbls.update(ol)
            except Exception:
                pass
        started = False
        for c in state["containers"]:
            if c["project"] == project and c["files"] == joined:
                c["running"] = True
                c["pid"] = c.get("pid") or 4242
                c["labels"] = lbls
                started = True
        if not started:
            state["containers"].append({
                "id": "started",
                "name": "a770-builder-llama-1",
                "project": project or "",
                "service": "llama",
                "files": joined,
                "running": True,
                "pid": 4242,
                "labels": lbls,
                "log": "started log",
            })
        save()
        sys.exit(0)
    sys.exit(0)
if args and args[0] == "ps":
    show_all = any(a == "--all" or (a.startswith("-") and not a.startswith("--") and "a" in a) for a in args[1:])
    no_trunc = "--no-trunc" in args[1:]
    want = {}
    for i, a in enumerate(args):
        if a == "--filter" and i + 1 < len(args) and args[i + 1].startswith("label="):
            key, value = args[i + 1][len("label="):].split("=", 1)
            want[key] = value
        elif a.startswith("label="):
            key, value = a[len("label="):].split("=", 1)
            want[key] = value
    for c in state["containers"]:
        if not show_all and not c["running"]:
            continue
        clbls = dict(c.get("labels") or {})
        clbls.setdefault("com.docker.compose.project", c["project"])
        clbls.setdefault("com.docker.compose.service", c["service"])
        if any(clbls.get(k) != v for k, v in want.items()):
            continue
        print(c["id"] if no_trunc else c["id"][:12])
    sys.exit(0)
if args[:2] == ["inspect", "-f"] and len(args) >= 4:
    fmt, cid = args[2], args[3]
    c = next((x for x in state["containers"] if x["id"] == cid), None)
    if c is None:
        print(f"Error: No such object: {cid}", file=sys.stderr)
        sys.exit(1)
    lbl_m = re.search(r'index \.Config\.Labels "([^"]+)"', fmt)
    if lbl_m:
        clbls = dict(c.get("labels") or {})
        clbls.setdefault("com.docker.compose.project", c["project"])
        clbls.setdefault("com.docker.compose.service", c["service"])
        if "files" in c:
            clbls.setdefault("com.docker.compose.project.config_files", c["files"])
        print(clbls.get(lbl_m.group(1), ""))
    elif fmt == "{{.State.Pid}}":
        print(c["pid"] if c["running"] else 0)
    elif fmt == "{{.State.Running}}":
        print("true" if c["running"] else "false")
    elif fmt == "{{.Id}}":
        print(c["id"])
    elif fmt == "{{.Name}}":
        print("/" + c["name"])
    elif "config_files" in fmt:
        print(c["files"])
    else:
        print("")
    sys.exit(0)
if args and args[0] == "stop" and len(args) >= 2:
    c = next((x for x in state["containers"] if x["id"] == args[1]), None)
    if c is None:
        sys.exit(1)
    c["running"] = False
    save()
    sys.exit(0)
if args and args[0] == "rm" and len(args) >= 2:
    cid = args[-1]
    before = len(state["containers"])
    state["containers"] = [x for x in state["containers"] if x["id"] != cid]
    save()
    sys.exit(0 if len(state["containers"]) < before else 1)
if args and args[0] == "logs" and len(args) >= 2:
    c = next((x for x in state["containers"] if x["id"] == args[1]), None)
    if c is None or not c.get("log_ok", True):
        sys.exit(1)
    print(c.get("log", ""))
    sys.exit(0)
sys.exit(0)
'''
    path = bin_ / "docker"
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    _make_bin(bin_, "curl", 'echo \'{"ok": true}\'; exit 0')
    _make_bin(bin_, "pgrep", 'printf "%s\\n" ${FAKE_PGREP:-}')
    _make_bin(bin_, "nvtop", 'echo \'[{"device_name": "Intel Arc A770 DG2", "mem_total": 17179869184, "mem_used": 0, "mem_free": 17179869184}]\'')
    return bin_, log, state_path


def _stop_world(tmp_path: Path, *, down_exit: bool = False, down_leaves: bool = False):
    override = tmp_path / "data" / "logs" / "compose-argv.override.json"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text("{}\n", encoding="utf-8")
    foreign_a = tmp_path / "other-a.yaml"
    foreign_b = tmp_path / "other-b.yaml"
    foreign_a.write_text("services: {}\n", encoding="utf-8")
    foreign_b.write_text("services: {}\n", encoding="utf-8")
    ours = f"{SGLANG_YAML},{override}"
    foreign = f"{foreign_a},{foreign_b}"
    containers = [
        {"id": "both", "name": "a770-builder-llama-1", "project": "a770-builder", "service": "llama",
         "files": ours, "running": True, "pid": 4242, "log": "yaml-plus-override log"},
        {"id": "otherwt", "name": "a770-builder-llama-2", "project": "a770-builder", "service": "llama",
         "files": foreign, "running": True, "pid": 4243, "log": "other-worktree log"},
        {"id": "otherproj", "name": "someone-llama", "project": "someone-else", "service": "llama",
         "files": foreign, "running": True, "pid": 4244, "log": "other-project log"},
    ]
    for i, name in enumerate(FRAMEWORK_NAMES):
        containers.append({
            "id": f"fw{i}", "name": name, "project": "a770-builder", "service": "llama",
            "files": f"{tmp_path}/framework-{name}.yaml", "running": True, "pid": 5000 + i,
            "log": f"{name} log",
        })
    bin_, log, state_path = _label_docker(tmp_path, {"down_exit": down_exit, "down_leaves": down_leaves, "containers": containers})
    env = _env(
        tmp_path, bin_,
        A770B_COMPOSE_FILE=str(SGLANG_YAML),
        A770B_COMPOSE_PROJECT="a770-builder",
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "missing.env"),
        FAKE_DOCKER_LOG=str(log),
        FAKE_STATE=str(state_path),
    )
    logs = Path(env["A770B_DATA"]) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "llamacpp-a770.pid").write_text("99999\n", encoding="utf-8")
    (logs / "live-backend.json").write_text("{}\n", encoding="utf-8")
    return env, log, state_path, logs


def _running_ids(state_path: Path) -> set[str]:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    return {c["id"] for c in state["containers"] if c["running"]}


def test_stop_removes_the_override_container_and_another_worktree(tmp_path):
    env, log, state_path, logs = _stop_world(tmp_path)
    r = _run(env, "stop")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "stopped (compose project a770-builder)" in r.stdout
    assert not (logs / "llamacpp-a770.pid").exists()
    assert not (logs / "live-backend.json").exists()
    running = _running_ids(state_path)
    assert "both" not in running
    assert "otherwt" not in running
    assert "otherproj" in running
    for i in range(len(FRAMEWORK_NAMES)):
        assert f"fw{i}" in running
    calls = log.read_text(encoding="utf-8").splitlines()
    assert not any(c.split()[0] == "rm" for c in calls if c.split())
    assert any(" logs both" in f" {c} " for c in calls)
    assert not any(" logs otherproj" in f" {c} " or " logs fw" in f" {c} " for c in calls)
    kept = logs / "llamacpp-a770.log"
    assert kept.is_file()
    kept_text = kept.read_text(encoding="utf-8")
    assert kept_text.strip() == "yaml-plus-override log"
    assert "other-worktree log" not in kept_text
    logs_at = [i for i, c in enumerate(calls) if " logs " in f" {c} "]
    downs = [i for i, c in enumerate(calls) if c.endswith(" down") or " down" in f" {c} "]
    assert logs_at and downs and logs_at[0] < downs[0]
    assert any("other-a.yaml" in c and c.endswith(" down") or ("other-a.yaml" in c and " down" in f" {c} ") for c in calls)
    assert not any("someone-else" in c for c in calls)


def test_stop_ignores_an_exited_container_whose_compose_file_is_gone(tmp_path):
    """An exited container whose compose file is gone does not make stop exit 3, and does not delete a running container of another project."""
    override = tmp_path / "data" / "logs" / "compose-argv.override.json"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text("{}\n", encoding="utf-8")
    missing = tmp_path / "removed-worktree" / "compose.yaml"
    foreign = tmp_path / "other-project.yaml"
    foreign.write_text("services: {}\n", encoding="utf-8")
    ours = f"{SGLANG_YAML},{override}"
    containers = [
        {"id": "ghost", "name": "a770-builder-llama-old", "project": "a770-builder", "service": "llama",
         "files": str(missing), "running": False, "pid": 0, "log": "exited log"},
        {"id": "live", "name": "a770-builder-llama-1", "project": "a770-builder", "service": "llama",
         "files": ours, "running": True, "pid": 4242, "log": "yaml-plus-override log"},
        {"id": "otherproj", "name": "someone-llama", "project": "someone-else", "service": "llama",
         "files": str(foreign), "running": True, "pid": 4244, "log": "other-project log"},
        {"id": "fw0", "name": FRAMEWORK_NAMES[0], "project": "a770-builder", "service": "llama",
         "files": str(tmp_path / "framework.yaml"), "running": True, "pid": 5000, "log": "framework log"},
    ]
    bin_, log, state_path = _label_docker(tmp_path, {"containers": containers})
    env = _env(
        tmp_path, bin_,
        A770B_COMPOSE_FILE=str(SGLANG_YAML),
        A770B_COMPOSE_PROJECT="a770-builder",
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "missing.env"),
        FAKE_DOCKER_LOG=str(log),
        FAKE_STATE=str(state_path),
    )
    logs = Path(env["A770B_DATA"]) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "llamacpp-a770.pid").write_text("99999\n", encoding="utf-8")
    (logs / "live-backend.json").write_text("{}\n", encoding="utf-8")
    r = _run(env, "stop")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "compose file is not on disk" not in (r.stdout + r.stderr)
    running = _running_ids(state_path)
    assert "live" not in running
    assert "otherproj" in running
    assert "fw0" in running
    assert "ghost" not in running
    calls = log.read_text(encoding="utf-8").splitlines()
    assert not any(c.split()[0] == "rm" for c in calls if c.split())
    assert not any("removed-worktree" in c for c in calls)


def test_start_takes_down_another_worktrees_running_container(tmp_path):
    foreign = tmp_path / "other-a.yaml"
    foreign.write_text("services: {}\n", encoding="utf-8")
    elsewhere = tmp_path / "other-project.yaml"
    elsewhere.write_text("services: {}\n", encoding="utf-8")
    containers = [
        {"id": "otherwt", "name": "a770-builder-llama-2", "project": "a770-builder", "service": "llama",
         "files": str(foreign), "running": True, "pid": 4243, "log": "other-worktree log"},
        {"id": "otherproj", "name": "someone-llama", "project": "someone-else", "service": "llama",
         "files": str(elsewhere), "running": True, "pid": 4244, "log": "other-project log"},
    ]
    bin_, log, state_path = _label_docker(tmp_path, {"containers": containers})
    env = _env(
        tmp_path, bin_,
        A770B_COMPOSE_FILE=str(ENVELOPE),
        A770B_COMPOSE_PROJECT="a770-builder",
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "missing.env"),
        FAKE_DOCKER_LOG=str(log),
        FAKE_STATE=str(state_path),
    )
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 0, r.stdout + r.stderr
    running = _running_ids(state_path)
    assert "otherwt" not in running
    assert "otherproj" in running
    calls = log.read_text(encoding="utf-8").splitlines()
    foreign_downs = [i for i, c in enumerate(calls) if "other-a.yaml" in c and " down" in f" {c} "]
    ups = [i for i, c in enumerate(calls) if " up " in f" {c} "]
    assert foreign_downs and ups and foreign_downs[0] < ups[0]


def test_stop_keeps_the_pidfile_when_down_leaves_the_container(tmp_path):
    env, _, state_path, logs = _stop_world(tmp_path, down_leaves=True)
    r = _run(env, "stop")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "stopped (compose project" not in (r.stdout + r.stderr)
    assert "still running" in r.stderr
    assert (logs / "llamacpp-a770.pid").is_file()
    assert (logs / "live-backend.json").is_file()
    assert "both" in _running_ids(state_path)
    assert "otherwt" in _running_ids(state_path)


def test_stop_keeps_the_pidfile_when_compose_errors(tmp_path):
    env, _, state_path, logs = _stop_world(tmp_path, down_exit=True)
    r = _run(env, "stop")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "stopped (compose project" not in (r.stdout + r.stderr)
    assert "compose down failed" in r.stderr
    assert (logs / "llamacpp-a770.pid").is_file()
    assert (logs / "live-backend.json").is_file()
    assert "both" in _running_ids(state_path)
    assert "otherwt" in _running_ids(state_path)


def test_start_with_no_previous_container_does_not_warn_about_the_new_log(tmp_path):
    bin_, _ = _fake_runtime(tmp_path, running=False)
    r = _run(_env(tmp_path, bin_), "start", GGUF, "8192")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "could not be kept" not in r.stderr
    assert "new server" not in r.stderr


def test_start_with_a_previous_container_keeps_that_log_before_down(tmp_path):
    bin_, log = _fake_runtime(tmp_path, running=True)
    env = _env(tmp_path, bin_)
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "new server" not in r.stderr
    _assert_log_kept_before_down(log, r.stderr, Path(env["A770B_DATA"]))


def test_unattached_sglang_stage_counters_skip_diff_with_one_warning(tmp_path):
    """sglang has no prometheus counter diff. An unattached run warns once and does not call diff."""
    script = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
    data = tmp_path / "data"
    log = tmp_path / "python-argv.log"
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    real = shutil.which("python3")
    _make_bin(
        bin_, "python3",
        f'printf "%s\\n" "$*" >> "{log}"\n'
        'case " $* " in\n'
        '  *" diff "*) exit 99;;\n'
        "esac\n"
        f'exec "{real}" "$@"\n',
    )
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    env = {
        "PATH": f"{bin_}:{os.environ.get('PATH', '')}",
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "A770B_PROJECT": str(ROOT),
        "A770B_DATA": str(data),
        "A770B_REFUSE": "/nonexistent",
        "A770B_CARD_MODE": "inference",
        "A770B_SERVED_ENGINE": "sglang",
        "XDG_CONFIG_HOME": str(xdg),
        "TMPDIR": str(tmp_path),
    }
    r = subprocess.run(
        ["bash", "-c", '. "$1"; _stage_counters "$2"', "_", str(script), "sg-label"],
        capture_output=True, text=True, env=env, cwd=ROOT,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    warnings = [ln for ln in r.stderr.splitlines() if "⚠" in ln]
    assert warnings == ["⚠ sglang has no prometheus counter diff"], warnings
    called = log.read_text(encoding="utf-8") if log.exists() else ""
    assert " diff " not in f" {called} "
    assert not (data / "results" / "sg-label.counters.json").exists()


def test_fail_started_removes_only_created_cid_and_retains_evidence_when_teardown_fails(tmp_path):
    # Case 1: failed start tears down ONLY its own full container id (never project-wide compose down)
    full_id = "c" * 64
    bin_, log = _fake_runtime(tmp_path, ps_id=full_id, running=False)
    _make_bin(bin_, "curl", "exit 1")
    env = _env(tmp_path, bin_, A770B_HEALTH_TRIES="1", A770B_HEALTH_PAUSE="0")
    r = _run(env, "start", GGUF, "8192")
    assert r.returncode == 3, r.stdout + r.stderr
    _assert_log_kept_before_exact_teardown(log, r.stderr, Path(env["A770B_DATA"]), ps_id=full_id)
    assert not (Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.cid").exists()

    # Case 2: failing docker rm retains cid/pid/mark/sidecar ownership files + log and fails loudly
    d2 = tmp_path / "fail-rm"
    d2.mkdir()
    survive_id = "d" * 64
    bin2, log2 = _fake_runtime(d2, ps_id=survive_id, running=False, rm_fails=True)
    _make_bin(bin2, "curl", "exit 1")
    env2 = _env(d2, bin2, A770B_HEALTH_TRIES="1", A770B_HEALTH_PAUSE="0")
    r2 = _run(env2, "start", GGUF, "8192")
    assert r2.returncode == 3
    assert "could not be torn down cleanly" in r2.stderr
    logs2 = Path(env2["A770B_DATA"]) / "logs"
    assert (logs2 / "llamacpp-a770.cid").read_text(encoding="utf-8").strip() == survive_id
    assert (logs2 / "llamacpp-a770.log").is_file()


def test_compose_ownership_replacement_partial_creation_and_unreachable_daemon(tmp_path):
    # 1. Replacement between creation and discovery: unrelated replacement container without our invocation
    # label must NEVER be adopted into CIDFILE or reported as started.
    d1 = tmp_path / "replaced"
    d1.mkdir()
    repl_id = "e" * 64
    bin1, _ = _fake_runtime(d1, running=False, replace_with_id=repl_id)
    env1 = _env(d1, bin1)
    r1 = _run(env1, "start", GGUF, "8192")
    assert r1.returncode == 3, r1.stdout + r1.stderr
    assert "positive container ownership" in r1.stderr
    assert "▶ started server container" not in r1.stdout
    logs1 = Path(env1["A770B_DATA"]) / "logs"
    assert not (logs1 / "llamacpp-a770.cid").exists()
    assert not (logs1 / "llamacpp-a770.pid").exists()

    # 2. Partial Compose failure: `up` creates our labeled container then fails. Recover that exact full ID
    # and clean it up (or retain CIDFILE if teardown fails).
    d2 = tmp_path / "partial-clean"
    d2.mkdir()
    part_id = "f" * 64
    bin2, log2 = _fake_runtime(d2, ps_id=part_id, running=False, partial_create=True)
    env2 = _env(d2, bin2)
    r2 = _run(env2, "start", GGUF, "8192")
    assert r2.returncode == 1, r2.stdout + r2.stderr
    assert f"partially created container {part_id} was stopped and removed" in r2.stderr
    calls2 = log2.read_text(encoding="utf-8").splitlines()
    assert any(c.strip() == f"stop {part_id}" for c in calls2), calls2
    assert any(c.strip() == f"rm -f {part_id}" for c in calls2), calls2
    assert not (Path(env2["A770B_DATA"]) / "logs" / "llamacpp-a770.cid").exists()

    d3 = tmp_path / "partial-survive"
    d3.mkdir()
    bin3, _ = _fake_runtime(d3, ps_id=part_id, running=False, partial_create=True, rm_fails=True)
    env3 = _env(d3, bin3)
    r3 = _run(env3, "start", GGUF, "8192")
    assert r3.returncode == 3, r3.stdout + r3.stderr
    assert "could not be torn down cleanly" in r3.stderr
    logs3 = Path(env3["A770B_DATA"]) / "logs"
    assert (logs3 / "llamacpp-a770.cid").read_text(encoding="utf-8").strip() == part_id

    # 3. stop-id with unreachable Docker daemon must NOT erase ownership files or exit 0.
    d4 = tmp_path / "unreachable"
    d4.mkdir()
    bin4, _ = _fake_runtime(d4, ps_id=part_id, running=True, daemon_unreachable=True)
    env4 = _env(d4, bin4)
    logs4 = Path(env4["A770B_DATA"]) / "logs"
    logs4.mkdir(parents=True, exist_ok=True)
    (logs4 / "llamacpp-a770.cid").write_text(part_id + "\n", encoding="utf-8")
    (logs4 / "llamacpp-a770.invocation").write_text("inv-partial-4\n", encoding="utf-8")
    (logs4 / "llamacpp-a770.pid").write_text("4242\n", encoding="utf-8")
    r4 = _run(env4, "stop-id", part_id)
    assert r4.returncode == 3, r4.stdout + r4.stderr
    assert "docker daemon error" in r4.stderr
    assert (logs4 / "llamacpp-a770.cid").read_text(encoding="utf-8").strip() == part_id
    assert (logs4 / "llamacpp-a770.invocation").read_text(encoding="utf-8").strip() == "inv-partial-4"
    assert (logs4 / "llamacpp-a770.pid").read_text(encoding="utf-8").strip() == "4242"


def test_stop_id_preserves_ownership_on_ambiguous_inspect_and_rejects_foreign_or_named_targets(tmp_path):
    owned_id = "1" * 64
    foreign_id = "2" * 64
    other_proj_id = "3" * 64

    # 1. Generic inspect error while the requested ID is still present in `ps -aq` must NOT erase ownership files.
    d1 = tmp_path / "generic-inspect-err"
    d1.mkdir()
    bin1, log1 = _fake_runtime(d1, ps_id=owned_id, running=True, exited=True, inspect_error="Error response from daemon: unexpected metadata error")
    env1 = _env(d1, bin1)
    logs1 = Path(env1["A770B_DATA"]) / "logs"
    logs1.mkdir(parents=True, exist_ok=True)
    (logs1 / "llamacpp-a770.cid").write_text(owned_id + "\n", encoding="utf-8")
    (logs1 / "llamacpp-a770.invocation").write_text("inv-owned-1\n", encoding="utf-8")
    (logs1 / "llamacpp-a770.pid").write_text("4242\n", encoding="utf-8")
    r1 = _run(env1, "stop-id", owned_id)
    assert r1.returncode == 3, r1.stdout + r1.stderr
    assert (logs1 / "llamacpp-a770.cid").read_text(encoding="utf-8").strip() == owned_id
    assert (logs1 / "llamacpp-a770.invocation").read_text(encoding="utf-8").strip() == "inv-owned-1"
    assert (logs1 / "llamacpp-a770.pid").read_text(encoding="utf-8").strip() == "4242"
    calls1 = log1.read_text(encoding="utf-8").splitlines()
    assert not any(c.startswith("stop ") or c.startswith("rm ") for c in calls1), calls1

    # 2. Start writes verified full ID + invocation record; foreign IDs, mismatched labels, and mutable names are refused.
    d2 = tmp_path / "ownership-binding"
    d2.mkdir()
    bin2, log2 = _fake_runtime(d2, ps_id=owned_id, running=False)
    env2 = _env(d2, bin2)
    r_start = _run(env2, "start", GGUF, "8192")
    assert r_start.returncode == 0, r_start.stdout + r_start.stderr
    logs2 = Path(env2["A770B_DATA"]) / "logs"
    assert (logs2 / "llamacpp-a770.cid").read_text(encoding="utf-8").strip() == owned_id
    recorded_inv = (logs2 / "llamacpp-a770.invocation").read_text(encoding="utf-8").strip()
    assert recorded_inv

    # Inject a foreign container and a container in another project into docker.state.json
    state_path = d2 / "docker.state.json"
    st = json.loads(state_path.read_text(encoding="utf-8"))
    st["containers"].extend([
        {
            "id": foreign_id,
            "name": "foreign-llama-1",
            "project": "a770-builder",
            "service": "llama",
            "running": True,
            "pid": "5151",
            "labels": {
                "com.docker.compose.project": "a770-builder",
                "com.docker.compose.service": "llama",
                "builder.invocation": "different-inv",
            },
        },
        {
            "id": other_proj_id,
            "name": "other-project-db",
            "project": "other-project",
            "service": "db",
            "running": True,
            "pid": "6161",
            "labels": {
                "com.docker.compose.project": "other-project",
                "com.docker.compose.service": "db",
                "builder.invocation": recorded_inv,
            },
        },
    ])
    state_path.write_text(json.dumps(st), encoding="utf-8")

    # 2a. Mutable container names and short IDs are rejected without touching docker stop/rm or ownership files.
    for bad_target in ("a770-builder-llama-1", "foreign-llama-1", owned_id[:12]):
        r_bad = _run(env2, "stop-id", bad_target)
        assert r_bad.returncode == 2, (bad_target, r_bad.stdout, r_bad.stderr)
        assert (logs2 / "llamacpp-a770.cid").read_text(encoding="utf-8").strip() == owned_id
        assert (logs2 / "llamacpp-a770.invocation").read_text(encoding="utf-8").strip() == recorded_inv

    # 2b. Foreign full IDs are refused without touching docker stop/rm or original ownership files.
    for foreign in (foreign_id, other_proj_id):
        r_for = _run(env2, "stop-id", foreign)
        assert r_for.returncode == 3, (foreign, r_for.stdout, r_for.stderr)
        assert (logs2 / "llamacpp-a770.cid").read_text(encoding="utf-8").strip() == owned_id
        assert (logs2 / "llamacpp-a770.invocation").read_text(encoding="utf-8").strip() == recorded_inv
        assert (logs2 / "llamacpp-a770.pid").read_text(encoding="utf-8").strip() == "4242"

    # 2c. Even if CIDFILE were overwritten with a foreign container ID, invocation/project/service mismatch still refuses.
    (logs2 / "llamacpp-a770.cid").write_text(foreign_id + "\n", encoding="utf-8")
    r_tamper = _run(env2, "stop-id", foreign_id)
    assert r_tamper.returncode == 3, r_tamper.stdout + r_tamper.stderr
    assert "ownership mismatch" in r_tamper.stderr
    assert (logs2 / "llamacpp-a770.cid").read_text(encoding="utf-8").strip() == foreign_id

    (logs2 / "llamacpp-a770.cid").write_text(other_proj_id + "\n", encoding="utf-8")
    r_tamper_proj = _run(env2, "stop-id", other_proj_id)
    assert r_tamper_proj.returncode == 3, r_tamper_proj.stdout + r_tamper_proj.stderr
    assert "ownership mismatch" in r_tamper_proj.stderr

    calls2 = log2.read_text(encoding="utf-8").splitlines()
    assert not any(foreign_id in c or other_proj_id in c for c in calls2 if c.startswith(("stop ", "rm "))), calls2

    # 2d. Valid recorded full ID + matching labels stops ONLY owned_id and clears ownership files.
    (logs2 / "llamacpp-a770.cid").write_text(owned_id + "\n", encoding="utf-8")
    r_ok = _run(env2, "stop-id", owned_id)
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert not (logs2 / "llamacpp-a770.cid").exists()
    assert not (logs2 / "llamacpp-a770.invocation").exists()
    assert not (logs2 / "llamacpp-a770.pid").exists()
    remaining = {c["id"] for c in json.loads(state_path.read_text(encoding="utf-8"))["containers"]}
    assert owned_id not in remaining
    assert foreign_id in remaining and other_proj_id in remaining


def test_post_load_unavailable_vram_fails_closed_unless_override_enabled(tmp_path):
    # Preflight reads a valid nvtop, then post-load telemetry drops out -> fail closed when override=0, warn when override=1.
    for allow in ("0", "1"):
        d = tmp_path / f"vram-{allow}"
        d.mkdir()
        bin_, log = _fake_runtime(d, ps_id=f"cid-vram-{allow}", running=False)
        count_file = d / "nvtop.count"
        _make_bin(bin_, "nvtop", f'''
n=$(cat "{count_file}" 2>/dev/null || echo 0)
n=$((n + 1))
printf '%s' "$n" > "{count_file}"
if [ "$n" -le 2 ]; then
  echo '[{{"device_name": "Intel Arc A770 DG2", "mem_total": 17179869184, "mem_used": 0, "mem_free": 17179869184}}]'
else
  echo '[]'
fi
''')
        env = _env(d, bin_, A770B_ALLOW_NO_NVTOP=allow, A770B_MIN_VRAM_MB="0")
        r = _run(env, "start", GGUF, "8192")
        if allow == "0":
            assert r.returncode == 3, r.stdout + r.stderr
            assert "VRAM telemetry unavailable after load" in r.stderr
            assert not (Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.cid").exists()
        else:
            assert r.returncode == 0, r.stdout + r.stderr
            assert "⚠ VRAM after load: unavailable" in r.stdout


def test_compose_image_pinning_handles_digest_id_repodigest_and_local_derivative(tmp_path):
    config_id = "sha256:" + "a" * 64
    manifest_dig = "ghcr.io/ggml-org/llama.cpp@sha256:" + "b" * 64
    other_repo_dig = "ghcr.io/other/repo@sha256:" + "c" * 64

    def _gate_env(d: Path, image_ref: str, repo_digests: list[str], extra_map: dict[str, str]):
        d.mkdir(exist_ok=True)
        bin_, log = _fake_runtime(d, running=True)
        mapping = {image_ref: (config_id, repo_digests)}
        for k, v in extra_map.items():
            mapping[k] = (v, [])
        map_file = d / "imgmap.json"
        map_file.write_text(json.dumps(mapping), encoding="utf-8")
        state_file = d / "pin-docker.state.json"
        state_file.write_text(json.dumps({
            "containers": [{
                "id": "cid123",
                "name": "a770-builder-llama-1",
                "project": "a770-builder",
                "service": "llama",
                "running": True,
                "pid": "4242",
                "labels": {
                    "com.docker.compose.project": "a770-builder",
                    "com.docker.compose.service": "llama",
                },
            }],
        }), encoding="utf-8")
        _make_bin(bin_, "docker", f'''python3 - "{log}" "{map_file}" "{state_file}" "$@" <<'PY'
import json, re, sys
from pathlib import Path
log, mfile, sfile, *argv = sys.argv[1:]
with open(log, "a") as fh:
    fh.write(" ".join(argv) + "\\n")
m = json.load(open(mfile))
state = json.loads(Path(sfile).read_text(encoding="utf-8"))
def save():
    Path(sfile).write_text(json.dumps(state), encoding="utf-8")
if argv[:3] == ["image", "inspect", "-f"]:
    fmt, name = argv[3], argv[4]
    if name not in m:
        sys.exit(1)
    cid, rds = m[name]
    if "RepoDigests" in fmt:
        for r in rds:
            print(r)
    else:
        print(cid)
    sys.exit(0)
if argv and argv[0] == "compose":
    project = "a770-builder"
    files = []
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--env-file" and i + 1 < len(argv):
            i += 2
        elif a == "-p" and i + 1 < len(argv):
            project = argv[i + 1]; i += 2
        elif a == "-f" and i + 1 < len(argv):
            files.append(argv[i + 1]); i += 2
        else:
            break
    tail = argv[i:]
    cmd = tail[0] if tail else ""
    if cmd == "down":
        state["containers"] = [c for c in state["containers"] if c.get("project") != project]
        save()
    elif cmd == "up":
        lbls = {{
            "com.docker.compose.project": project,
            "com.docker.compose.service": "llama",
            "com.docker.compose.project.config_files": ",".join(files),
        }}
        for fp in files:
            try:
                doc = json.loads(Path(fp).read_text(encoding="utf-8"))
                ol = ((doc.get("services") or {{}}).get("llama") or {{}}).get("labels")
                if isinstance(ol, dict):
                    lbls.update(ol)
            except Exception:
                pass
        state["containers"] = [c for c in state["containers"] if c.get("project") != project]
        state["containers"].append({{
            "id": "cid123",
            "name": f"{{project}}-llama-1",
            "project": project,
            "service": "llama",
            "running": True,
            "pid": "4242",
            "labels": lbls,
        }})
        save()
    elif cmd == "ps":
        show_all = "--all" in tail or "-a" in tail
        for c in state["containers"]:
            if c.get("project") == project and (show_all or c.get("running")):
                print(c["id"])
    sys.exit(0)
if argv[:2] == ["inspect", "-f"]:
    fmt, cid = argv[2], argv[3]
    c = next((x for x in state["containers"] if x["id"] == cid or x.get("name") == cid), None)
    if c is None:
        print(f"Error: No such object: {{cid}}", file=sys.stderr)
        sys.exit(1)
    lbl_m = re.search(r'index \\.Config\\.Labels "([^"]+)"', fmt)
    if lbl_m:
        print((c.get("labels") or {{}}).get(lbl_m.group(1), ""))
    elif "{{{{.Image}}}}" in fmt:
        print("{config_id}")
    elif "{{{{.Id}}}}" in fmt:
        print(c["id"])
    elif "{{{{.Name}}}}" in fmt:
        print("/" + c.get("name", "a770-builder-llama-1"))
    elif "{{{{.State.Running}}}}" in fmt:
        print("true" if c.get("running") else "false")
    elif "{{{{.State.Pid}}}}" in fmt:
        print(c.get("pid", "0"))
    else:
        print("")
    sys.exit(0)
if argv and argv[0] == "ps":
    show_all = any(a == "--all" or (a.startswith("-") and not a.startswith("--") and "a" in a) for a in argv[1:])
    want = {{}}
    i = 1
    while i < len(argv):
        if argv[i] == "--filter" and i + 1 < len(argv) and argv[i + 1].startswith("label="):
            k, v = argv[i + 1][len("label="):].split("=", 1)
            want[k] = v
            i += 2
            continue
        i += 1
    for c in state["containers"]:
        if not show_all and not c.get("running"):
            continue
        clbls = c.get("labels") or {{}}
        if any(clbls.get(k) != v for k, v in want.items()):
            continue
        print(c["id"])
    sys.exit(0)
sys.exit(0)
PY
''')
        return _env(d, bin_, A770B_LLAMA_IMAGE=image_ref), log

    # 1. Existing repo@sha256:<manifest> stays as-is (never overwritten with @config_id)
    e1, _ = _gate_env(tmp_path / "c1", manifest_dig, [manifest_dig], {})
    r1 = _run(e1, "gate")
    assert r1.returncode == 0, r1.stderr
    assert r1.stdout.strip() == manifest_dig

    # 2. Explicit sha256:<id> stays as-is
    e2, _ = _gate_env(tmp_path / "c2", config_id, [], {})
    r2 = _run(e2, "gate")
    assert r2.returncode == 0, r2.stderr
    assert r2.stdout.strip() == config_id

    # 3. Tagged image with matching RepoDigest uses RepoDigest AND local-build._running_image_matches resolves it to .Id
    e3, _ = _gate_env(tmp_path / "c3", "ghcr.io/ggml-org/llama.cpp:full-vulkan", [other_repo_dig, manifest_dig], {manifest_dig: config_id})
    r3 = _run(e3, "gate")
    assert r3.returncode == 0, r3.stderr
    assert r3.stdout.strip() == manifest_dig
    lb = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
    e3["p"] = "qwen35-9b-q4km-vulkan"
    e3["A770B_SERVED_BACKEND"] = "vulkan"
    m = subprocess.run(["bash", "-c", '. "$1"; _running_image_matches', "_", str(lb)], capture_output=True, text=True, env=e3, cwd=ROOT)
    assert m.returncode == 0, m.stderr

    # 4. Tagged local derivative (no matching RepoDigest) falls back to .Id (sha256:...) + start writes pull_policy: never
    e4, _ = _gate_env(tmp_path / "c4", "a770-builder/llama-vulkan-ca:2026-10-25", [other_repo_dig], {other_repo_dig: "sha256:" + "d" * 64})
    r4 = _run(e4, "gate")
    assert r4.returncode == 0, r4.stderr
    assert r4.stdout.strip() == config_id
    r4_start = _run(e4, "start", GGUF, "8192")
    assert r4_start.returncode == 0, r4_start.stdout + r4_start.stderr
    ov = json.loads((Path(e4["A770B_DATA"]) / "logs" / "compose-argv.override.json").read_text(encoding="utf-8"))
    assert ov["services"]["llama"]["pull_policy"] == "never"


def _once(argv, flag):
    return sum(1 for word in argv if word == flag)


def test_i1_each_engine_argv_carries_its_applied_flags_once(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    vulkan = _run(_env(tmp_path, bin_, A770B_SERVED_BACKEND="vulkan"), "plan", GGUF, "8192")
    assert vulkan.returncode == 0, vulkan.stderr
    argv = _argv_lines(vulkan.stdout)
    assert _once(argv, "--metrics") == 1
    assert argv[argv.index("-lv") + 1] == "4" and _once(argv, "-lv") == 1

    sycl_dir = tmp_path / "sycl"
    sycl_dir.mkdir()
    sycl_bin, _ = _fake_runtime(sycl_dir)
    sycl = _run(_env(sycl_dir, sycl_bin, A770B_SERVED_BACKEND="sycl"), "plan", GGUF, "8192")
    assert sycl.returncode == 0, sycl.stderr
    sycl_argv = _argv_lines(sycl.stdout)
    assert _once(sycl_argv, "--metrics") == 1 and sycl_argv[sycl_argv.index("-lv") + 1] == "4"

    vllm_dir = tmp_path / "vllm"
    vllm_dir.mkdir()
    vllm_bin, _ = _fake_runtime(vllm_dir)
    vllm = _run(_env(
        vllm_dir, vllm_bin, A770B_SERVED_BACKEND="vllm", A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0", A770B_QUANT="gptq", TOOL_PARSER="qwen3_coder",
    ), "plan", GGUF, "8192")
    assert vllm.returncode == 0, vllm.stderr
    vllm_argv = _argv_lines(vllm.stdout)
    assert _once(vllm_argv, "--enable-per-request-metrics") == 1
    assert "--metrics" not in vllm_argv and "-lv" not in vllm_argv

    sg_dir = tmp_path / "sglang"
    sg_dir.mkdir()
    sg_bin, _ = _fake_runtime(sg_dir)
    sglang = _run(_env(
        sg_dir, sg_bin, A770B_SERVED_BACKEND="sglang", A770B_QUANT="exl3",
        TOOL_PARSER="qwen3_coder", REASONING_PARSER="qwen3", A770B_PORT="30000",
    ), "plan", GGUF, "8192")
    assert sglang.returncode == 0, sglang.stderr
    sg_argv = _argv_lines(sglang.stdout)
    assert "--export-metrics-to-file" not in sg_argv
    assert "--log-requests" not in sg_argv


def test_i2_forbidden_and_duplicate_flags_refuse_before_a_container(tmp_path):
    cases = [
        ("vulkan", {"A770B_SERVED_BACKEND": "vulkan"}, ["--metrics"]),
        ("vulkan-equals", {"A770B_SERVED_BACKEND": "vulkan"}, ["--log-disable=1"]),
        ("vllm", {
            "A770B_SERVED_BACKEND": "vllm", "A770B_CARD_VRAM_TOTAL": "32",
            "A770B_VRAM_CAP_GIB": "16.0", "A770B_QUANT": "gptq", "TOOL_PARSER": "qwen3_coder",
        }, ["--disable-log-stats"]),
        ("vllm-dup", {
            "A770B_SERVED_BACKEND": "vllm", "A770B_CARD_VRAM_TOTAL": "32",
            "A770B_VRAM_CAP_GIB": "16.0", "A770B_QUANT": "gptq", "TOOL_PARSER": "qwen3_coder",
        }, ["--enable-per-request-metrics"]),
        ("vllm-underscore", {
            "A770B_SERVED_BACKEND": "vllm", "A770B_CARD_VRAM_TOTAL": "32",
            "A770B_VRAM_CAP_GIB": "16.0", "A770B_QUANT": "gptq", "TOOL_PARSER": "qwen3_coder",
        }, ["--disable_log_stats"]),
        ("vllm-underscore-no", {
            "A770B_SERVED_BACKEND": "vllm", "A770B_CARD_VRAM_TOTAL": "32",
            "A770B_VRAM_CAP_GIB": "16.0", "A770B_QUANT": "gptq", "TOOL_PARSER": "qwen3_coder",
        }, ["--no_enable_per_request_metrics=1"]),
        ("vllm-underscore-dup", {
            "A770B_SERVED_BACKEND": "vllm", "A770B_CARD_VRAM_TOTAL": "32",
            "A770B_VRAM_CAP_GIB": "16.0", "A770B_QUANT": "gptq", "TOOL_PARSER": "qwen3_coder",
        }, ["--enable_per_request_metrics"]),
        ("sglang", {
            "A770B_SERVED_BACKEND": "sglang", "A770B_QUANT": "exl3",
            "TOOL_PARSER": "qwen3_coder", "REASONING_PARSER": "qwen3",
        }, ["--log-requests"]),
        # the candidate path is this same argv, with the row extra expanded as words
        ("candidate", {"A770B_SERVED_BACKEND": "vulkan"}, ["--no-metrics"]),
    ]
    for label, overrides, extra in cases:
        for mode in ("plan", "signature", "start"):
            slot = tmp_path / f"{label}-{mode}"
            slot.mkdir()
            bin_, log = _fake_runtime(slot)
            result = _run(_env(slot, bin_, **overrides), mode, GGUF, "8192", *extra)
            assert result.returncode == 2, (label, mode, result.stderr)
            assert "refuses" in result.stderr, (label, mode, result.stderr)
            assert not log.exists() or " up " not in log.read_text(encoding="utf-8"), label


def test_start_leaves_profiling_symlinks_untouched(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_)
    logs = Path(env["A770B_DATA"]) / "logs"
    logs.mkdir(parents=True)
    receipt_target = logs / "receipt-target.json"
    log_target = logs / "log-target.txt"
    receipt_target.write_text("kept-receipt\n", encoding="utf-8")
    log_target.write_text("kept-log\n", encoding="utf-8")
    (logs / "profiling.json").symlink_to(receipt_target)
    (logs / "profiling-start.log").symlink_to(log_target)
    result = _run(env, "start", GGUF, "8192")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (logs / "profiling.json").is_symlink()
    assert (logs / "profiling-start.log").is_symlink()
    assert receipt_target.read_text(encoding="utf-8") == "kept-receipt\n"
    assert log_target.read_text(encoding="utf-8") == "kept-log\n"


def test_profiling_receipt_path_is_a_local_variable():
    """The receipt path stays inside the function that writes it."""
    text = SERVE.read_text(encoding="utf-8")
    start = text.index("_write_profiling_receipt(){")
    local_line = text[start:].splitlines()[1]
    names = local_line.removeprefix("  local ").split()
    assert "receipt" in names, local_line


def test_candidate_extra_words_are_marked_for_shellcheck():
    """The candidate extra is a word list, expanded unquoted, and marked as such for shellcheck."""
    script = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
    lines = script.read_text(encoding="utf-8").splitlines()
    hits = [
        i for i, line in enumerate(lines)
        if "$extra" in line and "A770B_SERVED_ENGINE" in line
        and line.strip().startswith("python3 ")
    ]
    assert len(hits) == 1, hits
    assert "shellcheck disable=SC2086" in lines[hits[0] - 1]


def test_start_records_an_unconfirmed_receipt_and_still_starts(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_)
    result = _run(env, "start", GGUF, "8192")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "started server container" in result.stdout
    receipt = json.loads((Path(env["A770B_DATA"]) / "logs" / "profiling.json").read_text(encoding="utf-8"))
    assert receipt["engine"] == "llama.cpp"
    assert receipt["contract"] == 1
    assert receipt["flags"] == ["--metrics", "-lv", "4"]
    assert receipt["confirmed"]["--metrics"] is False
    assert receipt["confirmed"]["-lv 4"] is False


def _metrics_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"llamacpp:prompt_tokens_total 1\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def test_start_records_a_confirmed_llama_receipt(tmp_path):
    server = _metrics_server()
    try:
        bin_, _ = _fake_runtime(tmp_path)
        env = _env(
            tmp_path, bin_,
            A770B_PORT=str(server.server_address[1]),
            FAKE_DOCKER_LOG_TEXT="verbosity = 4\n",
        )
        result = _run(env, "start", GGUF, "8192")
        assert result.returncode == 0, result.stdout + result.stderr
        receipt = json.loads((Path(env["A770B_DATA"]) / "logs" / "profiling.json").read_text(encoding="utf-8"))
        assert receipt["confirmed"]["--metrics"] is True
        assert receipt["confirmed"]["-lv 4"] is True
    finally:
        server.shutdown()


def test_start_records_a_confirmed_vllm_receipt(tmp_path):
    bin_, _ = _fake_runtime(tmp_path)
    by_path = tmp_path / "by-path"
    by_path.mkdir()
    echo = "{'enable_per_request_metrics': True}"
    env = _env(
        tmp_path, bin_,
        A770B_SERVED_BACKEND="vllm", A770B_CARD_VRAM_TOTAL="32",
        A770B_VRAM_CAP_GIB="16.0", A770B_QUANT="gptq", TOOL_PARSER="qwen3_coder",
        A770B_COMPOSE_FILE=str(VLLM_ENVELOPE),
        A770B_VLLM_IMAGE="example.invalid/vllm:local",
        A770B_BY_PATH_DIR=str(by_path),
        FAKE_DOCKER_LOG_TEXT="non-default args: " + echo,
    )
    result = _run(env, "start", GGUF, "8192")
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((Path(env["A770B_DATA"]) / "logs" / "profiling.json").read_text(encoding="utf-8"))
    assert receipt["engine"] == "vllm"
    assert receipt["confirmed"]["--enable-per-request-metrics"] is True


def test_candidate_extra_refuses_before_docker(tmp_path):
    touched = tmp_path / "docker-was-called"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/bash\ntouch \"$DOCKER_TOUCH\"\nexit 99\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    models = tmp_path / "models"
    models.mkdir()
    (models / GGUF).write_text("dummy\n", encoding="utf-8")
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    env = dict(os.environ)
    env.update({
        "PATH": f"{tmp_path}:{env.get('PATH', '')}",
        "A770B_PROJECT": str(ROOT),
        "A770B_DATA": str(tmp_path / "data"),
        "A770B_MODELS": str(models),
        "A770B_DOCKER": str(docker),
        "A770B_SERVE": "compose",
        "A770B_CARD": "",
        "A770B_SERVED_BACKEND": "vulkan",
        "XDG_CONFIG_HOME": str(xdg),
        "A770B_REFUSE": "/nonexistent",
        "DOCKER_TOUCH": str(touched),
    })
    result = subprocess.run(
        ["bash", str(ROOT / "harness" / "run_suite.sh"),
         "--model", GGUF, "--ctx", "8192", "--extra", "--no-metrics"],
        cwd=ROOT, capture_output=True, text=True, env=env,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "llama.cpp refuses --no-metrics" in result.stderr
    assert not touched.exists()


def _clean_compose_env(
    tmp_path: Path, bin_dir: Path, *, unset_vars: tuple[str, ...] = (), **overrides
) -> dict[str, str]:
    """Return a clean test env with ambient A770B_* stripped and specified vars left unset."""
    models = tmp_path / "models"
    models.mkdir(exist_ok=True)
    (models / GGUF).write_text("dummy\n", encoding="utf-8")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            ("A770B_", "DOCKER_", "CONTAINER", "PODMAN_", "NOVICT", "XDG_")
        )
        and k != "GGML_VK_DISABLE_COOPMAT"
    }
    xdg = tmp_path / "xdg"
    xdg.mkdir(exist_ok=True)
    env.update(
        A770B_PROJECT=str(ROOT),
        A770B_DATA=str(tmp_path / "data"),
        A770B_REFUSE="/nonexistent",
        A770B_SERVE="compose",
        A770B_CARD_MODE="inference",
        A770B_MODELS=str(models),
        A770B_ALLOW_NO_NVTOP="1",
        A770B_GPU_MATCH="DG2",
        A770B_VRAM_CAP_GIB="15.3",
        A770B_MIN_AVAIL_MB="1",
        A770B_API_KEY_FILE=str(tmp_path / "api.key"),
        A770B_COMPOSE_FILE=str(ENVELOPE),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "missing.env"),
        A770B_SERVED_BACKEND="vulkan",
        A770B_DOCKER="docker",
        A770B_HOST="127.0.0.1",
        A770B_PORT="9",
        A770B_PROFILES_FILE="",
        XDG_CONFIG_HOME=str(xdg),
        PATH=f"{bin_dir}:{env.get('PATH', '')}",
        FAKE_DOCKER_LOG=str(tmp_path / "docker.log"),
        FAKE_PGREP="",
    )
    env.update(overrides)
    for var in unset_vars:
        env.pop(var, None)
    return env


def _make_strict_interp_docker(
    tmp_path: Path, initial_containers: list[dict]
) -> tuple[Path, Path, Path]:
    """Create a strict fake docker that validates compose YAML interpolations and logs env snapshots."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log_path = tmp_path / "docker.log"
    state_path = tmp_path / "containers.json"
    state_path.write_text(json.dumps({"containers": initial_containers}), encoding="utf-8")
    env_log = tmp_path / "compose-env.jsonl"

    script = f'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path({str(log_path)!r})
state_path = Path({str(state_path)!r})
env_log = Path({str(env_log)!r})
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")

state = json.loads(state_path.read_text(encoding="utf-8"))

def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")

def parse_env_file(path_str):
    vals = {{}}
    if not path_str:
        return vals
    p = Path(path_str)
    if not p.is_file():
        return vals
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.rstrip("\\r")
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1]
        vals[k] = v
    return vals

def split_compose(rest):
    env_file = ""
    project = "a770-builder"
    files = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--env-file" and i + 1 < len(rest):
            env_file = rest[i + 1]
            i += 2
        elif a.startswith("--env-file="):
            env_file = a.split("=", 1)[1]
            i += 1
        elif a == "-p" and i + 1 < len(rest):
            project = rest[i + 1]
            i += 2
        elif a == "-f" and i + 1 < len(rest):
            files.append(rest[i + 1])
            i += 2
        else:
            break
    return env_file, project, files, rest[i:]

def match_cid(cid):
    for c in state["containers"]:
        if c["id"] == cid or c.get("name") == cid or (len(cid) >= 4 and c["id"].startswith(cid)):
            return c
    return None

if args[:2] == ["compose", "version"]:
    print("Docker Compose version v2.30.0")
    sys.exit(0)

if args[:2] == ["image", "inspect"]:
    print("sha256:" + "0" * 64)
    sys.exit(0)

if args and args[0] == "compose":
    env_file, project, files, tail = split_compose(args[1:])
    cmd = tail[0] if tail else ""
    ef_vals = parse_env_file(env_file)
    def eff(var):
        return os.environ.get(var, "") or ef_vals.get(var, "")

    snap = {{k: v for k, v in os.environ.items() if k.startswith("A770B_")}}
    with env_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"cmd": cmd, "files": files, "env": snap}}) + "\\n")

    if cmd in ("ps", "down"):
        for fp in files:
            p = Path(fp)
            if p.suffix in (".yml", ".yaml") and p.is_file():
                text = p.read_text(encoding="utf-8")
                for var in sorted(set(re.findall(r"\\$\\{{(A770B_[A-Z0-9_]+)\\}}", text))):
                    if not eff(var):
                        print(f"missing compose interpolation variable: {{var}} in {{fp}}", file=sys.stderr)
                        sys.exit(1)
        rgid, vgid = eff("A770B_RENDER_GID"), eff("A770B_VIDEO_GID")
        if not rgid or not vgid or rgid == vgid:
            print(f"invalid group_add GIDs: render={{rgid!r}} video={{vgid!r}}", file=sys.stderr)
            sys.exit(1)
        joined = ",".join(files)
        if cmd == "ps":
            show_all = "--all" in tail or "-a" in tail
            for c in state["containers"]:
                if c.get("project") != project:
                    continue
                if c.get("files") and files and c["files"] != joined:
                    continue
                if not show_all and not c.get("running"):
                    continue
                print(c["id"])
            sys.exit(0)
        if cmd == "down":
            kept = []
            for c in state["containers"]:
                same_proj = c.get("project") == project
                same_files = (not c.get("files")) or (not files) or (c["files"] == joined)
                if same_proj and same_files:
                    continue
                kept.append(c)
            state["containers"] = kept
            save()
            sys.exit(0)

    if cmd in ("up", "run"):
        for var in ("A770B_LLAMA_IMAGE", "A770B_VLLM_IMAGE", "A770B_SGLANG_IMAGE"):
            if os.environ.get(var) == "a770-builder/teardown-placeholder:unused":
                print(f"placeholder leaked to {{cmd}}: {{var}}", file=sys.stderr)
                sys.exit(1)
        if cmd == "up":
            lbls = {{
                "com.docker.compose.project": project,
                "com.docker.compose.service": "llama",
                "com.docker.compose.project.config_files": ",".join(files),
            }}
            for fp in files:
                try:
                    doc = json.loads(Path(fp).read_text(encoding="utf-8"))
                    ol = ((doc.get("services") or {{}}).get("llama") or {{}}).get("labels")
                    if isinstance(ol, dict):
                        lbls.update(ol)
                except Exception:
                    pass
            state["containers"].append({{
                "id": "started123",
                "name": f"{{project}}-llama-1",
                "project": project,
                "service": "llama",
                "files": ",".join(files),
                "running": True,
                "pid": 4242,
                "labels": lbls,
            }})
            save()
        sys.exit(0)

if args and args[0] == "ps":
    show_all = any(a == "--all" or (a.startswith("-") and not a.startswith("--") and "a" in a) for a in args[1:])
    no_trunc = "--no-trunc" in args[1:]
    want_labels = {{}}
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--filter" and i + 1 < len(args) and args[i + 1].startswith("label="):
            k, v = args[i + 1][len("label="):].split("=", 1)
            want_labels[k] = v
            i += 2
            continue
        i += 1
    for c in state["containers"]:
        if not show_all and not c.get("running"):
            continue
        clbls = c.get("labels") or {{}}
        if any(clbls.get(k) != v for k, v in want_labels.items()):
            continue
        print(c["id"] if no_trunc else c["id"][:12])
    sys.exit(0)

if args and args[0] == "inspect":
    fmt = ""
    if "-f" in args:
        idx = args.index("-f")
        if idx + 1 < len(args):
            fmt = args[idx + 1]
    cid = args[-1]
    c = match_cid(cid)
    if c is None:
        print(f"Error: No such object: {{cid}}", file=sys.stderr)
        sys.exit(1)
    lbl_m = re.search(r'index \\.Config\\.Labels "([^"]+)"', fmt)
    if lbl_m:
        print((c.get("labels") or {{}}).get(lbl_m.group(1), ""))
    elif "{{{{.Id}}}}" in fmt:
        print(c["id"])
    elif "{{{{.Name}}}}" in fmt:
        print("/" + c.get("name", "a770-builder-llama-1"))
    elif "{{{{.State.Running}}}}" in fmt:
        print("true" if c.get("running") else "false")
    elif "{{{{.State.Pid}}}}" in fmt:
        print(str(c.get("pid", "0")) if c.get("running") else "0")
    else:
        print("")
    sys.exit(0)

if args and args[0] == "logs":
    print("mock container log")
    sys.exit(0)

sys.exit(0)
'''
    docker_bin = bin_dir / "docker"
    docker_bin.write_text(script, encoding="utf-8")
    docker_bin.chmod(docker_bin.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    _make_bin(bin_dir, "curl", 'echo \'{"ok": true}\'; exit 0')
    _make_bin(bin_dir, "pgrep", 'printf "%s\\n" ${FAKE_PGREP:-}')
    _make_bin(bin_dir, "nvtop", 'echo \'[{"device_name": "Intel Arc DG2", "mem_total": 17179869184, "mem_used": 0, "mem_free": 17179869184}]\'')
    return bin_dir, log_path, env_log


def test_compose_interp_exec_fallbacks_never_leak_to_parent_or_up_or_bench(tmp_path: Path) -> None:
    bin_dir, _, env_log = _make_strict_interp_docker(tmp_path, [])
    env_file = tmp_path / "vulkan.env"
    # Last line clears A770B_LLAMA_IMAGE with empty quotes; GIDs stay populated.
    env_file.write_bytes(
        b'A770B_LLAMA_IMAGE=old-ignored\n'
        b'A770B_LLAMA_IMAGE=""\n'
        b'A770B_RENDER_GID="105"\n'
        b"A770B_VIDEO_GID='39'\n"
    )
    unset_vars = (
        "A770B_LLAMA_IMAGE",
        "A770B_VLLM_IMAGE",
        "A770B_SGLANG_IMAGE",
        "A770B_BY_PATH_DIR",
        "A770B_SGLANG_MODEL_DIR",
        "A770B_RENDER_GID",
        "A770B_VIDEO_GID",
    )
    env = _clean_compose_env(
        tmp_path,
        bin_dir,
        unset_vars=unset_vars,
        A770B_COMPOSE_ENV_FILE=str(env_file),
    )

    # 1. Parent shell env must remain untouched after compose_interp_exec.
    probe_script = (
        '. harness/env.sh; . harness/guard.sh; '
        'compose_interp_exec --env-file "$1" -p a770-builder -f "$2" ps -q >/dev/null; '
        'python3 -c \'import json, os, sys; print(json.dumps({k: os.environ.get(k) for k in sys.argv[1:]}))\' '
        + " ".join(unset_vars)
    )
    res_parent = subprocess.run(
        ["bash", "-c", probe_script, "_", str(env_file), str(ENVELOPE)],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_parent.returncode == 0, res_parent.stdout + res_parent.stderr
    parent_vals = json.loads(res_parent.stdout)
    assert all(parent_vals[k] is None for k in unset_vars), parent_vals

    records = [json.loads(ln) for ln in env_log.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1 and records[0]["cmd"] == "ps"
    ps_env = records[0]["env"]
    assert ps_env["A770B_LLAMA_IMAGE"] == "a770-builder/teardown-placeholder:unused"
    assert ps_env["A770B_BY_PATH_DIR"] == "."
    assert ps_env["A770B_SGLANG_MODEL_DIR"] == "."
    # Explicit env-file values for GIDs are preserved (not overwritten by placeholders).
    assert "A770B_RENDER_GID" not in ps_env and "A770B_VIDEO_GID" not in ps_env

    # 1b. CRLF env-file lines still strip \r in _compose_envfile_has_val.
    crlf_env_file = tmp_path / "vulkan-crlf.env"
    crlf_env_file.write_bytes(
        b'A770B_LLAMA_IMAGE=old-ignored\r\n'
        b'A770B_LLAMA_IMAGE=""\r\n'
        b'A770B_RENDER_GID="105"\r\n'
        b"A770B_VIDEO_GID='39'\r\n"
    )
    env_log.write_text("", encoding="utf-8")
    res_crlf = subprocess.run(
        ["bash", "-c", probe_script, "_", str(crlf_env_file), str(ENVELOPE)],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_crlf.returncode == 0, res_crlf.stdout + res_crlf.stderr
    crlf_parent_vals = json.loads(res_crlf.stdout)
    assert all(crlf_parent_vals[k] is None for k in unset_vars), crlf_parent_vals

    crlf_records = [json.loads(ln) for ln in env_log.read_text(encoding="utf-8").splitlines()]
    assert len(crlf_records) == 1 and crlf_records[0]["cmd"] == "ps"
    crlf_ps_env = crlf_records[0]["env"]
    assert crlf_ps_env["A770B_LLAMA_IMAGE"] == "a770-builder/teardown-placeholder:unused"
    assert crlf_ps_env["A770B_BY_PATH_DIR"] == "."
    assert crlf_ps_env["A770B_SGLANG_MODEL_DIR"] == "."
    assert "A770B_RENDER_GID" not in crlf_ps_env and "A770B_VIDEO_GID" not in crlf_ps_env

    # 2. _trust_gate refuses unset image without receiving any placeholder.
    gate_res = _run(env, "gate")
    assert gate_res.returncode == 2
    assert "teardown-placeholder" not in (gate_res.stdout + gate_res.stderr)

    # 3. Real start (pre-start down -> _trust_gate -> up) and bench (run) never inherit fallbacks.
    env_log.write_text("", encoding="utf-8")
    real_env = _clean_compose_env(
        tmp_path,
        bin_dir,
        unset_vars=("A770B_VLLM_IMAGE", "A770B_SGLANG_IMAGE", "A770B_BY_PATH_DIR", "A770B_SGLANG_MODEL_DIR"),
        A770B_COMPOSE_ENV_FILE=str(env_file),
        A770B_LLAMA_IMAGE="ghcr.io/ggml-org/llama.cpp:full-vulkan",
        A770B_DRM_CARD="/dev/dri/card0",
        A770B_DRM_RENDER="/dev/dri/renderD128",
        A770B_RENDER_GID="105",
        A770B_VIDEO_GID="39",
    )
    start_res = _run(real_env, "start", GGUF, "8192")
    assert start_res.returncode == 0, start_res.stdout + start_res.stderr
    bench_res = _run(real_env, "bench", "--", "-m", "/models/x.gguf")
    assert bench_res.returncode == 0, bench_res.stdout + bench_res.stderr

    run_records = [json.loads(ln) for ln in env_log.read_text(encoding="utf-8").splitlines()]
    down_rec = next(r for r in run_records if r["cmd"] == "down")
    up_rec = next(r for r in run_records if r["cmd"] == "up")
    bench_rec = next(r for r in run_records if r["cmd"] == "run")
    assert down_rec["env"]["A770B_BY_PATH_DIR"] == "."
    for rec in (up_rec, bench_rec):
        for leaked in ("A770B_VLLM_IMAGE", "A770B_SGLANG_IMAGE", "A770B_BY_PATH_DIR", "A770B_SGLANG_MODEL_DIR"):
            assert leaked not in rec["env"], (rec["cmd"], leaked, rec["env"])
        assert rec["env"]["A770B_LLAMA_IMAGE"] != "a770-builder/teardown-placeholder:unused"


def test_stop_and_status_succeed_across_envelopes_with_unset_vars(tmp_path: Path) -> None:
    cases = [
        ("vulkan", ENVELOPE, ("A770B_LLAMA_IMAGE", "A770B_RENDER_GID", "A770B_VIDEO_GID", "A770B_DRM_CARD", "A770B_DRM_RENDER", "A770B_VK_DEVICE_SELECT")),
        ("vllm", VLLM_ENVELOPE, ("A770B_VLLM_IMAGE", "A770B_BY_PATH_DIR", "A770B_RENDER_GID", "A770B_VIDEO_GID", "A770B_DRM_CARD", "A770B_DRM_RENDER")),
        (
            "sglang",
            SGLANG_YAML,
            (
                "A770B_SGLANG_IMAGE",
                "A770B_SGLANG_MODEL_DIR",
                "A770B_SGLANG_MODEL_NAME",
                "A770B_SGLANG_CARD_NODE",
                "A770B_SGLANG_RENDER_NODE",
                "A770B_SGLANG_PACK",
                "A770B_SGLANG_PLUGIN",
                "A770B_SGLANG_NVTIER",
                "A770B_SGLANG_MOE_PY",
                "A770B_SGLANG_MOE_SO",
                "A770B_SGLANG_QSA_SO",
                "A770B_SGLANG_HC",
                "A770B_SGLANG_N107QSA",
                "A770B_SGLANG_QSA_BASE",
                "A770B_SGLANG_QSA_OVERLAY",
                "A770B_SGLANG_TCACHE",
                "A770B_RENDER_GID",
                "A770B_VIDEO_GID",
                "A770B_DRM_CARD",
                "A770B_DRM_RENDER",
            ),
        ),
    ]
    for backend, yaml_path, unset_vars in cases:
        slot = tmp_path / backend
        slot.mkdir()
        cid = f"cid-{backend}-running"
        bin_dir, _, _ = _make_strict_interp_docker(
            slot,
            [
                {
                    "id": cid,
                    "name": "a770-builder-llama-1",
                    "project": "a770-builder",
                    "service": "llama",
                    "files": str(yaml_path),
                    "running": True,
                    "pid": 4242,
                    "labels": {
                        "com.docker.compose.project": "a770-builder",
                        "com.docker.compose.service": "llama",
                        "com.docker.compose.project.config_files": str(yaml_path),
                    },
                }
            ],
        )
        env = _clean_compose_env(
            slot,
            bin_dir,
            unset_vars=unset_vars,
            A770B_SERVED_BACKEND=backend,
            A770B_COMPOSE_FILE=str(yaml_path),
            A770B_COMPOSE_ENV_FILE=str(slot / f"missing-{backend}.env"),
        )
        status_before = _run(env, "status")
        assert status_before.returncode == 0, (backend, status_before.stdout, status_before.stderr)
        assert f"running container {cid}" in status_before.stdout, (backend, status_before.stdout)

        stop_res = _run(env, "stop")
        assert stop_res.returncode == 0, (backend, stop_res.stdout, stop_res.stderr)
        assert "stopped (compose project a770-builder)" in stop_res.stdout

        status_after = _run(env, "status")
        assert status_after.returncode == 0
        assert "not running" in status_after.stdout


def test_cross_backend_start_takes_down_other_worktree_with_other_image_unset(tmp_path: Path) -> None:
    other_wt = tmp_path / "other-worktree"
    other_wt.mkdir()
    other_vllm_yaml = other_wt / "vllm.yaml"
    shutil.copy2(VLLM_ENVELOPE, other_vllm_yaml)

    bin_dir, docker_log, env_log = _make_strict_interp_docker(
        tmp_path,
        [
            {
                "id": "other-vllm-cid",
                "name": "a770-builder-llama-other",
                "project": "a770-builder",
                "service": "llama",
                "files": str(other_vllm_yaml),
                "running": True,
                "pid": 5151,
                "labels": {
                    "com.docker.compose.project": "a770-builder",
                    "com.docker.compose.service": "llama",
                    "com.docker.compose.project.config_files": str(other_vllm_yaml),
                },
            }
        ],
    )
    env = _clean_compose_env(
        tmp_path,
        bin_dir,
        unset_vars=("A770B_VLLM_IMAGE", "A770B_BY_PATH_DIR"),
        A770B_SERVED_BACKEND="vulkan",
        A770B_COMPOSE_FILE=str(ENVELOPE),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "missing.env"),
        A770B_LLAMA_IMAGE="ghcr.io/ggml-org/llama.cpp:full-vulkan",
        A770B_DRM_CARD="/dev/dri/card0",
        A770B_DRM_RENDER="/dev/dri/renderD128",
        A770B_RENDER_GID="105",
        A770B_VIDEO_GID="39",
    )

    res = _run(env, "start", GGUF, "8192")
    assert res.returncode == 0, res.stdout + res.stderr

    calls = docker_log.read_text(encoding="utf-8").splitlines()
    other_downs = [i for i, ln in enumerate(calls) if str(other_vllm_yaml) in ln and " down" in f" {ln} "]
    ups = [i for i, ln in enumerate(calls) if " up " in f" {ln} "]
    assert other_downs and ups and other_downs[0] < ups[0], calls

    records = [json.loads(ln) for ln in env_log.read_text(encoding="utf-8").splitlines()]
    other_down_rec = next(r for r in records if r["cmd"] == "down" and str(other_vllm_yaml) in r["files"])
    assert other_down_rec["env"]["A770B_VLLM_IMAGE"] == "a770-builder/teardown-placeholder:unused"
    assert other_down_rec["env"]["A770B_BY_PATH_DIR"] == "."
    up_rec = next(r for r in records if r["cmd"] == "up")
    assert "A770B_VLLM_IMAGE" not in up_rec["env"]
    assert "A770B_BY_PATH_DIR" not in up_rec["env"]
    assert up_rec["env"]["A770B_LLAMA_IMAGE"] != "a770-builder/teardown-placeholder:unused"
