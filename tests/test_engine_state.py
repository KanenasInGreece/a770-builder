#!/usr/bin/env python3
"""Tests for config/engines.json, harness/engine_state.py, and wired consumers."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
sys.path.insert(0, str(ROOT / "tests"))

import engine_state  # noqa: E402
from test_qualify_run import STUB as QUALIFY_STUB, _make_bin as _make_qualify_bin  # noqa: E402

ENGINE_STATE_PY = ROOT / "harness" / "engine_state.py"
SERVE_COMPOSE_SH = ROOT / "harness" / "serve_compose.sh"
LOCAL_BUILD_SH = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
QUALIFY_SH = ROOT / "harness" / "qualify.sh"

DIGEST_A = "sha256:" + ("a" * 64)
DIGEST_B = "sha256:" + ("b" * 64)
DIGEST_C = "sha256:" + ("c" * 64)
DIGEST_D = "sha256:" + ("d" * 64)


def _clean_base_env(tmp_path: Path, bin_dir: Path) -> dict[str, str]:
    """Return a hermetic env stripped of host A770B_* and runtime variables."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            ("A770B_", "DOCKER_", "CONTAINER", "PODMAN_", "NOVICT", "XDG_")
        )
    }
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    home.mkdir(exist_ok=True)
    xdg.mkdir(exist_ok=True)
    env.update(
        {
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(xdg),
            "A770B_PROJECT": str(ROOT),
            "A770B_DATA": str(tmp_path / "data"),
            "A770B_REFUSE": "/nonexistent",
            "A770B_ALLOW_NO_NVTOP": "1",
        }
    )
    return env


