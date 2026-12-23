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
import profiles  # noqa: E402
from test_qualify_run import (  # noqa: E402
    STUB as QUALIFY_STUB,
    _make_bin as _make_qualify_bin,
    _min_row as _min_qualify_row,
    _wrap as _wrap_qualify_row,
)

ENGINE_STATE_PY = ROOT / "harness" / "engine_state.py"
PROFILES_PY = ROOT / "harness" / "profiles.py"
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
        and k != "GGML_VK_DISABLE_COOPMAT"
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
    assert strata["default_tested"] == "v0.2.38"
    assert strata["upstream"]["version"] == "v0.2.38"
    assert strata["upstream"]["commit"] == "91eb3c22e7e3986030e2304a5d6c77d7672c3494"
    assert (
        strata["upstream"]["engine_sha256"]
        == "33dc713f059bc32b7d2a37ffab1704a43423322d1a600bc4d65da06eb4d1afd3"
    )
    assert set(strata["tested_builds"]) == {"v0.2.38", "v0.2.23"}
    assert (
        strata["tested_builds"]["v0.2.23"]["commit"]
        == "4560d03793482ef367294cfbd86a4df8d5679e72"
    )
    assert recipes["vllm-exl3"]["default_tested"] == "0.26.0-b2-15ded2f"
    assert recipes["vllm-exl3"]["upstream"]["dockerfile"] == "docker/Dockerfile"
    assert recipes["sglang"]["default_tested"] == "v0.5.20-xpu-72fd2d4"
    for name in recipes:
        assert recipes[name]["bring_your_own"] is True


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
    oc = bin_dir / "opencode"
    oc.write_text(
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = --version ]; then echo 1.19.6; exit 0; fi\n"
        "if [ \"${1:-}\" = run ] && [ \"${2:-}\" = --help ]; then echo '  --dir   directory'; exit 0; fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    oc.chmod(0o755)

    recipes = engine_state.known_recipes()
    # The row was measured on b10805. This test is the image match, so the lock uses that build.
    engine_state.update_lock(
        env["A770B_DATA"],
        lambda doc: {
            **doc,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b10805",
                    "builds": {
                        "b10805": {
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
    import test_reload  # reuse mark + override generator matching signature

    test_reload._write_mark_and_override(env, "sample-vulkan")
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


def test_engine_state_tables_match_catalog():
    recipes = engine_state.load_engines()["recipes"]
    expected_image_vars = {
        rec["backend"]: rec["image_var"]
        for rec in recipes.values()
        if rec["image_var"] is not None
    }
    assert engine_state.IMAGE_VARS == expected_image_vars

    catalog_backends = {rec["backend"] for rec in recipes.values()}
    assert set(engine_state.BACKEND_RECIPE) == catalog_backends
    for backend, recipe_name in engine_state.BACKEND_RECIPE.items():
        assert recipe_name in recipes
        assert recipes[recipe_name]["backend"] == backend


def test_read_lock_allows_symlinked_data_dir_and_refuses_symlinked_lock_file(tmp_path):
    recipes = engine_state.known_recipes()
    real_data = tmp_path / "real-data"
    real_data.mkdir()
    sym_data = tmp_path / "sym-data"
    sym_data.symlink_to(real_data)

    env_file = tmp_path / "llama.env"
    env_file.write_text("A770B_LLAMA_IMAGE='example.invalid/llama:legacy'\n", encoding="utf-8")

    # Symlinked A770B_DATA without engines.lock.json returns None and falls back to legacy.
    assert engine_state.read_lock(sym_data, recipes=recipes) is None
    res_legacy = engine_state.resolve_image(
        "vulkan",
        data_dir=sym_data,
        compose_env_file=env_file,
        env={},
    )
    assert res_legacy["source"] == "legacy"
    assert res_legacy["image"] == "example.invalid/llama:legacy"

    # Symlinked A770B_DATA with a real engines.lock.json reads cleanly.
    engine_state.update_lock(
        real_data,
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
    doc = engine_state.read_lock(sym_data, recipes=recipes)
    assert doc is not None
    assert doc["recipes"]["llama-vulkan"]["active_build"] == "b1"

    # Symlinked engines.lock.json is refused atomically by read_lock (both valid target and dangling).
    decoy = tmp_path / "decoy-lock.json"
    decoy.write_text(json.dumps(engine_state.empty_lock_doc()), encoding="utf-8")
    link_dir = tmp_path / "link-lock-dir"
    link_dir.mkdir()
    (link_dir / "engines.lock.json").symlink_to(decoy)
    with pytest.raises(engine_state.EngineLockError, match="symlink"):
        engine_state.read_lock(link_dir, recipes=recipes)

    dangling_dir = tmp_path / "dangling-lock-dir"
    dangling_dir.mkdir()
    (dangling_dir / "engines.lock.json").symlink_to(tmp_path / "missing-target.json")
    with pytest.raises(engine_state.EngineLockError, match="symlink"):
        engine_state.read_lock(dangling_dir, recipes=recipes)


def _llama_family_lock(data_dir: Path) -> None:
    """Install an active lock build for each llama.cpp recipe and both vLLM recipes."""
    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        data_dir,
        lambda doc: {
            **doc,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "vk",
                    "builds": {
                        "vk": {
                            "channel": "tested",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_A,
                        }
                    },
                },
                "llama-sycl": {
                    "active_build": "sy",
                    "builds": {
                        "sy": {
                            "channel": "tested",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_B,
                        }
                    },
                },
                "vllm": {
                    "active_build": "vl",
                    "builds": {
                        "vl": {
                            "channel": "tested",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_C,
                        }
                    },
                },
                "vllm-exl3": {
                    "active_build": "ex",
                    "builds": {
                        "ex": {
                            "channel": "tested",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": True,
                            "image_id": DIGEST_D,
                        }
                    },
                },
            },
        },
        recipes=recipes,
    )


def test_resolve_image_uses_served_backend_when_row_recipe_differs(tmp_path):
    data_dir = tmp_path / "data"
    _llama_family_lock(data_dir)
    env_file = tmp_path / "llama.env"
    env_file.write_text(
        "A770B_LLAMA_IMAGE='example.invalid/llama:legacy'\n", encoding="utf-8"
    )

    served_sycl = engine_state.resolve_image(
        "sycl",
        data_dir=data_dir,
        row_recipe="llama-vulkan",
        env={},
    )
    assert served_sycl["source"] == "lock"
    assert served_sycl["image"] == DIGEST_B
    assert served_sycl["recipe"] == "llama-sycl"
    assert "llama-vulkan" in served_sycl["notice"]
    assert "catalog backend vulkan" in served_sycl["notice"]
    assert "served backend sycl" in served_sycl["notice"]

    served_vulkan = engine_state.resolve_image(
        "vulkan",
        data_dir=data_dir,
        row_recipe="llama-sycl",
        env={},
    )
    assert served_vulkan["source"] == "lock"
    assert served_vulkan["image"] == DIGEST_A
    assert served_vulkan["recipe"] == "llama-vulkan"
    assert "llama-sycl" in served_vulkan["notice"]
    assert "catalog backend sycl" in served_vulkan["notice"]
    assert "served backend vulkan" in served_vulkan["notice"]

    matching_sycl = engine_state.resolve_image(
        "sycl",
        data_dir=data_dir,
        row_recipe="llama-sycl",
        env={},
    )
    assert matching_sycl["source"] == "lock"
    assert matching_sycl["image"] == DIGEST_B
    assert matching_sycl["recipe"] == "llama-sycl"
    assert matching_sycl["notice"] == ""

    matching_vulkan = engine_state.resolve_image(
        "vulkan",
        data_dir=data_dir,
        row_recipe="llama-vulkan",
        env={},
    )
    assert matching_vulkan["image"] == DIGEST_A
    assert matching_vulkan["recipe"] == "llama-vulkan"
    assert matching_vulkan["notice"] == ""

    matching_exl3 = engine_state.resolve_image(
        "vllm",
        data_dir=data_dir,
        row_recipe="vllm-exl3",
        row_vllm_image="example.invalid/vllm:exl3-row",
        env={},
    )
    assert matching_exl3["source"] == "lock"
    assert matching_exl3["image"] == DIGEST_D
    assert matching_exl3["recipe"] == "vllm-exl3"
    assert matching_exl3["notice"] == ""

    legacy = engine_state.resolve_image(
        "sycl",
        data_dir=tmp_path / "empty-data",
        compose_env_file=env_file,
        row_recipe="llama-vulkan",
        env={},
    )
    assert legacy["source"] == "legacy"
    assert legacy["image"] == "example.invalid/llama:legacy"
    assert legacy["recipe"] == "llama-sycl"
    assert "engine build llama-sycl" in legacy["notice"]
    assert "llama-vulkan" in legacy["notice"]
    assert "catalog backend vulkan" in legacy["notice"]

    from_env = engine_state.resolve_image(
        "sycl",
        data_dir=data_dir,
        row_recipe="llama-vulkan",
        env={"A770B_LLAMA_IMAGE": "example.invalid/llama:env"},
    )
    assert from_env["source"] == "env"
    assert from_env["image"] == "example.invalid/llama:env"
    assert from_env["recipe"] == "llama-sycl"
    assert "bypassing engine state" in from_env["notice"]
    assert "llama-vulkan" in from_env["notice"]

    isolated = engine_state.resolve_image(
        "vllm",
        data_dir=data_dir,
        row_recipe="llama-vulkan",
        row_vllm_image="example.invalid/vllm:row-pinned",
        env={},
    )
    assert isolated["source"] == "row"
    assert isolated["image"] == "example.invalid/vllm:row-pinned"
    assert isolated["recipe"] == ""
    assert "llama-vulkan" in isolated["notice"]
    assert "catalog backend vulkan" in isolated["notice"]
    assert "served backend vllm" in isolated["notice"]


def test_resolve_image_refuses_a_recipe_whose_image_var_is_not_the_backends(tmp_path):
    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    catalog["recipes"]["llama-sycl"]["image_var"] = "A770B_VLLM_IMAGE"
    engines_file = tmp_path / "engines.json"
    engines_file.write_text(json.dumps(catalog), encoding="utf-8")
    with pytest.raises(engine_state.EngineStateError, match="recipe 'llama-sycl' uses A770B_VLLM_IMAGE, not A770B_LLAMA_IMAGE for backend sycl"):
        engine_state.resolve_image(
            "sycl",
            row_recipe="llama-sycl",
            env={},
            engines_file=engines_file,
        )


def test_resolve_image_ignores_row_recipe_for_another_image_var(tmp_path):
    served_vllm = engine_state.resolve_image(
        "vllm",
        data_dir=tmp_path / "empty",
        row_recipe="llama-vulkan",
        env={},
    )
    assert served_vllm["recipe"] == "vllm"
    assert served_vllm["image"] == ""
    assert served_vllm["source"] == ""
    assert "llama-vulkan" in served_vllm["notice"]
    assert "catalog backend vulkan" in served_vllm["notice"]
    assert "served backend vllm" in served_vllm["notice"]

    served_vulkan = engine_state.resolve_image(
        "vulkan",
        row_recipe="vllm-exl3",
        env={},
    )
    assert served_vulkan["recipe"] == "llama-vulkan"
    assert served_vulkan["image"] == ""
    assert "vllm-exl3" in served_vulkan["notice"]
    assert "catalog backend vllm" in served_vulkan["notice"]
    assert "served backend vulkan" in served_vulkan["notice"]


def test_strict_json_rejects_duplicate_keys_nul_and_unpaired_surrogates(tmp_path):
    recipes = engine_state.known_recipes()
    valid_catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))

    dup_cat = tmp_path / "dup-engines.json"
    dup_cat.write_text('{"schema": 1, "schema": 1, "recipes": {}}', encoding="utf-8")
    with pytest.raises(engine_state.EngineCatalogError, match="duplicate key"):
        engine_state.load_engines(dup_cat)

    for escape_seq in ("\\u0000", "\\ud800"):
        bad_cat = tmp_path / "unsafe-engines.json"
        raw_cat = json.dumps(valid_catalog).replace(
            '"image_pull_or_source"', f'"image_{escape_seq}"', 1
        )
        bad_cat.write_text(raw_cat, encoding="utf-8")
        with pytest.raises(engine_state.EngineCatalogError, match="NUL or unpaired surrogate"):
            engine_state.load_engines(bad_cat)

    lock_dir = tmp_path / "lock-strict"
    lock_dir.mkdir()
    lock_path = lock_dir / "engines.lock.json"

    lock_path.write_text('{"schema": 1, "recipes": {}, "recipes": {}}', encoding="utf-8")
    with pytest.raises(engine_state.EngineLockError, match="duplicate key"):
        engine_state.read_lock(lock_dir, recipes=recipes)
    with pytest.raises(engine_state.EngineLockError, match="duplicate key"):
        engine_state.update_lock(lock_dir, lambda doc: doc, recipes=recipes)

    base_lock = {
        "schema": 1,
        "recipes": {},
        "accepted_engines": {},
        "checks": {"c": {"status": "passed", "checked_at": "MARKER"}},
    }
    for escape_seq in ("\\u0000", "\\ud800"):
        lock_path.write_text(
            json.dumps(base_lock).replace("MARKER", f"ok{escape_seq}"),
            encoding="utf-8",
        )
        with pytest.raises(engine_state.EngineLockError, match="NUL or unpaired surrogate"):
            engine_state.read_lock(lock_dir, recipes=recipes)
        with pytest.raises(engine_state.EngineLockError, match="NUL or unpaired surrogate"):
            engine_state.update_lock(lock_dir, lambda doc: doc, recipes=recipes)

    clean_dir = tmp_path / "lock-mutator"
    for bad_text in ("ok\x00bad", "ok\ud800bad"):
        with pytest.raises(engine_state.EngineLockError, match="NUL or unpaired surrogate"):
            engine_state.update_lock(
                clean_dir,
                lambda doc, val=bad_text: {
                    **doc,
                    "checks": {"c": {"status": "passed", "checked_at": val}},
                },
                recipes=recipes,
            )