def _write_fake_bin(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_fake_docker(tmp_path: Path) -> tuple[Path, Path]:
    """Create a fake docker CLI that supports image inspect, run, ps, inspect, and compose."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log_path = tmp_path / "docker.log"
    state_path = tmp_path / "docker.state.json"
    state_path.write_text(json.dumps({"containers": []}), encoding="utf-8")
    docker_py = f'''#!/usr/bin/env python3
import json, os, re, sys, uuid
from pathlib import Path

args = sys.argv[1:]
log_path = Path({str(log_path)!r})
state_path = Path({str(state_path)!r})
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
    for var in ("A770B_LLAMA_IMAGE", "A770B_VLLM_IMAGE", "A770B_SGLANG_IMAGE"):
        if os.environ.get(var):
            fh.write(f"ENV {{var}}={{os.environ[var]}}\\n")

state = json.loads(state_path.read_text(encoding="utf-8"))

def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")

def all_containers():
    containers = state.get("containers") or []
    if containers:
        return containers
    env_cid = os.environ.get("FAKE_RUNNING_CID", "")
    if env_cid:
        labels = {{
            "com.docker.compose.project": "a770-builder",
            "com.docker.compose.service": "llama",
        }}
        if os.environ.get("A770B_COMPOSE_FILE"):
            labels["com.docker.compose.project.config_files"] = os.environ["A770B_COMPOSE_FILE"]
        return [{{
            "id": env_cid,
            "name": "a770-builder-llama-1",
            "project": "a770-builder",
            "service": "llama",
            "running": True,
            "pid": os.environ.get("FAKE_RUNNING_PID", str(os.getpid())),
            "image": os.environ.get("FAKE_RUNNING_IMAGE", {DIGEST_A!r}),
            "labels": labels,
        }}]
    return []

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

def parse_ps_opts(opts):
    show_all = any(a == "--all" or (a.startswith("-") and not a.startswith("--") and "a" in a) for a in opts)
    no_trunc = "--no-trunc" in opts
    want_labels = {{}}
    want_id = None
    positional = []
    i = 0
    while i < len(opts):
        a = opts[i]
        if a == "--filter" and i + 1 < len(opts):
            flt = opts[i + 1]
            if flt.startswith("label="):
                expr = flt[len("label="):]
                if "=" in expr:
                    k, v = expr.split("=", 1)
                    want_labels[k] = v
                else:
                    want_labels[expr] = None
            elif flt.startswith("id="):
                want_id = flt[len("id="):]
            i += 2
            continue
        if a.startswith("--filter="):
            flt = a[len("--filter="):]
            if flt.startswith("label="):
                expr = flt[len("label="):]
                if "=" in expr:
                    k, v = expr.split("=", 1)
                    want_labels[k] = v
                else:
                    want_labels[expr] = None
            elif flt.startswith("id="):
                want_id = flt[len("id="):]
        elif not a.startswith("-"):
            positional.append(a)
        i += 1
    return show_all, no_trunc, want_labels, want_id, positional

def match_filters(c, show_all, want_labels, want_id):
    if not show_all and not c.get("running"):
        return False
    clbls = c.get("labels") or {{}}
    for k, v in want_labels.items():
        if k not in clbls or (v is not None and clbls.get(k) != v):
            return False
    if want_id is not None and not (c["id"] == want_id or c["id"].startswith(want_id)):
        return False
    return True

def match_cid(cid):
    for c in all_containers():
        if c["id"] == cid or c.get("name") == cid or (len(cid) >= 4 and c["id"].startswith(cid)):
            return c
    return None

if args[:2] == ["compose", "version"]:
    print("Docker Compose version v2.30.0")
    sys.exit(0)

if args and args[0] == "compose":
    project, files, tail = split_compose(args[1:])
    cmd = tail[0] if tail else ""
    if cmd == "down":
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
        img = (
            os.environ.get("FAKE_RUNNING_IMAGE")
            or os.environ.get("A770B_LLAMA_IMAGE")
            or os.environ.get("A770B_VLLM_IMAGE")
            or os.environ.get("A770B_SGLANG_IMAGE")
            or {DIGEST_A!r}
        )
        cid = uuid.uuid4().hex + uuid.uuid4().hex
        state["containers"] = [c for c in state["containers"] if c.get("project") != project]
        state["containers"].append({{
            "id": cid,
            "name": f"{{project}}-llama-1",
            "project": project,
            "service": "llama",
            "running": True,
            "pid": os.environ.get("FAKE_RUNNING_PID", str(os.getpid())),
            "image": img,
            "labels": lbls,
        }})
        save()
        sys.exit(0)
    if cmd == "ps":
        show_all, _, want_labels, want_id, services = parse_ps_opts(tail[1:])
        for c in all_containers():
            if c.get("project") != project:
                continue
            if services and c.get("service") not in services:
                continue
            if not match_filters(c, show_all, want_labels, want_id):
                continue
            print(c["id"])
        sys.exit(0)
    sys.exit(0)

if args[:2] == ["image", "inspect"]:
    fmt = ""
    if "-f" in args:
        idx = args.index("-f")
        if idx + 1 < len(args):
            fmt = args[idx + 1]
    target = args[-1]
    if "RepoDigests" in fmt:
        print("")
    elif target.startswith("sha256:"):
        print(target)
    else:
        print(os.environ.get("FAKE_IMAGE_ID", {DIGEST_A!r}))
    sys.exit(0)

if args and args[0] == "ps":
    show_all, no_trunc, want_labels, want_id, _ = parse_ps_opts(args[1:])
    for c in all_containers():
        if not match_filters(c, show_all, want_labels, want_id):
            continue
        print(c["id"] if no_trunc else c["id"][:12])
    sys.exit(0)

if args and args[0] == "inspect":
    fmt = ""
    if "-f" in args:
        idx = args.index("-f")
        if idx + 1 < len(args):
            fmt = args[idx + 1]
    elif "--format" in args:
        idx = args.index("--format")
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

if args and args[0] == "stop":
    cid = args[-1]
    c = match_cid(cid)
    if c is None:
        sys.exit(1)
    c["running"] = False
    c["pid"] = "0"
    if c in state["containers"]:
        save()
    sys.exit(0)

if args and args[0] == "rm":
    cid = args[-1]
    before = len(state["containers"])
    state["containers"] = [c for c in state["containers"] if not (c["id"] == cid or c["id"].startswith(cid))]
    if len(state["containers"]) < before:
        save()
    sys.exit(0)

sys.exit(0)
'''
    docker_bin = bin_dir / "docker"
    docker_bin.write_text(docker_py, encoding="utf-8")
    docker_bin.chmod(docker_bin.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    _write_fake_bin(bin_dir, "curl", 'echo \'{"ok": true}\'; exit 0')
    _write_fake_bin(bin_dir, "pgrep", "exit 0")
    _write_fake_bin(
        bin_dir,
        "uv",
        'if [ "${1:-}" = "--version" ]; then echo "uv 0.13.4"; fi; exit 0',
    )
    _write_fake_bin(
        bin_dir,
        "opencode",
        'if [ "${1:-}" = "--version" ]; then echo "1.19.6"; fi; exit 0',
    )
    _write_fake_bin(bin_dir, "bwrap", "exit 0")
    _write_fake_bin(bin_dir, "socat", "exit 0")
    _write_fake_bin(
        bin_dir,
        "nvtop",
        'echo \'[{"device_name": "Intel Arc DG2", "mem_total": 17179869184, "mem_used": 0, "mem_free": 17179869184}]\'',
    )
    return bin_dir, log_path


def _sample_registry_file(tmp_path: Path, gguf_name: str = "sample.gguf") -> Path:
    base = json.loads(
        (ROOT / "config" / "registry" / "a770.display.json").read_text(encoding="utf-8")
    )
    row = dict(base["profiles"]["qwen35-9b-q4km-vulkan"])
    row["model"] = gguf_name
    reg = {
        "schema": 1,
        "card": "a770",
        "mode": "display",
        "profiles": {"sample-vulkan": row},
    }
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(reg), encoding="utf-8")
    return path


def test_engines_catalog_validates_and_pins_all_six_recipes():
    res = subprocess.run(
        [sys.executable, str(ENGINE_STATE_PY), "check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    doc = engine_state.load_engines()
    assert doc["schema"] == 1
    recipes = doc["recipes"]
    expected = {
        "llama-vulkan": ("llama.cpp", "vulkan", "latest", "A770B_LLAMA_IMAGE"),
        "llama-sycl": ("llama.cpp", "sycl", "latest", "A770B_LLAMA_IMAGE"),
        "vllm": ("vllm", "vllm", "tested", "A770B_VLLM_IMAGE"),
        "vllm-exl3": ("vllm", "vllm", "tested", "A770B_VLLM_IMAGE"),
        "sglang": ("sglang", "sglang", "tested", "A770B_SGLANG_IMAGE"),
        "strata": ("strata", "strata", "tested", None),
    }
    assert set(recipes) == set(expected)
    for name, (eng, be, ch, ivar) in expected.items():
        rec = recipes[name]
        assert rec["engine"] == eng
        assert rec["backend"] == be
        assert rec["default_channel"] == ch
        assert rec["bring_your_own"] is True
        assert rec["image_var"] == ivar

    strata = recipes["strata"]
    assert strata["pinned"] is True
    assert strata["upstream"]["version"] == "v0.2.23"
    assert strata["upstream"]["commit"] == "4560d03793482ef367294cfbd86a4df8d5679e72"


def test_update_lock_atomic_permissions_backups_symlinks_and_flock_timeout(tmp_path):
    recipes = engine_state.known_recipes()
    data_dir = tmp_path / "data"

    first = engine_state.update_lock(
        data_dir,
        lambda doc: {
            **doc,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b1",
                    "builds": {
                        "b1": {
                            "channel": "latest",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_A,
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )
    lock_path = data_dir / "engines.lock.json"
    bak_path = data_dir / "engines.lock.json.bak"
    assert (lock_path.stat().st_mode & 0o777) == 0o600
    assert (bak_path.stat().st_mode & 0o777) == 0o600
    assert json.loads(bak_path.read_text(encoding="utf-8")) == first

    second = engine_state.update_lock(
        data_dir,
        lambda doc: {
            **doc,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b2",
                    "builds": {
                        **doc["recipes"]["llama-vulkan"]["builds"],
                        "b2": {
                            "channel": "tested",
                            "built_at": "2026-12-01T01:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_B,
                        },
                    },
                }
            },
        },
        recipes=recipes,
    )
    assert second["recipes"]["llama-vulkan"]["active_build"] == "b2"
    assert set(second["recipes"]["llama-vulkan"]["builds"]) == {"b1", "b2"}
    assert json.loads(bak_path.read_text(encoding="utf-8")) == first

    # Contention test: hold engines.lock.flock in a child process and expect timeout.
    flock_path = data_dir / "engines.lock.flock"
    ready_evt = threading.Event()
    release_evt = threading.Event()
    holder_err: list[BaseException] = []

    def _hold() -> None:
        import fcntl

        try:
            fd = os.open(str(flock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                ready_evt.set()
                release_evt.wait(timeout=5.0)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
        except BaseException as exc:
            holder_err.append(exc)
            ready_evt.set()

    t = threading.Thread(target=_hold, daemon=True)
    t.start()
    assert ready_evt.wait(timeout=2.0)
    assert not holder_err
    try:
        with pytest.raises(engine_state.EngineLockTimeoutError):
            engine_state.update_lock(
                data_dir,
                lambda doc: doc,
                timeout_s=0.1,
                recipes=recipes,
            )
    finally:
        release_evt.set()
        t.join(timeout=2.0)

    # Symlink refusals across data dir, flock, lock, and backup.
    real_dir = tmp_path / "real-data"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym-data"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(engine_state.EngineLockError):
        engine_state.update_lock(sym_dir, lambda doc: doc)

    for target_name in ("engines.lock.flock", "engines.lock.json", "engines.lock.json.bak"):
        d = tmp_path / f"sym-{target_name}"
        d.mkdir()
        decoy = tmp_path / f"decoy-{target_name}"
        decoy.write_text("{}", encoding="utf-8")
        (d / target_name).symlink_to(decoy)
        with pytest.raises(engine_state.EngineLockError):
            engine_state.update_lock(d, lambda doc: doc)


def test_read_lock_absent_is_readonly_and_corrupt_names_recovery_commands(tmp_path):
    recipes = engine_state.known_recipes()
    missing_dir = tmp_path / "never-created"
    assert engine_state.read_lock(missing_dir, recipes=recipes) is None
    assert not missing_dir.exists()

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    lock_path = bad_dir / "engines.lock.json"
    bak_path = bad_dir / "engines.lock.json.bak"

    bad_payloads = [
        "{truncated",
        json.dumps({"schema": 2, "recipes": {}}),
        json.dumps(
            {
                "schema": 1,
                "recipes": {"unknown-recipe": {"active_build": None, "builds": {}}},
            }
        ),
        json.dumps(
            {
                "schema": 1,
                "recipes": {
                    "llama-vulkan": {"active_build": "missing-build", "builds": {}}
                },
            }
        ),
    ]
    for payload in bad_payloads:
        lock_path.write_text(payload, encoding="utf-8")
        with pytest.raises(engine_state.EngineLockError) as exc_info:
            engine_state.read_lock(bad_dir, recipes=recipes, recipe_hint="llama-vulkan")
        msg = str(exc_info.value)
        assert f"cp {bak_path} {lock_path}" in msg
        assert "local-build.sh engine build llama-vulkan" in msg


def test_resolve_image_precedence_and_legacy_vllm_isolation(tmp_path):
    recipes = engine_state.known_recipes()
    data_dir = tmp_path / "data"
    env_file = tmp_path / "vllm.env"
    env_file.write_text('A770B_VLLM_IMAGE="example.invalid/vllm:legacy"\n', encoding="utf-8")
    llama_env_file = tmp_path / "llama.env"
    llama_env_file.write_text(
        "A770B_LLAMA_IMAGE='example.invalid/llama:legacy'\n", encoding="utf-8"
    )

    # 1. Corrupt lock is bypassed when env sets the variable (R8), with notice.
    data_dir.mkdir()
    (data_dir / "engines.lock.json").write_text("{broken", encoding="utf-8")
    res_env = engine_state.resolve_image(
        "vulkan",
        data_dir=data_dir,
        compose_env_file=llama_env_file,
        env={"A770B_LLAMA_IMAGE": "example.invalid/llama:env"},
    )
    assert res_env["source"] == "env"
    assert res_env["image"] == "example.invalid/llama:env"
    assert "bypassing engine state" in res_env["notice"]

    # 2. Outer propagation skips duplicate notice.
    res_prop = engine_state.resolve_image(
        "vulkan",
        data_dir=data_dir,
        compose_env_file=llama_env_file,
        env={
            "A770B_LLAMA_IMAGE": "example.invalid/llama:env",
            "A770B_IMAGE_SOURCE": "env",
            "A770B_IMAGE_SOURCE_VAR": "A770B_LLAMA_IMAGE",
        },
    )
    assert res_prop["source"] == "env"
    assert res_prop["image"] == "example.invalid/llama:env"
    assert res_prop["notice"] == ""

    # 3. Populate valid lock for vllm and vllm-exl3.
    (data_dir / "engines.lock.json").unlink()
    engine_state.update_lock(
        data_dir,
        lambda doc: {
            **doc,
            "recipes": {
                "vllm": {
                    "active_build": "b1",
                    "builds": {
                        "b1": {
                            "channel": "tested",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_A,
                        }
                    },
                },
                "vllm-exl3": {
                    "active_build": "b2",
                    "builds": {
                        "b2": {
                            "channel": "tested",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_B,
                        }
                    },
                },
            },
        },
        recipes=recipes,
    )

    # Stock vllm (no row_vllm_image, no row_recipe) -> lock beats legacy.
    res_lock = engine_state.resolve_image(
        "vllm",
        data_dir=data_dir,
        compose_env_file=env_file,
        env={},
    )
    assert res_lock["source"] == "lock"
    assert res_lock["image"] == DIGEST_A
    assert res_lock["recipe"] == "vllm"

    # Legacy vllm_image row WITHOUT engine_tested.recipe must NOT inherit stock vllm lock!
    res_legacy_row = engine_state.resolve_image(
        "vllm",
        data_dir=data_dir,
        compose_env_file=env_file,
        row_recipe="",
        row_vllm_image="example.invalid/vllm:row-pinned",
        env={},
    )
    assert res_legacy_row["source"] == "row"
    assert res_legacy_row["image"] == "example.invalid/vllm:row-pinned"
    assert res_legacy_row["recipe"] == ""

    # vllm row WITH engine_tested.recipe ("vllm-exl3"): uses lock when installed...
    res_recipe_lock = engine_state.resolve_image(
        "vllm",
        data_dir=data_dir,
        compose_env_file=env_file,
        row_recipe="vllm-exl3",
        row_vllm_image="example.invalid/vllm:exl3-row",
        env={},
    )
    assert res_recipe_lock["source"] == "lock"
    assert res_recipe_lock["image"] == DIGEST_B
    assert res_recipe_lock["recipe"] == "vllm-exl3"

    # ...else row when recipe is not installed in lock...
    res_recipe_row = engine_state.resolve_image(
        "vllm",
        data_dir=tmp_path / "empty-data",
        compose_env_file=env_file,
        row_recipe="vllm-exl3",
        row_vllm_image="example.invalid/vllm:exl3-row",
        env={},
    )
    assert res_recipe_row["source"] == "row"
    assert res_recipe_row["image"] == "example.invalid/vllm:exl3-row"

    # ...else legacy with notice naming local-build.sh engine build <recipe>.
    res_legacy_only = engine_state.resolve_image(
        "vllm",
        data_dir=tmp_path / "empty-data",
        compose_env_file=env_file,
        row_recipe="vllm-exl3",
        row_vllm_image="",
        env={},
    )
    assert res_legacy_only["source"] == "legacy"
    assert res_legacy_only["image"] == "example.invalid/vllm:legacy"
    assert "local-build.sh engine build vllm-exl3" in res_legacy_only["notice"]

    # Unset everywhere -> "".
    res_unset = engine_state.resolve_image(
        "vulkan",
        data_dir=tmp_path / "empty-data",
        compose_env_file=tmp_path / "missing.env",
        env={},
    )
    assert res_unset["image"] == ""
    assert res_unset["source"] == ""


def test_serve_compose_gate_and_start_use_lock_and_fail_closed_on_corrupt(tmp_path):
    bin_dir, docker_log = _make_fake_docker(tmp_path)
    models = tmp_path / "models"
    models.mkdir()
    (models / "sample.gguf").write_text("gguf\n", encoding="utf-8")
    env = _clean_base_env(tmp_path, bin_dir)
    env.update(
        {
            "A770B_SERVE": "compose",
            "A770B_CARD_MODE": "inference",
            "A770B_MODELS": str(models),
            "A770B_GPU_MATCH": "DG2",
            "A770B_VRAM_CAP_GIB": "15.3",
            "A770B_MIN_AVAIL_MB": "1",
            "A770B_API_KEY_FILE": str(tmp_path / "api.key"),
            "A770B_COMPOSE_FILE": str(ROOT / "compose" / "a770-vulkan.yaml"),
            "A770B_COMPOSE_ENV_FILE": str(tmp_path / "missing-vulkan.env"),
            "A770B_SERVED_BACKEND": "vulkan",
            "A770B_DRM_CARD": "/dev/dri/card0",
            "A770B_DRM_RENDER": "/dev/dri/renderD128",
            "A770B_RENDER_GID": "105",
            "A770B_VIDEO_GID": "39",
            "A770B_DOCKER": "docker",
            "A770B_HOST": "127.0.0.1",
            "A770B_PORT": "9",
            "A770B_PROFILES_FILE": "",
        }
    )

    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        env["A770B_DATA"],
        lambda doc: {
            **doc,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b1",
                    "builds": {
                        "b1": {
                            "channel": "latest",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_C,
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )

    gate_ok = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "gate"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert gate_ok.returncode == 0, gate_ok.stderr
    assert gate_ok.stdout.strip() == DIGEST_C

    start_ok = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "start", "sample.gguf", "8192"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert start_ok.returncode == 0, start_ok.stdout + start_ok.stderr
    assert f"ENV A770B_LLAMA_IMAGE={DIGEST_C}" in docker_log.read_text(encoding="utf-8")

    # Corrupt engines.lock.json fails closed for both gate and start.
    (Path(env["A770B_DATA"]) / "engines.lock.json").write_text("{corrupt", encoding="utf-8")
    for cmd in (["gate"], ["start", "sample.gguf", "8192"]):
        bad = subprocess.run(
            ["bash", str(SERVE_COMPOSE_SH), *cmd],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad.returncode == 2
        assert "engines.lock.json" in bad.stderr
        assert "local-build.sh engine build llama-vulkan" in bad.stderr


def test_local_build_doctor_and_serve_image_matching_via_lock(tmp_path):
    bin_dir, _ = _make_fake_docker(tmp_path)
    models = tmp_path / "models"
    models.mkdir()
    (models / "sample.gguf").write_text("gguf\n", encoding="utf-8")
    seat = tmp_path / "seat"
    (seat / ".git").mkdir(parents=True)
    uv_cache = tmp_path / "uv-cache"
    uv_cache.mkdir()
    reg_file = _sample_registry_file(tmp_path)

    env = _clean_base_env(tmp_path, bin_dir)
    env.update(
        {
            "A770B_CARD": "a770",
            "A770B_CARD_MODE": "display",
            "A770B_SERVE": "compose",
            "A770B_MODELS": str(models),
            "A770B_SEAT": str(seat),
            "A770B_UV_CACHE": str(uv_cache),
            "A770B_PROFILES_FILE": str(reg_file),
            "A770B_API_KEY_FILE": str(tmp_path / "api.key"),
            "A770B_COMPOSE_FILE": str(ROOT / "compose" / "a770-vulkan.yaml"),
            "A770B_COMPOSE_ENV_FILE": str(tmp_path / "missing-vulkan.env"),
            "A770B_DRM_CARD": "/dev/dri/card0",
            "A770B_DRM_RENDER": "/dev/dri/renderD128",
            "A770B_RENDER_GID": "105",
            "A770B_VIDEO_GID": "39",
            "A770B_VK_DEVICE_SELECT": "8086:56a0!",
            "A770B_GPU_MATCH": "DG2",
            "A770B_VRAM_CAP_GIB": "13.0",
            "A770B_DOCKER": "docker",
            "A770B_HOST": "127.0.0.1",
            "A770B_PORT": "9",
        }
    )

    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        env["A770B_DATA"],
        lambda doc: {
            **doc,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b1",
                    "builds": {
                        "b1": {
                            "channel": "latest",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_C,
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )

    doc_ok = subprocess.run(
        ["bash", str(LOCAL_BUILD_SH), "doctor"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert doc_ok.returncode == 0, doc_ok.stdout + doc_ok.stderr
    assert "ok   doctor: all checks passed" in doc_ok.stdout
    assert "WARN image:" not in doc_ok.stdout + doc_ok.stderr

    # _running_image_matches + serve reuse resolve from engines.lock.json without mutating parent shell.
    logs_dir = Path(env["A770B_DATA"]) / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    (logs_dir / "llamacpp-a770.pid").write_text(f"{pid}\n", encoding="utf-8")
    (logs_dir / "live-backend.json").write_text(
        json.dumps(
            {
                "card": "a770",
                "backend": "vulkan",
                "mode": "display",
                "model": "sample.gguf",
                "profile": "sample-vulkan",
                "pid": pid,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    serve_env = dict(
        env,
        FAKE_RUNNING_CID="c" * 64,
        FAKE_RUNNING_IMAGE=DIGEST_C,
        FAKE_RUNNING_PID=str(pid),
    )
    serve_res = subprocess.run(
        ["bash", str(LOCAL_BUILD_SH), "serve", "sample-vulkan"],
        env=serve_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert serve_res.returncode == 0, serve_res.stdout + serve_res.stderr
    assert "already up" in serve_res.stdout

    # Direct _running_image_matches check for parent-shell isolation.
    probe_script = (
        f'source {str(LOCAL_BUILD_SH)!r}\n'
        'p=sample-vulkan\n'
        'export A770B_SERVED_BACKEND=vulkan\n'
        '_running_image_matches\n'
        'rc=$?\n'
        'printf "RC=%s RECIPE=<%s> ROW_IMG=<%s> VLLM_IMG=<%s>\\n" '
        '"$rc" "${A770B_IMAGE_RECIPE:-}" "${A770B_ROW_VLLM_IMAGE:-}" "${A770B_VLLM_IMAGE:-}"\n'
    )
    probe = subprocess.run(
        ["bash", "-c", probe_script],
        env=serve_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert "RC=0 RECIPE=<> ROW_IMG=<> VLLM_IMG=<>" in probe.stdout

    # Corrupt engines.lock.json fails doctor with MISSING engines.lock.json.
    (Path(env["A770B_DATA"]) / "engines.lock.json").write_text("{corrupt", encoding="utf-8")
    doc_bad = subprocess.run(
        ["bash", str(LOCAL_BUILD_SH), "doctor"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert doc_bad.returncode == 1
    assert "MISSING engines.lock.json:" in doc_bad.stdout
    assert "local-build.sh engine build llama-vulkan" in doc_bad.stdout


def test_qualify_gate_receives_image_resolved_from_lock_after_prepare(tmp_path):
    bindir = tmp_path / "bin"
    scripts = {
        f"a770b-qualify-{name}": QUALIFY_STUB
        for name in ("gate", "serve", "suite", "smoke", "speed", "sweep", "depth", "stop", "memory")
    }
    scripts["uv"] = '#!/bin/sh\nif [ "${1:-}" = "--version" ]; then echo "uv 0.13.4"; fi\nexit 0\n'
    _make_qualify_bin(bindir, scripts)

    data = tmp_path / "data"
    models = tmp_path / "models"
    tok = tmp_path / "tok"
    for d in (data, models, tok):
        d.mkdir(parents=True)
    (models / "sample.gguf").write_text("weights\n", encoding="utf-8")
    key = tmp_path / "api.key"
    key.write_text("qualify-secret-token\n", encoding="utf-8")
    key.chmod(0o600)
    argv_log = tmp_path / "argv.log"
    argv_log.write_text("", encoding="utf-8")

    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        data,
        lambda doc: {
            **doc,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b1",
                    "builds": {
                        "b1": {
                            "channel": "latest",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_D,
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )

    env = _clean_base_env(tmp_path, bindir)
    env["PATH"] = str(bindir)
    env.update(
        {
            "A770B_DATA": str(data),
            "A770B_MODELS": str(models),
            "A770B_API_KEY_FILE": str(key),
            "A770B_QUALIFY_OPENCODE_VERSION": "0-test",
            "A770B_QUALIFY_KIT_PROMPT_TOKENS": "1000",
            "A770B_TOKENIZER_DIR": str(tok),
            "A770B_QUALIFY_ARGV": str(argv_log),
            "A770B_QUALIFY_STUB": "1",
            "A770B_PROFILES_FILE": "",
            "A770B_HOST_LABEL": "test-host",
        }
    )

    res = subprocess.run(
        [
            "bash",
            str(QUALIFY_SH),
            "start",
            "--foreground",
            "--engine",
            "llama.cpp",
            "--model",
            "sample.gguf",
            "--ctx",
            "16384",
            "--backend",
            "vulkan",
            "--tokenizer",
            str(tok),
            "--fit-only",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    gate_lines = [
        ln
        for ln in argv_log.read_text(encoding="utf-8").splitlines()
        if "a770b-qualify-gate" in ln
    ]
    assert gate_lines and f"--image {DIGEST_D}" in gate_lines[0], gate_lines