def test_resolve_image_shell_quotes_special_characters_safely(tmp_path):
    marker = tmp_path / "should-not-exist"
    evil_val = f"repo/'tag'\n$(touch {marker})\nend"
    env = _clean_base_env(tmp_path, tmp_path)
    env["A770B_LLAMA_IMAGE"] = evil_val

    res = subprocess.run(
        [
            sys.executable,
            str(ENGINE_STATE_PY),
            "resolve-image",
            "--backend",
            "vulkan",
            "--shell",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    eval_script = (
        f'{res.stdout}\n'
        'GOT="$A770B_RESOLVED_IMAGE" '
        f'{sys.executable} -c \'import json, os; print(json.dumps({{"image": os.environ["GOT"]}}))\'\n'
    )
    bash_res = subprocess.run(
        ["bash", "-c", eval_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bash_res.returncode == 0, bash_res.stderr
    assert not marker.exists()
    assert json.loads(bash_res.stdout)["image"] == evil_val


def test_engines_lock_timeout_env_override_and_invalid_values(tmp_path):
    recipes = engine_state.known_recipes()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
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
        t0 = time.monotonic()
        with pytest.raises(engine_state.EngineLockTimeoutError):
            engine_state.update_lock(
                data_dir,
                lambda doc: doc,
                recipes=recipes,
                env={"A770B_ENGINES_LOCK_TIMEOUT_S": "0.1"},
            )
        assert (time.monotonic() - t0) < 2.0
    finally:
        release_evt.set()
        t.join(timeout=2.0)

    for bad_timeout in ("abc", "-1"):
        with pytest.raises(engine_state.EngineLockError):
            engine_state.update_lock(
                data_dir,
                lambda doc: doc,
                recipes=recipes,
                env={"A770B_ENGINES_LOCK_TIMEOUT_S": bad_timeout},
            )


def test_profiles_honors_engines_file_env_without_overriding_root(tmp_path, monkeypatch):
    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    custom_recipe = dict(catalog["recipes"]["llama-vulkan"])
    custom_recipe["local_tag_prefix"] = "custom-builder/custom-vulkan"
    catalog["recipes"]["custom-vulkan"] = custom_recipe
    custom_engines = tmp_path / "custom-engines.json"
    custom_engines.write_text(json.dumps(catalog), encoding="utf-8")

    row = _min_qualify_row("llama.cpp")
    row["engine_tested"] = {"recipe": "custom-vulkan", "build": "b1"}
    reg_file = tmp_path / "custom-profiles.json"
    reg_file.write_text(json.dumps(_wrap_qualify_row(row, "custom-row")), encoding="utf-8")

    # Without A770B_ENGINES_FILE, custom-vulkan is rejected.
    clean_env = {k: v for k, v in os.environ.items() if k != "A770B_ENGINES_FILE"}
    res_default = subprocess.run(
        [sys.executable, str(PROFILES_PY), "check", "--file", str(reg_file)],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_default.returncode == 2
    assert "is not in config/engines.json" in res_default.stderr

    # With A770B_ENGINES_FILE, custom-vulkan validates cleanly.
    env_custom = dict(clean_env, A770B_ENGINES_FILE=str(custom_engines))
    res_env = subprocess.run(
        [sys.executable, str(PROFILES_PY), "check", "--file", str(reg_file)],
        env=env_custom,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_env.returncode == 0, res_env.stderr

    # With --root passed, --root's config/engines.json wins over A770B_ENGINES_FILE.
    alt_root = tmp_path / "alt-root"
    (alt_root / "config").mkdir(parents=True)
    shutil.copy2(ROOT / "config" / "engines.json", alt_root / "config" / "engines.json")
    shutil.copy2(ROOT / "config" / "cards.json", alt_root / "config" / "cards.json")
    res_root = subprocess.run(
        [
            sys.executable,
            str(PROFILES_PY),
            "check",
            "--root",
            str(alt_root),
            "--file",
            str(reg_file),
        ],
        env=env_custom,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_root.returncode == 2
    assert "is not in config/engines.json" in res_root.stderr

    # validate() preserves catalog errors even when data is not a dict.
    bad_engines = tmp_path / "bad-engines.json"
    bad_engines.write_text("{corrupt", encoding="utf-8")
    monkeypatch.setenv("A770B_ENGINES_FILE", str(bad_engines))
    errs = profiles.validate([])
    assert errs[-1] == "not a JSON object"
    assert len(errs) >= 2 and str(bad_engines) in errs[0]


def test_qualify_gate_resolves_row_recipe_without_vllm_image(tmp_path):
    bindir = tmp_path / "bin"
    scripts = {
        f"a770b-qualify-{name}": QUALIFY_STUB
        for name in ("serve", "suite", "smoke", "speed", "sweep", "depth", "stop", "memory")
    }
    scripts["a770b-qualify-gate"] = (
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$0 $*" >> "${A770B_QUALIFY_ARGV:?}"\n'
        'img=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--image" ]; then img="${2:-}"; break; fi\n'
        '  shift\n'
        'done\n'
        'if [ -z "$img" ]; then\n'
        '  echo "missing --image" >&2\n'
        '  exit 2\n'
        'fi\n'
        'printf "image %s\\n" "$img"\n'
        'exit 0\n'
    )
    scripts["uv"] = '#!/bin/sh\nif [ "${1:-}" = "--version" ]; then echo "uv 0.13.4"; fi\nexit 0\n'
    _make_qualify_bin(bindir, scripts)

    # Isolated project view without compose/vllm.env so host env files cannot mask missing lock state.
    proj = tmp_path / "proj"
    (proj / "config").mkdir(parents=True)
    (proj / "compose").mkdir()
    (proj / "harness").symlink_to(ROOT / "harness")
    (proj / "kit").symlink_to(ROOT / "kit")
    (proj / "config" / "cards.json").symlink_to(ROOT / "config" / "cards.json")
    (proj / "config" / "engines.json").symlink_to(ROOT / "config" / "engines.json")
    (proj / "config" / "registry").symlink_to(ROOT / "config" / "registry")

    row = _min_qualify_row("vllm")
    row["engine_tested"] = {"recipe": "vllm-exl3", "build": "1"}
    row.pop("vllm_image", None)
    vllm_profiles = tmp_path / "vllm-profiles.json"
    vllm_profiles.write_text(
        json.dumps(_wrap_qualify_row(row, "sample-vllm-exl3")),
        encoding="utf-8",
    )

    data_locked = tmp_path / "data-locked"
    models = tmp_path / "models"
    tok = tmp_path / "tok"
    for d in (data_locked, models, tok):
        d.mkdir(parents=True)
    key = tmp_path / "api.key"
    key.write_text("qualify-secret-token\n", encoding="utf-8")
    key.chmod(0o600)
    argv_log = tmp_path / "argv.log"
    argv_log.write_text("", encoding="utf-8")

    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        data_locked,
        lambda doc: {
            **doc,
            "recipes": {
                "vllm-exl3": {
                    "active_build": "b1",
                    "builds": {
                        "b1": {
                            "channel": "tested",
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
            "A770B_PROJECT": str(proj),
            "A770B_DATA": str(data_locked),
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

    cmd = [
        "bash",
        str(QUALIFY_SH),
        "start",
        "--foreground",
        "--engine",
        "vllm",
        "--model",
        "sample-vllm-exl3",
        "--profiles-file",
        str(vllm_profiles),
        "--tokenizer",
        str(tok),
        "--fit-only",
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=90, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    gate_lines = [
        ln
        for ln in argv_log.read_text(encoding="utf-8").splitlines()
        if "a770b-qualify-gate" in ln
    ]
    assert gate_lines and f"--image {DIGEST_D}" in gate_lines[0], gate_lines

    # Without engines.lock.json, preflight must fail rather than passing recipe name as --image.
    data_no_lock = tmp_path / "data-no-lock"
    data_no_lock.mkdir()
    argv_no_lock = tmp_path / "argv-no-lock.log"
    argv_no_lock.write_text("", encoding="utf-8")
    env_no_lock = dict(
        env,
        A770B_DATA=str(data_no_lock),
        A770B_QUALIFY_ARGV=str(argv_no_lock),
    )
    res_no_lock = subprocess.run(
        cmd,
        env=env_no_lock,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert res_no_lock.returncode == 4, res_no_lock.stdout + res_no_lock.stderr
    jobs = sorted((data_no_lock / "qualify").iterdir())
    assert len(jobs) == 1
    assert (jobs[0] / "FAILED").is_file()
    status = json.loads((jobs[0] / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "failed"
    assert status["reason"] == "preflight"
    gate_lines_no_lock = [
        ln
        for ln in argv_no_lock.read_text(encoding="utf-8").splitlines()
        if "a770b-qualify-gate" in ln
    ]
    assert gate_lines_no_lock
    assert "vllm-exl3" not in gate_lines_no_lock[0], gate_lines_no_lock


def _make_strict_lock_owned_docker(
    tmp_path: Path, initial_containers: list[dict]
) -> tuple[Path, Path, Path]:
    """Create a strict fake docker that enforces compose interpolation and placeholder isolation."""
    bin_dir = tmp_path / "strict-bin"
    bin_dir.mkdir(exist_ok=True)
    log_path = tmp_path / "strict-docker.log"
    state_path = tmp_path / "strict-docker.state.json"
    state_path.write_text(json.dumps({"containers": initial_containers}), encoding="utf-8")

    docker_py = f'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path({str(log_path)!r})
state_path = Path({str(state_path)!r})
with open(log_path, "a", encoding="utf-8") as fh:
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

if args and args[0] == "compose":
    env_file, project, files, tail = split_compose(args[1:])
    cmd = tail[0] if tail else ""
    ef_vals = parse_env_file(env_file)
    def eff(var):
        return os.environ.get(var, "") or ef_vals.get(var, "")

    if cmd in ("ps", "down"):
        img = eff("A770B_LLAMA_IMAGE")
        if not img:
            print('service "llama" has neither an image nor a build context specified', file=sys.stderr)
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
        img = eff("A770B_LLAMA_IMAGE")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"COMPOSE_CMD {{cmd}} A770B_LLAMA_IMAGE={{img}}\\n")
        if not img or img == "a770-builder/teardown-placeholder:unused":
            print(f"refusing {{cmd}}: invalid A770B_LLAMA_IMAGE={{img!r}}", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)

    sys.exit(0)

if args[:2] == ["image", "inspect"]:
    print({DIGEST_A!r})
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
    elif "{{{{.Image}}}}" in fmt:
        print(c.get("image", ""))
    elif "{{{{.State.Running}}}}" in fmt:
        print("true" if c.get("running") else "false")
    elif "{{{{.State.Pid}}}}" in fmt:
        print(str(c.get("pid", "0")) if c.get("running") else "0")
    else:
        print("")
    sys.exit(0)

if args and args[0] == "logs":
    print("server log line")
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
    return bin_dir, log_path, state_path


@pytest.mark.parametrize("lock_mode", ["corrupt", "missing"])
def test_lock_owned_teardown_and_status_succeed_while_exec_fails_closed(
    tmp_path: Path, lock_mode: str
) -> None:
    compose_file = ROOT / "compose" / "a770-vulkan.yaml"
    other_wt_dir = tmp_path / "other-worktree"
    other_wt_dir.mkdir()
    other_yaml = other_wt_dir / "a770-vulkan.yaml"
    shutil.copy2(compose_file, other_yaml)

    main_cid = "b" * 64
    other_cid = "c" * 64
    containers = [
        {
            "id": main_cid,
            "name": "a770-builder-llama-1",
            "project": "a770-builder",
            "service": "llama",
            "files": str(compose_file),
            "running": True,
            "pid": 4242,
            "image": DIGEST_A,
            "labels": {
                "com.docker.compose.project": "a770-builder",
                "com.docker.compose.service": "llama",
                "com.docker.compose.project.config_files": str(compose_file),
            },
        },
        {
            "id": other_cid,
            "name": "a770-builder-llama-2",
            "project": "a770-builder",
            "service": "llama",
            "files": str(other_yaml),
            "running": True,
            "pid": 4343,
            "image": DIGEST_B,
            "labels": {
                "com.docker.compose.project": "a770-builder",
                "com.docker.compose.service": "llama",
                "com.docker.compose.project.config_files": str(other_yaml),
            },
        },
    ]
    bin_dir, docker_log, state_path = _make_strict_lock_owned_docker(tmp_path, containers)

    models = tmp_path / "models"
    models.mkdir()
    (models / "sample.gguf").write_text("gguf\n", encoding="utf-8")

    # Lock-owned host: compose/*.env carries DRM/GIDs but omits A770B_LLAMA_IMAGE.
    compose_env = tmp_path / "vulkan.env"
    compose_env.write_text(
        "A770B_DRM_CARD=/dev/dri/card0\n"
        "A770B_DRM_RENDER=/dev/dri/renderD128\n"
        "A770B_RENDER_GID=105\n"
        "A770B_VIDEO_GID=39\n",
        encoding="utf-8",
    )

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
            "A770B_COMPOSE_FILE": str(compose_file),
            "A770B_COMPOSE_ENV_FILE": str(compose_env),
            "A770B_COMPOSE_PROJECT": "a770-builder",
            "A770B_SERVED_BACKEND": "vulkan",
            "A770B_DOCKER": "docker",
            "A770B_HOST": "127.0.0.1",
            "A770B_PORT": "9",
            "A770B_PROFILES_FILE": "",
        }
    )
    assert "A770B_LLAMA_IMAGE" not in env

    data_dir = Path(env["A770B_DATA"])
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    if lock_mode == "corrupt":
        (data_dir / "engines.lock.json").write_text("{corrupt", encoding="utf-8")
    else:
        assert not (data_dir / "engines.lock.json").exists()

    ownership_files = [
        logs_dir / "llamacpp-a770.cid",
        logs_dir / "llamacpp-a770.invocation",
        logs_dir / "llamacpp-a770.pid",
        logs_dir / "llamacpp-a770.model",
        logs_dir / "live-backend.json",
    ]
    (logs_dir / "llamacpp-a770.cid").write_text(main_cid + "\n", encoding="utf-8")
    (logs_dir / "llamacpp-a770.invocation").write_text("inv-lock-owned\n", encoding="utf-8")
    (logs_dir / "llamacpp-a770.pid").write_text("999999\n", encoding="utf-8")
    (logs_dir / "llamacpp-a770.model").write_text("/models/sample.gguf\n8192\n", encoding="utf-8")
    (logs_dir / "live-backend.json").write_text("{}\n", encoding="utf-8")

    # 1. status reports running container <cid> (not "not running").
    status_res = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "status"],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert status_res.returncode == 0, status_res.stdout + status_res.stderr
    assert f"running container {main_cid}" in status_res.stdout
    assert "not running" not in status_res.stdout

    # 2. guard.sh compose_project_running returns 0 while running.
    running_before = subprocess.run(
        ["bash", "-c", '. harness/env.sh; . harness/guard.sh; compose_project_running'],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert running_before.returncode == 0, running_before.stderr

    # 3. stop tears down both the main container and the other worktree's container, and clears ownership.
    stop_res = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "stop"],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert stop_res.returncode == 0, stop_res.stdout + stop_res.stderr
    for path in ownership_files:
        assert not path.exists(), f"ownership file lingered: {path}"
    remaining = json.loads(state_path.read_text(encoding="utf-8"))["containers"]
    assert remaining == []
    stop_log = docker_log.read_text(encoding="utf-8").splitlines()
    assert any(str(other_yaml) in ln and " down" in f" {ln} " for ln in stop_log), stop_log

    # 4. guard.sh compose_project_running returns 1 after stop.
    running_after = subprocess.run(
        ["bash", "-c", '. harness/env.sh; . harness/guard.sh; compose_project_running'],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert running_after.returncode == 1, running_after.stderr

    # 5. gate, start, and bench still fail closed with exit 2 and never receive placeholder values.
    for cmd in (
        ["gate"],
        ["bench", "--", "-m", "/models/sample.gguf"],
        ["start", "sample.gguf", "8192"],
    ):
        docker_log.write_text("", encoding="utf-8")
        res = subprocess.run(
            ["bash", str(SERVE_COMPOSE_SH), *cmd],
            env=env,
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 2, (lock_mode, cmd, res.stdout, res.stderr)
        assert "teardown-placeholder" not in (res.stdout + res.stderr)
        log_text = docker_log.read_text(encoding="utf-8")
        assert "COMPOSE_CMD up" not in log_text, (cmd, log_text)
        assert "COMPOSE_CMD run" not in log_text, (cmd, log_text)
        assert "teardown-placeholder" not in log_text, (cmd, log_text)


def test_engines_catalog_optional_metadata_validation():
    base = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    assert engine_state.validate_engines_doc(base) == []

    # default_tested must be non-empty string and present in tested_builds when present.
    doc = json.loads(json.dumps(base))
    doc["recipes"]["llama-vulkan"]["default_tested"] = ""
    assert any("default_tested" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["llama-vulkan"]["default_tested"] = "b99999"
    assert any("not in tested_builds" in e for e in engine_state.validate_engines_doc(doc))

    # estimated_size_gb rejects bool, <= 0, non-finite, and non-numeric values.
    for bad_size in (True, False, 0, -1, float("nan"), float("inf"), "4"):
        doc = json.loads(json.dumps(base))
        doc["recipes"]["vllm"]["estimated_size_gb"] = bad_size
        assert any("estimated_size_gb" in e for e in engine_state.validate_engines_doc(doc)), bad_size

    doc = json.loads(json.dumps(base))
    doc["recipes"]["vllm"]["estimated_size_gb"] = 12.5
    assert engine_state.validate_engines_doc(doc) == []

    # tested_builds validates build ids, commit hex, non-empty tag, and base_digest.
    doc = json.loads(json.dumps(base))
    doc["recipes"]["llama-vulkan"]["tested_builds"]["-bad"] = {"commit": "86b351fd6"}
    assert any("tested_builds.-bad" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["llama-vulkan"]["tested_builds"]["b10805"]["commit"] = "not-hex"
    assert any("tested_builds.b10805.commit" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["llama-vulkan"]["tested_builds"]["b11870"]["tag"] = "  "
    assert any("tested_builds.b11870.tag" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["llama-sycl"]["tested_builds"]["b11870"]["base_digest"] = "sha256:bad"
    assert any("tested_builds.b11870.base_digest" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["llama-vulkan"]["tested_builds"]["b11870"]["tag"] = "bad tag"
    assert any("tested_builds.b11870.tag" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["llama-vulkan"]["tested_builds"]["b11870"]["tag"] = "-leading-dash"
    assert any("tested_builds.b11870.tag" in e for e in engine_state.validate_engines_doc(doc))

    # vllm has no tested_builds, so default_tested must equal upstream.tag.
    doc = json.loads(json.dumps(base))
    doc["recipes"]["vllm"]["default_tested"] = "0.11.1"
    assert any("upstream.tag" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["vllm"]["default_tested"] = doc["recipes"]["vllm"]["upstream"]["tag"]
    assert engine_state.validate_engines_doc(doc) == []

    # strata is host_checkout with tested_builds: default_tested must be in
    # tested_builds and equal upstream.version.
    doc = json.loads(json.dumps(base))
    doc["recipes"]["strata"]["default_tested"] = "v9.9.9"
    errs = engine_state.validate_engines_doc(doc)
    assert any("not in tested_builds" in e for e in errs)
    assert any("upstream.version" in e for e in errs)

    doc = json.loads(json.dumps(base))
    doc["recipes"]["strata"]["default_tested"] = "v0.2.23"
    assert any("upstream.version" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["strata"]["default_tested"] = "v0.2.38"
    assert engine_state.validate_engines_doc(doc) == []

    # tested_builds optional Strata fields are validated.
    for field, bad_val in (
        ("engine_version", "  "),
        ("engine_asset_url", ""),
        ("engine_asset_sha256", "abcd"),
        ("engine_sha256", "A" * 64),
    ):
        doc = json.loads(json.dumps(base))
        doc["recipes"]["strata"]["tested_builds"]["v0.2.38"][field] = bad_val
        assert any(
            f"tested_builds.v0.2.38.{field}" in e
            for e in engine_state.validate_engines_doc(doc)
        ), (field, bad_val)

    # host_checkout tested_builds entries require all five pin fields and no null commit.
    for missing_key in (
        "commit",
        "engine_version",
        "engine_asset_url",
        "engine_asset_sha256",
        "engine_sha256",
    ):
        doc = json.loads(json.dumps(base))
        doc["recipes"]["strata"]["tested_builds"]["v0.2.23"].pop(missing_key)
        assert any(
            f"tested_builds.v0.2.23: missing key {missing_key}" in e
            for e in engine_state.validate_engines_doc(doc)
        ), missing_key

    doc = json.loads(json.dumps(base))
    doc["recipes"]["strata"]["tested_builds"]["v0.2.23"]["commit"] = None
    assert any(
        "tested_builds.v0.2.23.commit" in e
        for e in engine_state.validate_engines_doc(doc)
    )

    # host_checkout tested_builds[upstream.version] must match upstream pins.
    for drift_key, drift_val in (
        ("commit", "0" * 40),
        ("engine_version", "0.1.99"),
        ("engine_asset_url", "https://example.invalid/other.tar.gz"),
        ("engine_asset_sha256", "0" * 64),
        ("engine_sha256", "1" * 64),
    ):
        doc = json.loads(json.dumps(base))
        doc["recipes"]["strata"]["tested_builds"]["v0.2.38"][drift_key] = drift_val
        assert any(
            f"tested_builds.v0.2.38.{drift_key}: must equal upstream.{drift_key}" in e
            for e in engine_state.validate_engines_doc(doc)
        ), drift_key

    # host_checkout without tested_builds still requires default_tested == upstream.version.
    doc = json.loads(json.dumps(base))
    doc["recipes"]["strata"].pop("tested_builds")
    doc["recipes"]["strata"]["default_tested"] = "v9.9.9"
    assert any("upstream.version" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["strata"].pop("tested_builds")
    doc["recipes"]["strata"]["default_tested"] = "v0.2.38"
    assert engine_state.validate_engines_doc(doc) == []

    doc = json.loads(json.dumps(base))
    doc["recipes"]["vllm"]["upstream"]["base_digest"] = "sha256:abcd"
    assert any("upstream.base_digest" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["sglang"]["upstream"]["prebuilt_digest"] = "not-a-digest"
    assert any("upstream.prebuilt_digest" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["sglang"]["upstream"]["plugin_commit"] = "zzzz"
    assert any("upstream.plugin_commit" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["sglang"]["upstream"]["offload_commit"] = "12"
    assert any("upstream.offload_commit" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["strata"]["upstream"]["commit"] = "not-hex"
    assert any("upstream.commit" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["strata"]["upstream"]["engine_asset_sha256"] = "abcd"
    assert any("upstream.engine_asset_sha256" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["strata"]["upstream"]["engine_sha256"] = "A" * 64
    assert any("upstream.engine_sha256" in e for e in engine_state.validate_engines_doc(doc))

    doc = json.loads(json.dumps(base))
    doc["recipes"]["vllm-exl3"]["upstream"]["base_tag"] = "bad tag"
    assert any("upstream.base_tag" in e for e in engine_state.validate_engines_doc(doc))

    for bad_df in ("../escape.Dockerfile", "/etc/passwd", "foo/../../etc/passwd", ""):
        doc = json.loads(json.dumps(base))
        doc["recipes"]["llama-vulkan"]["upstream"]["dockerfile"] = bad_df
        assert any(
            "upstream.dockerfile" in e for e in engine_state.validate_engines_doc(doc)
        ), bad_df


def test_lock_build_optional_commit_and_local_tag_validation(tmp_path):
    recipes = engine_state.known_recipes()
    valid_doc = {
        "schema": 1,
        "recipes": {
            "llama-vulkan": {
                "active_build": "b12855",
                "builds": {
                    "b12855": {
                        "channel": "latest",
                        "built_at": "2026-12-01T00:00:00Z",
                        "ca_refreshed": False,
                        "image_id": DIGEST_A,
                        "base_digest": DIGEST_B,
                        "commit": "9a278b02b",
                        "local_tag": "a770-builder/llama-vulkan:b12855",
                    }
                },
            }
        },
        "accepted_engines": {},
        "checks": {},
    }
    assert engine_state.validate_lock_doc(valid_doc, recipes=recipes) == []

    for bad_commit in ("", "xyz1234", "abc", "a" * 41, None, 123):
        doc = json.loads(json.dumps(valid_doc))
        doc["recipes"]["llama-vulkan"]["builds"]["b12855"]["commit"] = bad_commit
        assert any("commit" in e for e in engine_state.validate_lock_doc(doc, recipes=recipes)), bad_commit

    for bad_tag in ("", "   ", None, 42):
        doc = json.loads(json.dumps(valid_doc))
        doc["recipes"]["llama-vulkan"]["builds"]["b12855"]["local_tag"] = bad_tag
        assert any("local_tag" in e for e in engine_state.validate_lock_doc(doc, recipes=recipes)), bad_tag


def test_lock_optional_fields_for_patched_recipes():
    """New lock fields stay optional, and bad values fail closed."""
    recipes = engine_state.known_recipes()
    sha = "a" * 64
    sglang_build = {
        "channel": "tested",
        "built_at": "2026-12-01T00:00:00Z",
        "ca_refreshed": False,
        "image_id": DIGEST_A,
        "base_digest": DIGEST_B,
        "commit": "72fd2d4ca8e8de3fce03ab09e3ed1692957c2f8c",
        "offload_commit": "730d8101d0ff7d53d7d6a3b980c3bae0c3b84181",
        "sycl_target": "spir64",
        "overlay_dir": "/var/lib/engines/sglang/v0.5.20-xpu-72fd2d4",
        "engine_version": "0.5.20",
        "local_tag": "a770-builder/sglang:v0.5.20-xpu-72fd2d4",
    }
    strata_build = {
        "channel": "tested",
        "built_at": "2026-12-01T00:00:00Z",
        "ca_refreshed": False,
        "commit": "4560d03793482ef367294cfbd86a4df8d5679e72",
        "engine_version": "0.1.69",
        "engine_sha256": sha,
        "engine_asset_sha256": "b" * 64,
        "checkout_dir": "/var/lib/engines/strata/v0.2.23/src",
        "python_bin": "/var/lib/engines/strata/v0.2.23/venv/bin/python",
        "engine_bin": "/var/lib/engines/strata/v0.2.23/engine/strata",
    }
    doc = {
        "schema": 1,
        "recipes": {
            "sglang": {"active_build": "v0.5.20-xpu-72fd2d4", "builds": {"v0.5.20-xpu-72fd2d4": sglang_build}},
            "strata": {"active_build": "v0.2.23", "builds": {"v0.2.23": strata_build}},
        },
        "accepted_engines": {},
        "checks": {},
    }
    assert engine_state.validate_lock_doc(doc, recipes=recipes) == []

    # Existing builds that omit the new keys still validate.
    bare = {
        "schema": 1,
        "recipes": {
            "vllm": {
                "active_build": "0.26.0-b2",
                "builds": {
                    "0.26.0-b2": {
                        "channel": "tested",
                        "built_at": "2026-12-01T00:00:00Z",
                        "ca_refreshed": True,
                        "image_id": DIGEST_A,
                    }
                },
            }
        },
        "accepted_engines": {},
        "checks": {},
    }
    assert engine_state.validate_lock_doc(bare, recipes=recipes) == []

    def _sglang_errors(key, value):
        trial = json.loads(json.dumps(doc))
        trial["recipes"]["sglang"]["builds"]["v0.5.20-xpu-72fd2d4"][key] = value
        return engine_state.validate_lock_doc(trial, recipes=recipes)

    for bad in ("", "   ", None, 12):
        assert any("engine_version" in err for err in _sglang_errors("engine_version", bad))
    for bad in ("12", "not-hex", "g" * 7, ""):
        assert any("offload_commit" in err for err in _sglang_errors("offload_commit", bad))
    for bad in ("", "bad target", "spir64 ", "../x"):
        assert any("sycl_target" in err for err in _sglang_errors("sycl_target", bad))
    for key in ("overlay_dir",):
        for bad in ("relative/overlay", "./overlay", "overlay", "", None):
            assert any(key in err for err in _sglang_errors(key, bad)), (key, bad)

    def _strata_errors(key, value):
        trial = json.loads(json.dumps(doc))
        trial["recipes"]["strata"]["builds"]["v0.2.23"][key] = value
        return engine_state.validate_lock_doc(trial, recipes=recipes)

    for key in ("checkout_dir", "python_bin", "engine_bin"):
        for bad in ("relative/bin", "bin", "", None):
            assert any(key in err for err in _strata_errors(key, bad)), (key, bad)
    for key in ("engine_sha256", "engine_asset_sha256"):
        for bad in ("A" * 64, "abcd", "a" * 63, ""):
            assert any(key in err for err in _strata_errors(key, bad)), (key, bad)

