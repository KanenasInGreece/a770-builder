#!/usr/bin/env python3
"""Tests for harness/engine_build.py and `local-build.sh engine` CLI."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import ssl
import stat
import subprocess
import sys
import tarfile
import threading

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))

import engine_build  # noqa: E402
import engine_state  # noqa: E402

LOCAL_BUILD_SH = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
SERVE_COMPOSE_SH = ROOT / "harness" / "serve_compose.sh"

DIGEST_1 = "sha256:" + ("1" * 64)
DIGEST_2 = "sha256:" + ("2" * 64)
DIGEST_3 = "sha256:" + ("3" * 64)
DIGEST_4 = "sha256:" + ("4" * 64)
DIGEST_5 = "sha256:" + ("5" * 64)
SUB_MANIFEST_DIGEST = "sha256:" + ("f" * 64)
VLLM_TESTED_DIGEST = "sha256:52218ad85513ab6686d4c090c83c2bd8c5b02423c63aa4dabd41837fe641fe3b"


def test_b12808_is_a_source_build_not_a_tag_pull(tmp_path: Path):
    """A commit and no tag makes `engine build llama-sycl --build b12808` a source build.

    Without that catalog entry the same id is a pull of tag full-intel-b12808.
    """
    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    plan = engine_build._resolve_build_plan(
        "llama-sycl",
        catalog["recipes"]["llama-sycl"],
        build_arg="b12808",
        data_dir=tmp_path,
    )
    assert plan.action == "source build from pinned commit"
    assert plan.commit == "ed2153e70"
    assert "full-intel-b12808" not in engine_build.format_plan(plan)


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _clean_env(tmp_path: Path, bin_dir: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("A770B_", "DOCKER_", "CONTAINER", "PODMAN_", "XDG_"))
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
            "A770B_DOCKER": str(bin_dir / "docker"),
            "A770B_REFUSE": "/nonexistent",
            "A770B_ALLOW_NO_NVTOP": "1",
        }
    )
    return env


def _setup_fake_docker(
    tmp_path: Path,
    *,
    manifests: dict[str, str] | None = None,
    pull_map: dict[str, dict] | None = None,
    initial_images: dict[str, dict] | None = None,
    buildx_fail: bool = False,
    source_build_cfg: dict | None = None,
    refresh_cfg: dict | None = None,
) -> tuple[Path, Path, Path, Path]:
    """Create a stateful fake docker binary and supporting host stubs in bin_dir."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log_path = tmp_path / "docker.calls.jsonl"
    state_path = tmp_path / "docker.state.json"
    pinned_capture = tmp_path / "captured.pinned.Dockerfile"

    state = {
        "manifests": manifests or {},
        "pull_map": pull_map or {},
        "images": initial_images or {},
        "tags": {},
        "buildx_fail": buildx_fail,
        "source_build": source_build_cfg or {},
        "refresh": refresh_cfg or {},
        "pinned_capture": str(pinned_capture),
    }
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    docker_script = f'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
log_path = Path({str(log_path)!r})
state_path = Path({str(state_path)!r})

with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

state = json.loads(state_path.read_text(encoding="utf-8"))


def save():
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def resolve_local(ref):
    if ref in state["tags"]:
        img_id = state["tags"][ref]
        if img_id in state["images"]:
            return img_id, state["images"][img_id]
    if ref in state["images"]:
        return ref, state["images"][ref]
    for img_id, meta in state["images"].items():
        if ref in (meta.get("repo_digests") or []):
            return img_id, meta
    return None, None


if args[:3] == ["buildx", "imagetools", "inspect"] and len(args) >= 4:
    if state.get("buildx_fail"):
        print("buildx unavailable", file=sys.stderr)
        sys.exit(1)
    ref = args[3]
    digest = state.get("manifests", {{}}).get(ref)
    if not digest:
        print(f"manifest unknown: {{ref}}", file=sys.stderr)
        sys.exit(1)
    print(f"Name:      {{ref}}")
    print("MediaType: application/vnd.oci.image.index.v1+json")
    print(f"Digest:    {{digest}}")
    print("")
    print("Manifests:")
    print(f"  Name:      {{ref}}@{SUB_MANIFEST_DIGEST}")
    print(f"  Digest:    {SUB_MANIFEST_DIGEST}")
    sys.exit(0)

if args and args[0] == "pull" and len(args) == 2:
    ref = args[1]
    spec = state.get("pull_map", {{}}).get(ref)
    if not spec:
        print(f"pull access denied for {{ref}}", file=sys.stderr)
        sys.exit(1)
    img_id = spec["image_id"]
    meta = dict(spec)
    meta.setdefault("repo_digests", [ref])
    state["images"][img_id] = meta
    save()
    sys.exit(0)

if args[:2] == ["image", "inspect"]:
    fmt = ""
    if "-f" in args:
        idx = args.index("-f")
        fmt = args[idx + 1]
    ref = args[-1]
    img_id, meta = resolve_local(ref)
    if not img_id:
        print(f"Error: No such image: {{ref}}", file=sys.stderr)
        sys.exit(1)
    if "RepoDigests" in fmt:
        print(" ".join(meta.get("repo_digests") or []))
    else:
        print(img_id)
    sys.exit(0)

if args and args[0] == "tag" and len(args) == 3:
    src, dst = args[1], args[2]
    img_id, _ = resolve_local(src)
    if not img_id:
        print(f"Error: No such image: {{src}}", file=sys.stderr)
        sys.exit(1)
    state["tags"][dst] = img_id
    save()
    sys.exit(0)

if args and args[0] == "rmi" and len(args) >= 2:
    ref = args[-1]
    if ref in state["tags"]:
        del state["tags"][ref]
        save()
    sys.exit(0)

if args and args[0] == "build":
    df = ""
    tag = ""
    build_args = []
    i = 1
    while i < len(args):
        if args[i] == "-f" and i + 1 < len(args):
            df = args[i + 1]
            i += 2
        elif args[i] == "-t" and i + 1 < len(args):
            tag = args[i + 1]
            i += 2
        elif args[i] == "--build-arg" and i + 1 < len(args):
            build_args.append(args[i + 1])
            i += 2
        elif args[i].startswith("--build-arg="):
            build_args.append(args[i].split("=", 1)[1])
            i += 1
        else:
            i += 1
    if df.endswith("refresh-ca.Dockerfile"):
        if any(ba.startswith("BASE=sha256:") for ba in build_args):
            print("invalid BuildKit BASE=sha256: reference", file=sys.stderr)
            sys.exit(1)
        cfg = state.get("refresh") or {{}}
        if cfg.get("fail_build"):
            print("refresh build failed", file=sys.stderr)
            sys.exit(1)
        new_id = cfg.get("image_id", {DIGEST_4!r})
        state["images"][new_id] = {{
            "image_id": new_id,
            "compromised_ca": bool(cfg.get("compromised_ca", False)),
            "scan_error": bool(cfg.get("scan_error", False)),
            "repo_digests": [],
        }}
        if tag:
            state["tags"][tag] = new_id
        save()
        sys.exit(0)

    if df and Path(df).is_file():
        Path(state["pinned_capture"]).write_text(
            Path(df).read_text(encoding="utf-8"), encoding="utf-8"
        )
    cfg = state.get("source_build") or {{}}
    new_id = cfg.get("image_id", {DIGEST_3!r})
    state["images"][new_id] = {{
        "image_id": new_id,
        "llama_version": cfg.get("llama_version", ""),
        "vllm_version": cfg.get("vllm_version", ""),
        "sglang_version": cfg.get("sglang_version", ""),
        "probe_fail": bool(cfg.get("probe_fail", False)),
        "compromised_ca": bool(cfg.get("compromised_ca", False)),
        "scan_error": bool(cfg.get("scan_error", False)),
        "repo_digests": [],
    }}
    if tag:
        state["tags"][tag] = new_id
    save()
    sys.exit(0)

if args and args[0] == "run":
    entrypoint = ""
    if "--entrypoint" in args:
        idx = args.index("--entrypoint")
        entrypoint = args[idx + 1]
    # Find image reference right after entrypoint value or options.
    img_ref = ""
    tail = []
    skip_next = False
    for i, a in enumerate(args[1:], start=1):
        if skip_next:
            skip_next = False
            continue
        if a in ("--entrypoint", "-v"):
            skip_next = True
            continue
        if a.startswith("-"):
            continue
        img_ref = a
        tail = args[i + 1:]
        break
    _, meta = resolve_local(img_ref)
    if meta is None:
        print(f"Error: No such image: {{img_ref}}", file=sys.stderr)
        sys.exit(1)

    if entrypoint == "/app/llama-server" and "--version" in tail:
        print(meta.get("llama_version", ""))
        sys.exit(0)

    if entrypoint in ("/bin/bash", "bash") and len(tail) >= 2 and tail[0] == "-c":
        script = tail[1]
        if "ca-trust-check.sh" in script:
            if meta.get("scan_error"):
                print("scan helper error", file=sys.stderr)
                sys.exit(2)
            if meta.get("compromised_ca"):
                print("/etc/ssl/certs/ca-certificates.crt")
            sys.exit(0)
        if "/opt/intel/oneapi/setvars.sh" in script and "--version" in script:
            print(meta.get("llama_version", ""))
            sys.exit(0)
        if "import vllm, exl3xpu" in script or "import sglang" in script:
            if meta.get("probe_fail"):
                print("probe failed", file=sys.stderr)
                sys.exit(1)
            if "import sglang" in script:
                print(meta.get("sglang_version", ""))
            else:
                print(meta.get("vllm_version", ""))
            sys.exit(0)

    if entrypoint == "python3" and len(tail) >= 2 and tail[0] == "-c":
        out = meta.get("vllm_version", "")
        if out:
            print(out)
        sys.exit(0)

    sys.exit(0)

if args and args[0] == "create":
    if "--network=none" not in args or "--pull=never" not in args:
        print("create requires --network=none and --pull=never", file=sys.stderr)
        sys.exit(1)
    positional = [a for a in args[1:] if not a.startswith("-")]
    if len(positional) < 2:
        print("create requires an image and a command", file=sys.stderr)
        sys.exit(1)
    ref = positional[0]
    img_id, _meta = resolve_local(ref)
    if not img_id:
        print(f"Error: No such image: {{ref}}", file=sys.stderr)
        sys.exit(1)
    print("cid" + img_id[-12:])
    sys.exit(0)

if args and args[0] == "cp" and len(args) >= 3:
    src, dst = args[-2], args[-1]
    if ":/opt/sglang-overlay" not in src:
        print(f"cp refused: {{src}}", file=sys.stderr)
        sys.exit(1)
    dest = Path(dst)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "sglang_plugin.py").write_text("plugin\\n", encoding="utf-8")
    (dest / "nvtier.py").write_text("nv\\n", encoding="utf-8")
    (dest / "moe_offload.py").write_text("moe\\n", encoding="utf-8")
    (dest / "_moe_a8.so").write_bytes(b"\\x7fELF")
    (dest / "qsa_row_sycl.so").write_bytes(b"\\x7fELF")
    (dest / "n107-hc").mkdir(exist_ok=True)
    (dest / "n107-hc" / "hc_xpu.py").write_text("hc\\n", encoding="utf-8")
    (dest / "n107-qsa").mkdir(exist_ok=True)
    (dest / "n107-qsa" / "qsa_xpu_overlay.py").write_text("ov\\n", encoding="utf-8")
    (dest / "qsa_xpu_base.py").write_text("base\\n", encoding="utf-8")
    (dest / "qsa_xpu.py").write_text("overlay\\n", encoding="utf-8")
    sys.exit(0)

if args and args[0] == "rm":
    sys.exit(0)

print(f"unsupported fake docker args: {{args}}", file=sys.stderr)
sys.exit(1)
'''
    _write_exec(bin_dir / "docker", docker_script)
    _write_exec(
        bin_dir / "uv",
        '#!/usr/bin/env bash\nif [ "${1:-}" = "--version" ]; then echo "uv 0.13.4"; fi\nexit 0\n',
    )
    _write_exec(bin_dir / "curl", '#!/usr/bin/env bash\necho \'{"ok": true}\'\n')
    _write_exec(
        bin_dir / "nvtop",
        '#!/usr/bin/env bash\necho \'[{"device_name":"Intel Arc DG2","mem_total":17179869184,"mem_used":0,"mem_free":17179869184}]\'\n',
    )
    return bin_dir, log_path, state_path, pinned_capture


def _docker_calls(log_path: Path) -> list[list[str]]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_1_engine_list_strictly_offline_and_fail_closed(tmp_path: Path):
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        initial_images={
            DIGEST_1: {"image_id": DIGEST_1},
        },
    )
    env = _clean_env(tmp_path, bin_dir)
    data_dir = Path(env["A770B_DATA"])
    assert not data_dir.exists()

    # Absent data dir: engine list --json succeeds without creating data_dir or pulling.
    res = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "list", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert not data_dir.exists()
    assert _docker_calls(log_path) == []

    doc = json.loads(res.stdout)
    assert doc["schema"] == 1
    assert set(doc["recipes"]) == {
        "llama-vulkan",
        "llama-sycl",
        "vllm",
        "vllm-exl3",
        "sglang",
        "strata",
    }
    for name in (
        "llama-vulkan",
        "llama-sycl",
        "vllm",
        "vllm-exl3",
        "sglang",
        "strata",
    ):
        assert doc["recipes"][name]["build_supported"] is True

    # Populate valid lock + legacy compose env pin in isolated project copy.
    proj = tmp_path / "proj"
    (proj / "config").mkdir(parents=True)
    (proj / "compose").mkdir()
    (proj / "harness").symlink_to(ROOT / "harness")
    shutil.copy2(ROOT / "config" / "engines.json", proj / "config" / "engines.json")
    (proj / "compose" / "a770-vulkan.env").write_text(
        'A770B_LLAMA_IMAGE="ghcr.io/ggml-org/llama.cpp:legacy-pin"\n',
        encoding="utf-8",
    )
    recipes = engine_state.known_recipes(proj / "config" / "engines.json")
    engine_state.update_lock(
        data_dir,
        lambda d: {
            **d,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b12855",
                    "builds": {
                        "b12855": {
                            "channel": "latest",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": False,
                            "image_id": DIGEST_1,
                            "local_tag": "a770-builder/llama-vulkan:b12855",
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )

    env_proj = dict(env, A770B_PROJECT=str(proj))
    human = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "list"],
        env=env_proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert human.returncode == 0, human.stderr
    assert "llama-vulkan" in human.stdout
    assert "b12855" in human.stdout
    assert "legacy-pin" in human.stdout
    assert "~4 GB" in human.stdout
    assert "GiB" not in human.stdout

    log_path.write_text("", encoding="utf-8")
    list_json = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "list", "--json"],
        env=env_proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert list_json.returncode == 0, list_json.stderr
    parsed = json.loads(list_json.stdout)
    assert parsed["recipes"]["llama-vulkan"]["active_present"] is True
    assert parsed["recipes"]["llama-vulkan"]["legacy_pin"] == "ghcr.io/ggml-org/llama.cpp:legacy-pin"
    calls = _docker_calls(log_path)
    assert calls == [["image", "inspect", "-f", "{{.Id}}", DIGEST_1]]
    assert all("pull" not in c for c in calls)

    # Corrupt lock fails closed exit 2 with recovery hint.
    (data_dir / "engines.lock.json").write_text("{corrupt", encoding="utf-8")
    corrupt = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "list"],
        env=env_proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert corrupt.returncode == 2
    assert "engines.lock.json.bak" in corrupt.stderr
    assert "local-build.sh engine build" in corrupt.stderr


def test_2_plan_and_yes_gate_are_strictly_offline_and_non_mutating(tmp_path: Path):
    bin_dir, log_path, _, _ = _setup_fake_docker(tmp_path)
    env = _clean_env(tmp_path, bin_dir)
    data_dir = Path(env["A770B_DATA"])

    cases = (
        (["build", "llama-vulkan"], "llama-vulkan", "~4 GB", "a770-builder/llama-vulkan"),
        (["update", "llama-vulkan"], "llama-vulkan", "~4 GB", "a770-builder/llama-vulkan"),
        (["build", "vllm-exl3"], "vllm-exl3", "~33 GB", "a770-builder/vllm-exl3"),
        (["update", "vllm-exl3"], "vllm-exl3", "~33 GB", "a770-builder/vllm-exl3"),
        (["build", "sglang"], "sglang", "~35 GB", "a770-builder/sglang"),
        (["update", "sglang"], "sglang", "~35 GB", "a770-builder/sglang"),
    )
    for sub, name, size, prefix in cases:
        plan_res = subprocess.run(
            [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), *sub, "--plan"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert plan_res.returncode == 0, plan_res.stderr
        assert name in plan_res.stdout
        assert size in plan_res.stdout
        assert "GiB" not in plan_res.stdout
        assert "refresh-ca.Dockerfile" in plan_res.stdout
        assert prefix in plan_res.stdout
        assert not data_dir.exists()
        assert _docker_calls(log_path) == []

        refused = subprocess.run(
            [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), *sub],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert refused.returncode == 2
        assert f"⛔ refusing to pull or build {name} without --yes" in refused.stderr
        assert "--yes" in refused.stderr
        assert not data_dir.exists()
        assert _docker_calls(log_path) == []


def test_3_llama_vulkan_latest_digest_only_pull_and_clean_ca(tmp_path: Path):
    upstream_ref = "ghcr.io/ggml-org/llama.cpp:full-vulkan"
    pinned_ref = f"ghcr.io/ggml-org/llama.cpp@{DIGEST_1}"
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={upstream_ref: DIGEST_1},
        pull_map={
            pinned_ref: {
                "image_id": DIGEST_2,
                "llama_version": "version: 1.1.0-dev (build 12855, commit 9a278b02b)",
                "compromised_ca": False,
            }
        },
    )
    env = _clean_env(tmp_path, bin_dir)

    rc = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "build", "llama-vulkan", "--yes"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rc.returncode == 0, rc.stdout + rc.stderr

    calls = _docker_calls(log_path)
    pull_calls = [c for c in calls if c[:1] == ["pull"]]
    assert pull_calls == [["pull", pinned_ref]]
    assert not any(":full-vulkan" in " ".join(c) for c in pull_calls)
    assert not any("refresh-ca.Dockerfile" in " ".join(c) for c in calls)
    assert ["tag", DIGEST_2, "a770-builder/llama-vulkan:b12855"] in calls
    assert any(
        c[:4] == ["run", "--rm", "--network=none", "--pull=never"]
        and "/app/llama-server" in c
        and "--version" in c
        for c in calls
    )

    lock = engine_state.read_lock(env["A770B_DATA"], recipes=engine_state.known_recipes())
    assert lock is not None
    entry = lock["recipes"]["llama-vulkan"]
    assert entry["active_build"] == "b12855"
    b = entry["builds"]["b12855"]
    assert b["ca_refreshed"] is False
    assert b["image_id"] == DIGEST_2
    assert b["base_digest"] == DIGEST_1
    assert b["commit"] == "9a278b02b"
    assert b["local_tag"] == "a770-builder/llama-vulkan:b12855"


def test_4_llama_sycl_latest_triggers_refresh_ca_and_rescan(tmp_path: Path):
    upstream_ref = "ghcr.io/ggml-org/llama.cpp:full-intel"
    pinned_ref = f"ghcr.io/ggml-org/llama.cpp@{DIGEST_1}"
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={upstream_ref: DIGEST_1},
        pull_map={
            pinned_ref: {
                "image_id": DIGEST_2,
                "llama_version": "version: 1.1.0-dev (build 12855, commit 9a278b02b)",
                "compromised_ca": True,
            }
        },
        refresh_cfg={"image_id": DIGEST_4, "compromised_ca": False},
    )
    env = _clean_env(tmp_path, bin_dir)

    res = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "build", "llama-sycl", "--yes"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr

    calls = _docker_calls(log_path)
    refresh_builds = [
        c for c in calls if c[:1] == ["build"] and any("refresh-ca.Dockerfile" in x for x in c)
    ]
    assert len(refresh_builds) == 1
    build_cmd = refresh_builds[0]
    assert "--pull=false" in build_cmd
    assert f"BASE={pinned_ref}" in build_cmd
    tmp_tags = [
        arg for arg in build_cmd
        if arg.startswith("a770-builder/llama-sycl:tmp-") and arg.endswith("-ca")
    ]
    assert len(tmp_tags) == 1
    assert "a770-builder/llama-sycl:b12855" not in build_cmd
    assert ["tag", DIGEST_4, "a770-builder/llama-sycl:b12855"] in calls
    assert ["rmi", tmp_tags[0]] in calls

    lock = engine_state.read_lock(env["A770B_DATA"], recipes=engine_state.known_recipes())
    assert lock is not None
    b = lock["recipes"]["llama-sycl"]["builds"]["b12855"]
    assert b["ca_refreshed"] is True
    assert b["image_id"] == DIGEST_4
    assert b["base_digest"] == DIGEST_1


@pytest.mark.parametrize("mode", ["rescan_fail", "scan_error"])
def test_5_ca_gate_failures_fail_closed_leaving_lock_untouched(tmp_path: Path, mode: str):
    upstream_ref = "ghcr.io/ggml-org/llama.cpp:full-vulkan"
    pinned_ref = f"ghcr.io/ggml-org/llama.cpp@{DIGEST_1}"
    bin_dir, log_path, state_path, _ = _setup_fake_docker(
        tmp_path,
        manifests={upstream_ref: DIGEST_1},
        pull_map={
            pinned_ref: {
                "image_id": DIGEST_2,
                "llama_version": "version: 1.1.0-dev (build 12855, commit 9a278b02b)",
                "compromised_ca": mode == "rescan_fail",
                "scan_error": mode == "scan_error",
            }
        },
        refresh_cfg={"image_id": DIGEST_4, "compromised_ca": True},
    )
    env = _clean_env(tmp_path, bin_dir)
    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        env["A770B_DATA"],
        lambda d: {
            **d,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b11870",
                    "builds": {
                        "b11870": {
                            "channel": "tested",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": False,
                            "image_id": DIGEST_5,
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )
    before_bytes = (Path(env["A770B_DATA"]) / "engines.lock.json").read_bytes()

    res = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "build", "llama-vulkan", "--yes"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2
    assert (Path(env["A770B_DATA"]) / "engines.lock.json").read_bytes() == before_bytes
    calls = _docker_calls(log_path)
    local_tag = "a770-builder/llama-vulkan:b12855"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert local_tag not in state.get("tags", {})
    assert not any(c[:1] == ["tag"] and local_tag in c for c in calls)
    if mode == "scan_error":
        assert not any("refresh-ca.Dockerfile" in " ".join(c) for c in calls)
    else:
        assert any(c[:1] == ["rmi"] and str(c[-1]).endswith("-ca") for c in calls)


def _create_bare_llama_repo(tmp_path: Path, dockerfile_rel: str, dockerfile_text: str) -> tuple[Path, str]:
    work = tmp_path / "git-work"
    bare = tmp_path / "llama.cpp.git"
    work.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, env=git_env, capture_output=True)
    df_path = work / dockerfile_rel
    df_path.parent.mkdir(parents=True, exist_ok=True)
    df_path.write_text(dockerfile_text, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, env=git_env, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "init"],
        check=True,
        env=git_env,
        capture_output=True,
    )
    sha = subprocess.check_output(
        ["git", "-C", str(work), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(["git", "clone", "--bare", str(work), str(bare)], check=True, capture_output=True)
    return bare, sha


def test_6_pinned_commit_source_build_b10805_and_pin_dockerfile_bases(tmp_path: Path):
    sample_df = (
        "ARG UBUNTU_VER=24.04\n"
        "ARG TOOL_IMG=ghcr.io/astral-sh/uv:0.5.0\n"
        "FROM --platform=linux/amd64 ubuntu:${UBUNTU_VER} AS build\n"
        "COPY --from=${TOOL_IMG} /uv /usr/local/bin/uv\n"
        "COPY --from=0 /a /b\n"
        "FROM build AS full\n"
        "COPY --from=build /app /app\n"
        "FROM scratch AS empty\n"
        "COPY --from=scratch /x /x\n"
    )
    resolved_map = {
        "ubuntu:24.04": f"ubuntu@{DIGEST_1}",
        "ghcr.io/astral-sh/uv:0.5.0": f"ghcr.io/astral-sh/uv@{DIGEST_2}",
    }
    pinned_df = engine_build.pin_dockerfile_bases(sample_df, lambda ref: resolved_map[ref])
    assert f"FROM --platform=linux/amd64 ubuntu@{DIGEST_1} AS build" in pinned_df
    assert f"COPY --from=ghcr.io/astral-sh/uv@{DIGEST_2} /uv /usr/local/bin/uv" in pinned_df
    assert "COPY --from=0 /a /b" in pinned_df
    assert "FROM build AS full" in pinned_df
    assert "COPY --from=build /app /app" in pinned_df
    assert "FROM scratch AS empty" in pinned_df
    assert "${UBUNTU_VER}" not in pinned_df
    assert "${TOOL_IMG}" not in pinned_df

    with pytest.raises(engine_build.EngineBuildError):
        engine_build.pin_dockerfile_bases("FROM ubuntu:24.04\n", lambda _: "ubuntu:24.04")

    bare_repo, sha = _create_bare_llama_repo(tmp_path, ".devops/vulkan.Dockerfile", sample_df)
    short_sha = sha[:9]
    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    catalog["recipes"]["llama-vulkan"]["upstream"]["git_url"] = f"file://{bare_repo}"
    catalog["recipes"]["llama-vulkan"]["tested_builds"]["b10805"]["commit"] = short_sha
    engines_file = tmp_path / "engines.json"
    engines_file.write_text(json.dumps(catalog), encoding="utf-8")

    bin_dir, log_path, _, captured_df = _setup_fake_docker(
        tmp_path,
        manifests={
            "ubuntu:24.04": DIGEST_1,
            "ghcr.io/astral-sh/uv:0.5.0": DIGEST_2,
        },
        source_build_cfg={
            "image_id": DIGEST_3,
            "llama_version": f"version: 10805 ({short_sha})",
            "compromised_ca": False,
        },
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines_file)

    res = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "harness" / "engine_build.py"),
            "build",
            "llama-vulkan",
            "--build",
            "b10805",
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr

    assert captured_df.is_file()
    pinned_text = captured_df.read_text(encoding="utf-8")
    assert f"ubuntu@{DIGEST_1}" in pinned_text
    assert f"ghcr.io/astral-sh/uv@{DIGEST_2}" in pinned_text

    calls = _docker_calls(log_path)
    build_calls = [c for c in calls if c[:1] == ["build"]]
    assert len(build_calls) == 1
    assert "--target" in build_calls[0] and "full" in build_calls[0]
    assert any(c[:1] == ["rmi"] and c[1].endswith("-raw") for c in calls)

    recipes = engine_state.known_recipes(engines_file)
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    entry = lock["recipes"]["llama-vulkan"]
    assert entry["active_build"] == "b10805"
    assert entry["builds"]["b10805"]["commit"] == short_sha
    assert entry["builds"]["b10805"]["local_tag"] == "a770-builder/llama-vulkan:b10805"


def test_7_pinned_commit_source_build_b12815_sycl_preserves_id_on_shallow_build_1(tmp_path: Path):
    sycl_df = (
        "FROM intel/oneapi-basekit:2025.0-devel-ubuntu24.04 AS build\n"
        "FROM build AS full\n"
    )
    bare_repo, sha = _create_bare_llama_repo(tmp_path, ".devops/intel.Dockerfile", sycl_df)
    short_sha = sha[:7]
    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    catalog["recipes"]["llama-sycl"]["upstream"]["git_url"] = f"file://{bare_repo}"
    catalog["recipes"]["llama-sycl"]["tested_builds"]["b12815"]["commit"] = short_sha
    engines_file = tmp_path / "engines.json"
    engines_file.write_text(json.dumps(catalog), encoding="utf-8")

    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={"intel/oneapi-basekit:2025.0-devel-ubuntu24.04": DIGEST_1},
        source_build_cfg={
            "image_id": DIGEST_3,
            "llama_version": f"version: 1.1.0-dev (build 1, commit {short_sha})",
            "compromised_ca": False,
        },
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines_file)

    res = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "harness" / "engine_build.py"),
            "build",
            "llama-sycl",
            "--build",
            "b12815",
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr

    calls = _docker_calls(log_path)
    assert any(
        c[:4] == ["run", "--rm", "--network=none", "--pull=never"]
        and any("/opt/intel/oneapi/setvars.sh" in arg for arg in c)
        for c in calls
    )

    recipes = engine_state.known_recipes(engines_file)
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    entry = lock["recipes"]["llama-sycl"]
    assert entry["active_build"] == "b12815"
    assert "b1" not in entry["builds"]
    assert entry["builds"]["b12815"]["local_tag"] == "a770-builder/llama-sycl:b12815"

    # Raw commit target preserves g<commit[:9]> when shallow clone prints build 1.
    raw_res = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "harness" / "engine_build.py"),
            "build",
            "llama-sycl",
            "--build",
            sha[:9],
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert raw_res.returncode == 0, raw_res.stdout + raw_res.stderr
    lock_after = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock_after is not None
    expected_raw_id = f"g{sha[:9]}"
    assert lock_after["recipes"]["llama-sycl"]["active_build"] == expected_raw_id
    assert "b12815" in lock_after["recipes"]["llama-sycl"]["builds"]


def test_8_vllm_default_tested_digest_pull_and_ca_refresh(tmp_path: Path):
    pinned_ref = f"intel/llm-scaler-vllm@{VLLM_TESTED_DIGEST}"
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        pull_map={
            pinned_ref: {
                "image_id": DIGEST_2,
                "vllm_version": "0.11.1",
                "compromised_ca": True,
                "repo_digests": [pinned_ref],
            }
        },
        refresh_cfg={"image_id": DIGEST_4, "compromised_ca": False},
    )
    env = _clean_env(tmp_path, bin_dir)

    res = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "build", "vllm", "--yes"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr

    calls = _docker_calls(log_path)
    assert ["pull", pinned_ref] in calls
    assert any(
        c[:4] == ["run", "--rm", "--network=none", "--pull=never"]
        and "python3" in c
        and "import vllm; print(vllm.__version__)" in c
        for c in calls
    )
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=engine_state.known_recipes())
    assert lock is not None
    entry = lock["recipes"]["vllm"]
    assert entry["active_build"] == "0.26.0-b2"
    assert "0.11.1" not in entry["builds"]
    b = entry["builds"]["0.26.0-b2"]
    assert b["ca_refreshed"] is True
    assert b["image_id"] == DIGEST_4
    assert b["base_digest"] == VLLM_TESTED_DIGEST
    assert b["engine_version"] == "0.11.1"


def test_vllm_update_refuses_a_moved_tag_before_pull(tmp_path: Path):
    upstream_ref = "intel/llm-scaler-vllm:0.26.0-b2"
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={upstream_ref: DIGEST_2},
        pull_map={
            f"intel/llm-scaler-vllm@{DIGEST_2}": {
                "image_id": DIGEST_3,
                "vllm_version": "9.9.9",
                "compromised_ca": False,
            }
        },
    )
    env = _clean_env(tmp_path, bin_dir)
    res = _run_engine(env, "update", "vllm", "--yes")
    assert res.returncode == 2, res.stdout + res.stderr
    assert DIGEST_2 in res.stderr
    assert VLLM_TESTED_DIGEST in res.stderr
    assert "local-build.sh engine build vllm --yes" in res.stderr
    assert "engine build vllm --build <tag> --yes" in res.stderr
    assert not any(call[:1] == ["pull"] for call in _docker_calls(log_path))
    assert not (Path(env["A770B_DATA"]) / "engines.lock.json").exists()


def test_vllm_update_records_the_tested_id_when_the_tag_digest_matches(tmp_path: Path):
    upstream_ref = "intel/llm-scaler-vllm:0.26.0-b2"
    pinned = f"intel/llm-scaler-vllm@{VLLM_TESTED_DIGEST}"
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={upstream_ref: VLLM_TESTED_DIGEST},
        pull_map={
            pinned: {
                "image_id": DIGEST_2,
                "vllm_version": "0.11.1",
                "compromised_ca": False,
                "repo_digests": [pinned],
            }
        },
    )
    env = _clean_env(tmp_path, bin_dir)
    res = _run_engine(env, "update", "vllm", "--yes")
    assert res.returncode == 0, res.stdout + res.stderr
    assert ["pull", pinned] in _docker_calls(log_path)
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=engine_state.known_recipes())
    assert lock is not None
    assert lock["recipes"]["vllm"]["active_build"] == "0.26.0-b2"
    assert lock["recipes"]["vllm"]["builds"]["0.26.0-b2"]["base_digest"] == VLLM_TESTED_DIGEST
    assert "9.9.9" not in lock["recipes"]["vllm"]["builds"]


def test_vllm_update_refuses_when_the_catalog_stores_no_digest():
    with pytest.raises(engine_build.EngineBuildError, match="engine build vllm --yes"):
        engine_build._refuse_moved_vllm_tested_tag(
            {"upstream": {"tag": "0.26.0-b2"}},
            DIGEST_1,
        )


def test_9_engine_update_idempotent_noop_when_active_digest_matches_locally(tmp_path: Path):
    upstream_ref = "ghcr.io/ggml-org/llama.cpp:full-vulkan"
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={upstream_ref: DIGEST_1},
        initial_images={DIGEST_2: {"image_id": DIGEST_2}},
    )
    env = _clean_env(tmp_path, bin_dir)
    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        env["A770B_DATA"],
        lambda d: {
            **d,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b12855",
                    "builds": {
                        "b12855": {
                            "channel": "latest",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": False,
                            "image_id": DIGEST_2,
                            "base_digest": DIGEST_1,
                            "local_tag": "a770-builder/llama-vulkan:b12855",
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )
    lock_before = (Path(env["A770B_DATA"]) / "engines.lock.json").read_text(encoding="utf-8")

    res = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "update", "llama-vulkan", "--yes"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert f"✓ llama-vulkan is already up to date (b12855, {DIGEST_1})" in res.stdout
    calls = _docker_calls(log_path)
    assert not any(c[:1] == ["pull"] for c in calls)
    assert (Path(env["A770B_DATA"]) / "engines.lock.json").read_text(encoding="utf-8") == lock_before


def test_10_engine_update_upgrades_and_preserves_prior_builds(tmp_path: Path):
    upstream_ref = "ghcr.io/ggml-org/llama.cpp:full-vulkan"
    pinned_new = f"ghcr.io/ggml-org/llama.cpp@{DIGEST_2}"
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={upstream_ref: DIGEST_2},
        pull_map={
            pinned_new: {
                "image_id": DIGEST_3,
                "llama_version": "version: 1.1.0-dev (build 12900, commit abcdef123)",
                "compromised_ca": False,
            }
        },
        initial_images={DIGEST_5: {"image_id": DIGEST_5}},
    )
    env = _clean_env(tmp_path, bin_dir)
    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        env["A770B_DATA"],
        lambda d: {
            **d,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "b11870",
                    "builds": {
                        "b11870": {
                            "channel": "tested",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": False,
                            "image_id": DIGEST_5,
                            "base_digest": DIGEST_1,
                            "local_tag": "a770-builder/llama-vulkan:b11870",
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )

    res = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), "update", "llama-vulkan", "--yes"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert ["pull", pinned_new] in _docker_calls(log_path)

    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    entry = lock["recipes"]["llama-vulkan"]
    assert entry["active_build"] == "b12900"
    assert set(entry["builds"]) == {"b11870", "b12900"}
    assert entry["builds"]["b11870"]["image_id"] == DIGEST_5
    assert entry["builds"]["b12900"]["image_id"] == DIGEST_3


@pytest.mark.parametrize("recipe", ["unknown-engine"])
@pytest.mark.parametrize("subcmd", ["build", "update"])
def test_11_deferred_byo_and_unknown_recipes_fail_closed(tmp_path: Path, recipe: str, subcmd: str):
    bin_dir, log_path, _, _ = _setup_fake_docker(tmp_path)
    env = _clean_env(tmp_path, bin_dir)
    res = subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), subcmd, recipe, "--yes"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2
    assert _docker_calls(log_path) == []
    if recipe == "unknown-engine":
        assert "unknown engine recipe" in res.stderr
    else:
        assert "bring-your-own / deferred" in res.stderr


def test_12_registry_v2_manifest_fallback_with_401_bearer_and_https_realm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI required for local TLS ThreadingHTTPServer test")

    cert_file = tmp_path / "cert.pem"
    key_file = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )

    seen_auth: list[str] = []
    manifest_bytes = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json"}'

    body_digest = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
    state_box = {"mode": "head_digest", "port": 0}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/token"):
                payload = json.dumps({"token": "anon-tok-123"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path == "/v2/org/img/manifests/latest":
                auth = self.headers.get("Authorization", "")
                seen_auth.append(f"GET:{auth}")
                if auth != "Bearer anon-tok-123":
                    self.send_response(401)
                    realm = (
                        f"http://127.0.0.1:{state_box['port']}/token"
                        if state_box["mode"] == "http_realm"
                        else f"https://127.0.0.1:{state_box['port']}/token"
                    )
                    self.send_header(
                        "WWW-Authenticate",
                        f'Bearer realm="{realm}",service="reg",scope="repository:org/img:pull"',
                    )
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(manifest_bytes)))
                self.end_headers()
                self.wfile.write(manifest_bytes)
                return
            self.send_response(404)
            self.end_headers()

        def do_HEAD(self):  # noqa: N802
            if self.path != "/v2/org/img/manifests/latest":
                self.send_response(404)
                self.end_headers()
                return
            auth = self.headers.get("Authorization", "")
            seen_auth.append(f"HEAD:{auth}")
            if auth != "Bearer anon-tok-123":
                self.send_response(401)
                realm = (
                    f"http://127.0.0.1:{state_box['port']}/token"
                    if state_box["mode"] == "http_realm"
                    else f"https://127.0.0.1:{state_box['port']}/token"
                )
                self.send_header(
                    "WWW-Authenticate",
                    f'Bearer realm="{realm}",service="reg",scope="repository:org/img:pull"',
                )
                self.end_headers()
                return
            if state_box["mode"] == "get_body_sha":
                self.send_response(405)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Docker-Content-Digest", DIGEST_1)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    state_box["port"] = port

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("SSL_CERT_FILE", str(cert_file))
        bin_dir, _, _, _ = _setup_fake_docker(tmp_path, buildx_fail=True)
        docker_exe = str(bin_dir / "docker")
        ref = f"127.0.0.1:{port}/org/img:latest"

        # 1. HEAD with 401 Bearer challenge -> Docker-Content-Digest.
        got = engine_build.resolve_manifest_digest(ref, docker_bin=docker_exe)
        assert got == f"127.0.0.1:{port}/org/img@{DIGEST_1}"
        assert "HEAD:Bearer anon-tok-123" in seen_auth

        # 2. HEAD 405 -> GET fallback hashing raw manifest bytes.
        seen_auth.clear()
        state_box["mode"] = "get_body_sha"
        got_body = engine_build.resolve_manifest_digest(ref, docker_bin=docker_exe)
        assert got_body == f"127.0.0.1:{port}/org/img@{body_digest}"
        assert "GET:Bearer anon-tok-123" in seen_auth

        # 3. Non-HTTPS Bearer realm is strictly refused.
        state_box["mode"] = "http_realm"
        with pytest.raises(engine_build.EngineBuildError, match="non-HTTPS"):
            engine_build.resolve_manifest_digest(ref, docker_bin=docker_exe)
    finally:
        server.shutdown()
        server.server_close()


def test_13_parse_llama_version_matrix():
    assert engine_build.parse_llama_version(
        "version: 1.1.0-dev (build 12855, commit 9a278b02b)\n"
    ) == ("b12855", "9a278b02b")

    with_warnings = (
        "WARNING: radv/vulkan driver note\n"
        "ggml_vulkan: 0 = Intel(R) Arc(tm)\n"
        "version: 10805 (86b351fd6)\n"
    )
    assert engine_build.parse_llama_version(with_warnings) == ("b10805", "86b351fd6")

    for bad in ("", "no version here", "version: 0 (86b351fd6)", "version: abc (xyz)"):
        with pytest.raises(engine_build.EngineBuildError):
            engine_build.parse_llama_version(bad)


def test_14_end_to_end_local_build_engine_cli_and_serve_compose_gate(tmp_path: Path):
    upstream_ref = "ghcr.io/ggml-org/llama.cpp:full-vulkan"
    pinned_ref = f"ghcr.io/ggml-org/llama.cpp@{DIGEST_1}"
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={upstream_ref: DIGEST_1},
        pull_map={
            pinned_ref: {
                "image_id": DIGEST_2,
                "llama_version": "version: 1.1.0-dev (build 12855, commit 9a278b02b)",
                "compromised_ca": False,
            }
        },
    )
    env = _clean_env(tmp_path, bin_dir)
    data_dir = Path(env["A770B_DATA"])

    # Offline --plan and list --json through local-build.sh must not create A770B_DATA.
    plan = subprocess.run(
        ["bash", str(LOCAL_BUILD_SH), "engine", "build", "llama-vulkan", "--plan"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert plan.returncode == 0, plan.stderr
    assert not data_dir.exists()

    # Build via local-build.sh engine build llama-vulkan --yes.
    built = subprocess.run(
        ["bash", str(LOCAL_BUILD_SH), "engine", "build", "llama-vulkan", "--yes"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    assert (data_dir / "engines.lock.json").is_file()

    # Inspect via local-build.sh engine list --json.
    listed = subprocess.run(
        ["bash", str(LOCAL_BUILD_SH), "engine", "list", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert listed.returncode == 0, listed.stderr
    list_doc = json.loads(listed.stdout)
    assert list_doc["recipes"]["llama-vulkan"]["active_build"] == "b12855"
    assert list_doc["recipes"]["llama-vulkan"]["active_image_id"] == DIGEST_2
    assert list_doc["recipes"]["llama-vulkan"]["active_present"] is True

    # serve_compose.sh gate resolves image directly from engines.lock.json.
    gate_env = dict(
        env,
        A770B_SERVE="compose",
        A770B_SERVED_BACKEND="vulkan",
        A770B_COMPOSE_FILE=str(ROOT / "compose" / "a770-vulkan.yaml"),
        A770B_COMPOSE_ENV_FILE="/nonexistent",
        A770B_PROFILES_FILE="",
        A770B_CARD="",
    )
    gate = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "gate"],
        env=gate_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert gate.returncode == 0, gate.stderr
    assert gate.stdout.strip() == DIGEST_2
    assert any(c[:1] == ["pull"] for c in _docker_calls(log_path))


_ENGINE_USAGE = (
    "engine (list [--json] | build <recipe> [--build tested|latest|<n>] "
    "[--sycl-target <t>] [--yes] [--plan] | update <recipe> "
    "[--sycl-target <t>] [--yes] [--plan])"
)


def test_usage_line_groups_engine_subcommands():
    text = LOCAL_BUILD_SH.read_text(encoding="utf-8")
    usage_lines = [ln for ln in text.splitlines() if "usage: local-build.sh" in ln]
    assert len(usage_lines) == 1
    assert "qualify start" in usage_lines[0]
    assert _ENGINE_USAGE in usage_lines[0]
    assert _ENGINE_USAGE in text.splitlines()[7]
    serve = SERVE_COMPOSE_SH.read_text(encoding="utf-8")
    assert "The SGLang image is not built here" not in serve
    assert "engine build sglang" in serve


def test_resolve_manifest_digest_timeout_falls_back_to_registry(monkeypatch: pytest.MonkeyPatch):
    calls = {"buildx": 0}

    def _boom(argv, **_kwargs):
        calls["buildx"] += 1
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

    monkeypatch.setattr(engine_build, "_resolve_executable", lambda *_a, **_k: "/bin/docker")
    monkeypatch.setattr(engine_build, "_run", _boom)
    monkeypatch.setattr(
        engine_build,
        "_registry_v2_resolve_digest",
        lambda repo, tag, timeout_s=20: f"{repo}@sha256:{'ab' * 32}",
    )
    got = engine_build.resolve_manifest_digest("example.invalid/org/img:1.2")
    assert got == "example.invalid/org/img@sha256:" + ("ab" * 32)
    assert calls["buildx"] == 1

    def _fail_reg(repo, tag, timeout_s=20):
        raise engine_build.EngineBuildError(f"registry down for {repo}:{tag}")

    monkeypatch.setattr(engine_build, "_registry_v2_resolve_digest", _fail_reg)
    with pytest.raises(engine_build.EngineBuildError, match="registry down"):
        engine_build.resolve_manifest_digest("example.invalid/org/img:1.2")


def test_pulled_llama_tested_build_or_commit_mismatch_fails_closed(tmp_path: Path):
    cases = (
        (
            "llama-vulkan",
            "b12855",
            "ghcr.io/ggml-org/llama.cpp:full-vulkan-b12855",
            "version: 1.1.0-dev (build 99999, commit 9a278b02b)",
            "b99999",
        ),
        (
            "llama-vulkan",
            "b12855",
            "ghcr.io/ggml-org/llama.cpp:full-vulkan-b12855",
            "version: 1.1.0-dev (build 12855, commit deadbeef1)",
            "deadbeef1",
        ),
        (
            "llama-sycl",
            "b11870",
            "ghcr.io/ggml-org/llama.cpp@sha256:"
            "b763b3587a8fd40f7575d8a12b38071cc2ed8a88086925e6936da7727723412f",
            "version: 1.1.0-dev (build 12855, commit 9a278b02b)",
            "b12855",
        ),
    )
    for recipe, target, upstream_ref, version, needle in cases:
        case_dir = tmp_path / f"{recipe}-{needle}"
        case_dir.mkdir()
        pinned_ref = (
            upstream_ref
            if "@sha256:" in upstream_ref
            else f"ghcr.io/ggml-org/llama.cpp@{DIGEST_1}"
        )
        bin_dir, log_path, _, _ = _setup_fake_docker(
            case_dir,
            manifests={upstream_ref: DIGEST_1},
            pull_map={
                pinned_ref: {
                    "image_id": DIGEST_2,
                    "llama_version": version,
                    "compromised_ca": False,
                }
            },
        )
        env = _clean_env(case_dir, bin_dir)
        res = subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "harness" / "engine_build.py"),
                "build",
                recipe,
                "--build",
                target,
                "--yes",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 2, res.stdout + res.stderr
        assert needle in res.stderr
        assert target in res.stderr
        assert "--build <commit>" in res.stderr
        assert not (Path(env["A770B_DATA"]) / "engines.lock.json").exists()
        assert not any(c[:1] == ["tag"] for c in _docker_calls(log_path))


def test_pin_refuses_unpinned_syntax_and_run_mount_from():
    digest = "sha256:" + ("a" * 64)
    pinned_syntax = f"docker/dockerfile@{digest}"
    kept = engine_build.pin_dockerfile_bases(
        f"# syntax={pinned_syntax}\nFROM scratch\n",
        lambda ref: ref,
    )
    assert f"# syntax={pinned_syntax}" in kept

    with pytest.raises(engine_build.EngineBuildError, match="parser directive"):
        engine_build.pin_dockerfile_bases(
            "# syntax=docker/dockerfile:1\nFROM scratch\n",
            lambda ref: ref,
        )
    with pytest.raises(engine_build.EngineBuildError, match="parser directive"):
        engine_build.pin_dockerfile_bases(
            "# SYNTAX=docker/dockerfile:1\nFROM scratch\n",
            lambda ref: ref,
        )

    def _resolve(ref: str) -> str:
        if ref == "ubuntu:24.04":
            return f"ubuntu@{digest}"
        raise AssertionError(ref)

    with pytest.raises(engine_build.EngineBuildError, match="RUN --mount"):
        engine_build.pin_dockerfile_bases(
            "FROM ubuntu:24.04\n"
            "RUN --mount=type=cache,from=ubuntu:24.04,target=/c echo hi\n",
            _resolve,
        )

    allowed = engine_build.pin_dockerfile_bases(
        "FROM ubuntu:24.04 AS build\n"
        "RUN --mount=type=bind,from=build,source=/a,target=/b echo ok\n"
        f"RUN --mount=type=cache,from=ubuntu@{digest} echo ok\n"
        "RUN --mount=type=bind,from=0,source=/a,target=/b echo n\n",
        _resolve,
    )
    assert f"FROM ubuntu@{digest} AS build" in allowed
    assert "from=build" in allowed
    assert f"from=ubuntu@{digest}" in allowed
    assert "from=0" in allowed


def test_serve_gate_isolates_config_and_marker_is_in_serve_compose(monkeypatch):
    captured: dict = {}

    def _fake_run(argv, env=None, **_kwargs):
        captured["argv"] = argv
        captured["env"] = env
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(engine_build, "_run", _fake_run)
    engine_build._run_serve_gate(
        project_root=ROOT,
        data_dir=Path("/tmp/engine-gate-data"),
        docker_bin="docker",
        backend="vulkan",
        image_var="A770B_LLAMA_IMAGE",
        candidate_ref=DIGEST_1,
        env={
            "PATH": "/bin",
            "HOME": "/tmp/engine-gate-home",
            "A770B_VLLM_IMAGE": "should-not-leak",
            "XDG_CONFIG_HOME": "/tmp/real-xdg",
        },
    )
    gate_env = captured["env"]
    assert gate_env["XDG_CONFIG_HOME"] == "/nonexistent"
    assert gate_env["A770B_LLAMA_IMAGE"] == DIGEST_1
    assert gate_env["A770B_VLLM_IMAGE"] == ""
    assert gate_env["A770B_SGLANG_IMAGE"] == ""
    assert "should-not-leak" not in gate_env.values()
    assert engine_build._EMSIG_GATE_MARKER in SERVE_COMPOSE_SH.read_text(encoding="utf-8")


def test_corrupt_lock_with_yes_aborts_before_docker_git_or_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data = tmp_path / "data"
    data.mkdir()
    (data / "engines.lock.json").write_text("{corrupt", encoding="utf-8")
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    calls: list[str] = []

    def _forbid(name: str):
        def _inner(*_args, **_kwargs):
            calls.append(name)
            raise AssertionError(f"unexpected {name}")

        return _inner

    monkeypatch.setattr(engine_build, "_run", _forbid("docker"))
    monkeypatch.setattr(engine_build, "resolve_manifest_digest", _forbid("digest"))
    monkeypatch.setattr(engine_build, "_build_from_pinned_commit", _forbid("git"))
    monkeypatch.setattr(engine_build, "_build_https_opener", _forbid("http"))
    env = {"PATH": "/usr/bin", "HOME": str(tmp_path)}
    for build_arg in (None, "a" * 40):
        calls.clear()
        with pytest.raises(engine_state.EngineLockError):
            engine_build.run_build(
                "llama-vulkan",
                build_arg=build_arg,
                yes=True,
                project_root=ROOT,
                data_dir=data,
                docker_bin=str(docker),
                env=env,
            )
        assert calls == []
    calls.clear()
    with pytest.raises(engine_state.EngineLockError):
        engine_build.run_update(
            "llama-vulkan",
            yes=True,
            project_root=ROOT,
            data_dir=data,
            docker_bin=str(docker),
            env=env,
        )
    assert calls == []

    cli_root = tmp_path / "cli"
    cli_root.mkdir()
    bin_dir, log_path, _, _ = _setup_fake_docker(cli_root)
    cli_env = _clean_env(tmp_path / "cli", bin_dir)
    cli_data = Path(cli_env["A770B_DATA"])
    cli_data.mkdir(parents=True)
    (cli_data / "engines.lock.json").write_text("{corrupt", encoding="utf-8")
    for args in (
        ["build", "llama-vulkan", "--yes"],
        ["update", "llama-vulkan", "--yes"],
        ["build", "llama-vulkan", "--build", "a" * 40, "--yes"],
    ):
        log_path.write_text("", encoding="utf-8")
        res = subprocess.run(
            [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), *args],
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 2, res.stdout + res.stderr
        assert "engines.lock.json" in res.stderr
        assert _docker_calls(log_path) == []


def test_dockerfile_path_escaping_source_tree_is_refused(tmp_path: Path):
    """Schema rejects a `..` dockerfile path. A committed symlink can still escape."""
    outside = tmp_path / "outside.Dockerfile"
    outside.write_text("FROM scratch\n", encoding="utf-8")
    work = tmp_path / "git-work"
    bare = tmp_path / "llama.cpp.git"
    devops = work / ".devops"
    devops.mkdir(parents=True)
    (devops / "escape.Dockerfile").symlink_to(outside)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(
        ["git", "init", "-b", "main", str(work)], check=True, env=git_env, capture_output=True
    )
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, env=git_env, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "link"],
        check=True,
        env=git_env,
        capture_output=True,
    )
    sha = subprocess.check_output(
        ["git", "-C", str(work), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(
        ["git", "clone", "--bare", str(work), str(bare)], check=True, capture_output=True
    )

    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    catalog["recipes"]["llama-vulkan"]["upstream"]["git_url"] = f"file://{bare}"
    catalog["recipes"]["llama-vulkan"]["upstream"]["dockerfile"] = ".devops/escape.Dockerfile"
    engines_file = tmp_path / "engines.json"
    engines_file.write_text(json.dumps(catalog), encoding="utf-8")
    bin_dir, log_path, _, _ = _setup_fake_docker(tmp_path)
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines_file)
    res = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "harness" / "engine_build.py"),
            "build",
            "llama-vulkan",
            "--build",
            sha,
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "escapes source tree" in res.stderr
    assert _docker_calls(log_path) == []


def test_non_https_redirect_is_refused():
    handler = engine_build._HttpsOnlyRedirectHandler()
    req = engine_build.urllib.request.Request("https://registry.example/v2/org/img/manifests/latest")
    with pytest.raises(engine_build.EngineBuildError, match="non-HTTPS redirect"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://registry.example/moved")
    moved = handler.redirect_request(
        req, None, 302, "Found", {}, "https://registry.example/v2/other"
    )
    assert moved is not None
    assert moved.get_full_url().startswith("https://")


def test_update_after_source_build_upgrades_without_base_digest(tmp_path: Path):
    upstream_ref = "ghcr.io/ggml-org/llama.cpp:full-vulkan"
    pinned_new = f"ghcr.io/ggml-org/llama.cpp@{DIGEST_2}"
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={upstream_ref: DIGEST_2},
        pull_map={
            pinned_new: {
                "image_id": DIGEST_3,
                "llama_version": "version: 1.1.0-dev (build 12900, commit abcdef123)",
                "compromised_ca": False,
            }
        },
        initial_images={DIGEST_5: {"image_id": DIGEST_5}},
    )
    env = _clean_env(tmp_path, bin_dir)
    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        env["A770B_DATA"],
        lambda d: {
            **d,
            "recipes": {
                "llama-vulkan": {
                    "active_build": "g86b351fd6",
                    "builds": {
                        "g86b351fd6": {
                            "channel": "byo",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": False,
                            "image_id": DIGEST_5,
                            "commit": "86b351fd6",
                            "local_tag": "a770-builder/llama-vulkan:g86b351fd6",
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )
    res = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "harness" / "engine_build.py"),
            "update",
            "llama-vulkan",
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "already up to date" not in res.stdout
    assert ["pull", pinned_new] in _docker_calls(log_path)
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    entry = lock["recipes"]["llama-vulkan"]
    assert entry["active_build"] == "b12900"
    assert entry["builds"]["g86b351fd6"]["image_id"] == DIGEST_5
    assert "base_digest" not in entry["builds"]["g86b351fd6"]
    assert entry["builds"]["b12900"]["base_digest"] == DIGEST_2


def test_git_schemes_refused_before_clone(tmp_path: Path):
    joined = " ".join(engine_build.GIT_SAFE_FLAGS)
    assert "-c protocol.allow=never" in joined
    assert "-c protocol.https.allow=always" in joined
    assert "-c protocol.file.allow=always" in joined
    assert engine_build._repo_url("ggml-org/llama.cpp") == "https://github.com/ggml-org/llama.cpp.git"
    assert engine_build._repo_url("https://github.com/ggml-org/llama.cpp.git").endswith(".git")
    assert engine_build._repo_url("file:///tmp/repo.git") == "file:///tmp/repo.git"
    assert engine_build._repo_url("/tmp/repo.git") == "/tmp/repo.git"
    assert engine_build._source_repo_url({"repo": "ggml-org/llama.cpp"}).startswith("https://")

    for bad in (
        "ssh://git@github.com/org/repo.git",
        "git://github.com/org/repo.git",
        "ext::sh",
        "git@github.com:org/repo.git",
        "http://github.com/org/repo.git",
        "-n",
    ):
        with pytest.raises(engine_build.EngineBuildError):
            engine_build._repo_url(bad)
        with pytest.raises(engine_build.EngineBuildError):
            engine_build._source_repo_url({"git_url": bad})

    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    catalog["recipes"]["llama-vulkan"]["upstream"]["git_url"] = "ssh://git@github.com/ggml-org/llama.cpp.git"
    engines_file = tmp_path / "engines.json"
    engines_file.write_text(json.dumps(catalog), encoding="utf-8")
    bin_dir, log_path, _, _ = _setup_fake_docker(tmp_path)
    git_log = tmp_path / "git.calls"
    _write_exec(
        bin_dir / "git",
        f"#!/bin/sh\necho \"$@\" >> {git_log}\nexit 0\n",
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines_file)
    res = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "harness" / "engine_build.py"),
            "build",
            "llama-vulkan",
            "--build",
            "a" * 40,
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "ssh://" in res.stderr
    assert not git_log.exists()
    assert _docker_calls(log_path) == []


EXL3_FROM = (
    "FROM intel/llm-scaler-vllm:0.26.0-b2"
    "@sha256:52218ad85513ab6686d4c090c83c2bd8c5b02423c63aa4dabd41837fe641fe3b\n"
)
_OFFLOAD_REL = "qwen3.8-flash-next/b70-offload"


def _git_identity() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }


def _create_bare_repo(tmp_path: Path, name: str, files: dict[str, str]) -> tuple[Path, str]:
    work = tmp_path / f"{name}-work"
    bare = tmp_path / f"{name}.git"
    work.mkdir()
    git_env = _git_identity()
    subprocess.run(
        ["git", "init", "-b", "main", str(work)],
        check=True,
        env=git_env,
        capture_output=True,
    )
    for rel, text in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, env=git_env, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "init"],
        check=True,
        env=git_env,
        capture_output=True,
    )
    sha = subprocess.check_output(
        ["git", "-C", str(work), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(
        ["git", "clone", "--bare", str(work), str(bare)],
        check=True,
        capture_output=True,
    )
    return bare, sha


def _write_catalog(tmp_path: Path, mutate) -> Path:
    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    mutate(catalog)
    path = tmp_path / "engines.json"
    path.write_text(json.dumps(catalog), encoding="utf-8")
    return path


def _run_engine(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(ROOT / "harness" / "engine_build.py"), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_vllm_exl3_pinned_from_is_unchanged_and_build_records_version(tmp_path: Path):
    seen: list[str] = []

    def _refuse(ref: str) -> str:
        seen.append(ref)
        raise AssertionError(ref)

    assert engine_build.pin_dockerfile_bases(EXL3_FROM, _refuse) == EXL3_FROM
    assert seen == []
    pinned_base = "intel/llm-scaler-vllm@" + VLLM_TESTED_DIGEST
    assert (
        engine_build._mapped_base_ref(
            "intel/llm-scaler-vllm:0.26.0-b2",
            "intel/llm-scaler-vllm",
            "0.26.0-b2",
            pinned_base,
        )
        == pinned_base
    )
    assert (
        engine_build._mapped_base_ref(
            "intel/llm-scaler-vllm",
            "intel/llm-scaler-vllm",
            "0.26.0-b2",
            pinned_base,
        )
        == pinned_base
    )

    bare, sha = _create_bare_repo(tmp_path, "exl3", {"docker/Dockerfile": EXL3_FROM})
    engines = _write_catalog(
        tmp_path,
        lambda cat: cat["recipes"]["vllm-exl3"]["upstream"].update(
            {"git_url": f"file://{bare}", "commit": sha}
        ),
    )
    bin_dir, log_path, _, captured = _setup_fake_docker(
        tmp_path,
        source_build_cfg={
            "image_id": DIGEST_3,
            "vllm_version": "0.11.1",
            "compromised_ca": True,
        },
        refresh_cfg={"image_id": DIGEST_4, "compromised_ca": False},
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines)
    res = _run_engine(env, "build", "vllm-exl3", "--yes")
    assert res.returncode == 0, res.stdout + res.stderr
    assert captured.read_text(encoding="utf-8") == EXL3_FROM
    calls = _docker_calls(log_path)
    assert any("import vllm, exl3xpu" in " ".join(call) for call in calls)
    assert any(arg.endswith("-ca") and ":tmp-" in arg for call in calls for arg in call)
    recipes = engine_state.known_recipes(engines)
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    entry = lock["recipes"]["vllm-exl3"]
    assert entry["active_build"] == "0.26.0-b2-15ded2f"
    built = entry["builds"]["0.26.0-b2-15ded2f"]
    assert built["channel"] == "tested"
    assert built["engine_version"] == "0.11.1"
    assert built["commit"] == sha
    assert built["base_digest"] == VLLM_TESTED_DIGEST
    assert built["ca_refreshed"] is True
    assert built["image_id"] == DIGEST_4
    assert "A770B_VLLM_IMAGE" in res.stdout

    byo = engine_state.resolve_image(
        "vllm",
        data_dir=env["A770B_DATA"],
        row_recipe="vllm-exl3",
        env={"A770B_VLLM_IMAGE": "example.invalid/vllm:byo"},
        engines_file=engines,
    )
    assert byo["source"] == "env"
    assert byo["image"] == "example.invalid/vllm:byo"
    locked = engine_state.resolve_image(
        "vllm",
        data_dir=env["A770B_DATA"],
        row_recipe="vllm-exl3",
        env={},
        engines_file=engines,
    )
    assert locked["source"] == "lock"
    assert locked["image"] == DIGEST_4

    log_path.write_text("", encoding="utf-8")
    updated = _run_engine(env, "update", "vllm-exl3", "--yes")
    assert updated.returncode == 0, updated.stdout + updated.stderr
    assert "✓ vllm-exl3 is already up to date" in updated.stdout
    assert not any(call[:1] == ["build"] for call in _docker_calls(log_path))


def test_vllm_exl3_byo_commit_latest_and_probe_failure(tmp_path: Path):
    # The file pins a digest that is neither the catalog pin nor the fake
    # registry digest, so recording either of those would be a digest the
    # image was not built from.
    other_from = f"FROM intel/llm-scaler-vllm:0.26.0-b2@{DIGEST_5}\n"
    bare, sha = _create_bare_repo(
        tmp_path, "exl3", {"docker/Dockerfile": other_from + "RUN true\n"}
    )
    engines = _write_catalog(
        tmp_path,
        lambda cat: cat["recipes"]["vllm-exl3"]["upstream"].update({"git_url": f"file://{bare}"}),
    )
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        manifests={"intel/llm-scaler-vllm:0.26.0-b2": DIGEST_1},
        source_build_cfg={"image_id": DIGEST_3, "vllm_version": "0.26.0", "probe_fail": True},
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines)

    planned_latest = _run_engine(env, "build", "vllm-exl3", "--build", "latest", "--plan")
    assert planned_latest.returncode == 0, planned_latest.stderr
    assert "pinned final FROM" in planned_latest.stdout
    assert "already-pinned FROM is not rewritten" in planned_latest.stdout
    assert "resolve HEAD and base digest" not in planned_latest.stdout
    assert "base_image:      final external FROM" in planned_latest.stdout
    planned_commit = _run_engine(env, "build", "vllm-exl3", "--build", sha, "--plan")
    assert planned_commit.returncode == 0, planned_commit.stderr
    assert "already-pinned FROM is not rewritten" in planned_commit.stdout
    assert "base_image:      final external FROM" in planned_commit.stdout

    failed = _run_engine(env, "build", "vllm-exl3", "--build", sha, "--yes")
    assert failed.returncode == 2, failed.stdout + failed.stderr
    assert "probe failed" in failed.stderr
    assert any(call[:1] == ["rmi"] and call[-1].endswith("-raw") for call in _docker_calls(log_path))
    assert not (Path(env["A770B_DATA"]) / "engines.lock.json").exists()

    bin_dir, log_path, _, captured = _setup_fake_docker(
        tmp_path,
        manifests={"intel/llm-scaler-vllm:0.26.0-b2": DIGEST_1},
        source_build_cfg={"image_id": DIGEST_3, "vllm_version": "0.26.0"},
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines)
    byo = _run_engine(env, "build", "vllm-exl3", "--build", sha, "--yes")
    assert byo.returncode == 0, byo.stdout + byo.stderr
    build_id = f"0.26.0-b2-{sha[:7].lower()}"
    recipes = engine_state.known_recipes(engines)
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    assert lock["recipes"]["vllm-exl3"]["active_build"] == build_id
    assert lock["recipes"]["vllm-exl3"]["builds"][build_id]["channel"] == "byo"
    assert lock["recipes"]["vllm-exl3"]["builds"][build_id]["commit"] == sha
    assert lock["recipes"]["vllm-exl3"]["builds"][build_id]["base_digest"] == DIGEST_5
    built_df = captured.read_text(encoding="utf-8")
    assert f"intel/llm-scaler-vllm:0.26.0-b2@{DIGEST_5}" in built_df
    assert VLLM_TESTED_DIGEST not in built_df
    assert DIGEST_1 not in built_df

    latest = _run_engine(env, "build", "vllm-exl3", "--build", "latest", "--yes")
    assert latest.returncode == 0, latest.stdout + latest.stderr
    latest_id = f"0.26.0-b2-{sha[:7].lower()}"
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    assert lock["recipes"]["vllm-exl3"]["builds"][latest_id]["channel"] == "latest"
    assert lock["recipes"]["vllm-exl3"]["builds"][latest_id]["base_digest"] == DIGEST_5


def _sglang_trees(tmp_path: Path) -> tuple[Path, str, Path, str]:
    off = _OFFLOAD_REL
    qwen_files = {
        f"{off}/plugin/sglang_plugin.tier.py": "plugin\n",
        f"{off}/plugin/exl3xpu/nvtier.py": "nv\n",
        f"{off}/plugin/exl3xpu/moe_offload.py": "moe\n",
        f"{off}/plugin/exl3xpu/exact_miss.py": "miss\n",
        f"{off}/kernels/moe-a8/build.sh": "#!/bin/sh\nexit 0\n",
        f"{off}/kernels/n107-qsa/csrc/build_sycl.sh": "#!/bin/sh\nexit 0\n",
        f"{off}/kernels/n107-qsa/qsa_xpu_base.py": "base\n",
        f"{off}/kernels/n107-qsa/qsa_xpu_overlay.py": "overlay\n",
        f"{off}/kernels/n107-hc/hc_xpu.py": "hc\n",
    }
    trellis_files = {
        "xpu/scripts/build_ext.sh": "#!/bin/sh\nexit 0\n",
        "xpu/scripts/build_moe.sh": "#!/bin/sh\nexit 0\n",
        "xpu/scripts/build_ngram_nvme.sh": "#!/bin/sh\nexit 0\n",
        "xpu/exl3xpu/qsa_xpu.py": "stock\n",
        "core/pyproject.toml": "[project]\nname = 'core'\n",
        "xpu/pyproject.toml": "[project]\nname = 'xpu'\n",
    }
    trellis, trellis_sha = _create_bare_repo(tmp_path, "trellis", trellis_files)
    qwen, qwen_sha = _create_bare_repo(tmp_path, "qwen", qwen_files)
    return trellis, trellis_sha, qwen, qwen_sha


def test_sglang_build_stages_overlay_and_keeps_byo_precedence(tmp_path: Path):
    trellis, trellis_sha, qwen, qwen_sha = _sglang_trees(tmp_path)
    engines = _write_catalog(
        tmp_path,
        lambda cat: cat["recipes"]["sglang"]["upstream"].update(
            {
                "plugin_repo": f"file://{trellis}",
                "plugin_commit": trellis_sha,
                "offload_repo": f"file://{qwen}",
                "offload_commit": qwen_sha,
            }
        ),
    )
    bin_dir, log_path, _, captured = _setup_fake_docker(
        tmp_path,
        source_build_cfg={
            "image_id": DIGEST_3,
            "sglang_version": "0.5.20",
            "compromised_ca": True,
        },
        refresh_cfg={"image_id": DIGEST_4, "compromised_ca": False},
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines)

    refused = _run_engine(env, "build", "sglang", "--sycl-target", "bad target", "--plan")
    assert refused.returncode == 2
    assert _docker_calls(log_path) == []
    assert not Path(env["A770B_DATA"]).exists()

    planned = _run_engine(env, "build", "sglang", "--plan")
    assert planned.returncode == 0, planned.stderr
    assert "sycl_target:     spir64" in planned.stdout
    assert "build_sycl.sh only" in planned.stdout
    assert "moe-a8/build.sh stays spir64" in planned.stdout
    assert "does not git fetch" in planned.stdout
    assert "~35 GB" in planned.stdout

    built = _run_engine(env, "build", "sglang", "--sycl-target", "spir64", "--yes")
    assert built.returncode == 0, built.stdout + built.stderr
    text = captured.read_text(encoding="utf-8")
    for needle in (
        "FROM lmsysorg/sglang@sha256:e4e10d66de374e6e8cc88136e8dbfc3182787070df8a48e581fb007cc7a51c36",
        "COPY trellis-serve /opt/trellis-serve",
        f"COPY qwen-serve/{_OFFLOAD_REL} /opt/qwen-b70",
        "libavutil58",
        "onednn==2026.0.0",
        "EXL3_OUT=$X/_C_sgl.so",
        "EXL3_MOE_OUT=$X/_moe_sgl.so",
        "-march=native",
        "libdnnl.so",
        "-e core -e xpu",
        "sglang.srt.plugins",
        "EXL3_LIB=/opt/trellis-serve/xpu/exl3xpu/_C_sgl.so",
        "TORCHINDUCTOR_COMPILE_THREADS=1",
        "kernels/moe-a8/build.sh",
        "MOE_EXACT=1",
        "test -s /opt/qwen-b70/kernels/moe-a8/_moe_a8x.so",
        'N108_TARGETS="${SYCL_TARGET}"',
        "kernels/n107-qsa/csrc/build_sycl.sh",
        "exact_miss.py",
        "qsa_xpu_overlay.py",
        "/opt/sglang-overlay/qsa_xpu.py",
        "plugin/sglang_plugin.tier.py",
        "plugin/exl3xpu/moe_offload.py",
        "SHELL",
        "torch.ops.load_library(os.environ['EXL3_LIB'])",
        "torch.ops.load_library(os.environ['EXL3_MOE_LIB'])",
        "exl3xpu_ngram_nvme.so",
        "EXL3_MOE_LIB=/opt/qwen-b70/kernels/moe-a8/_moe_a8.so",
        "torch.ops.load_library('/opt/qwen-b70/kernels/n107-qsa/build/qsa_row_sycl.so')",
        "exl3xpu libraries load",
        "qwen-b70 libraries load",
        "import exl3xpu.nvtier as n",
        "_async_step_admit",
    ):
        assert needle in text, needle
    copy_at = text.index("cp /opt/qwen-b70/plugin/exl3xpu/nvtier.py $P/nvtier.py")
    assert text.index("import exl3xpu.nvtier as n") > copy_at
    doc = engine_build._sglang_dockerfile.__doc__ or ""
    assert "does not fetch" not in doc
    assert "_moe_a8x.so" in doc
    assert "not built" not in doc
    assert "EXL3_EXACT_MISS" in doc
    running = (ROOT / "docs" / "src" / "running.md").read_text(encoding="utf-8")
    assert "_moe_a8x.so" in running
    assert "does not build `_moe_a8x.so`" not in running
    assert "EXL3_EXACT_MISS" in running
    assert "have not had a full build" in running
    assert "git fetch" not in text
    assert "ENTRYPOINT" not in text
    assert "ai.omarchy" not in text
    assert "A770B_SGLANG_PACK" not in text
    for line in text.splitlines():
        if "moe-a8/build.sh" in line:
            assert "N108_TARGETS" not in line

    calls = _docker_calls(log_path)
    assert any("SYCL_TARGET=spir64" in " ".join(call) for call in calls)
    assert any(
        call[0] == "create"
        and "--network=none" in call
        and "--pull=never" in call
        and "/bin/true" in call
        for call in calls
    )
    assert any(
        call[:1] == ["cp"] and any(":/opt/sglang-overlay/." in arg for arg in call)
        for call in calls
    )
    assert any(call[:2] == ["rm", "-f"] for call in calls)
    assert "import sglang" in " ".join(" ".join(call) for call in calls)
    assert "A770B_SGLANG_PACK" in built.stdout
    assert "copy those lines" in built.stdout
    assert "A770B_SGLANG_IMAGE" in built.stdout

    recipes = engine_state.known_recipes(engines)
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    entry = lock["recipes"]["sglang"]
    assert entry["active_build"] == "v0.5.20-xpu-72fd2d4"
    meta = entry["builds"]["v0.5.20-xpu-72fd2d4"]
    assert meta["commit"] == trellis_sha
    assert meta["offload_commit"] == qwen_sha
    assert meta["sycl_target"] == "spir64"
    assert meta["engine_version"] == "0.5.20"
    assert meta["ca_refreshed"] is True
    assert meta["image_id"] == DIGEST_4
    overlay = Path(meta["overlay_dir"])
    env_text = (overlay / "overlay.env").read_text(encoding="utf-8")
    assert "A770B_SGLANG_PACK" not in env_text
    assert "A770B_SGLANG_TCACHE" not in env_text
    for var, rel in (
        ("A770B_SGLANG_PLUGIN", "sglang_plugin.py"),
        ("A770B_SGLANG_NVTIER", "nvtier.py"),
        ("A770B_SGLANG_MOE_PY", "moe_offload.py"),
        ("A770B_SGLANG_MOE_SO", "_moe_a8.so"),
        ("A770B_SGLANG_QSA_SO", "qsa_row_sycl.so"),
        ("A770B_SGLANG_HC", "n107-hc"),
        ("A770B_SGLANG_N107QSA", "n107-qsa"),
        ("A770B_SGLANG_QSA_BASE", "qsa_xpu_base.py"),
        ("A770B_SGLANG_QSA_OVERLAY", "qsa_xpu.py"),
    ):
        assert var in env_text
        assert str(overlay / rel) in env_text
        assert (overlay / rel).exists()
    (overlay / "MARKER").write_text("old\n", encoding="utf-8")

    byo = engine_state.resolve_image(
        "sglang",
        data_dir=env["A770B_DATA"],
        row_recipe="sglang",
        env={"A770B_SGLANG_IMAGE": "example.invalid/sglang:byo"},
        engines_file=engines,
    )
    assert byo["source"] == "env"
    assert byo["image"] == "example.invalid/sglang:byo"
    locked = engine_state.resolve_image(
        "sglang",
        data_dir=env["A770B_DATA"],
        row_recipe="sglang",
        env={},
        engines_file=engines,
    )
    assert locked["source"] == "lock"
    assert locked["image"] == DIGEST_4

    log_path.write_text("", encoding="utf-8")
    same = _run_engine(env, "update", "sglang", "--sycl-target", "spir64", "--yes")
    assert same.returncode == 0, same.stdout + same.stderr
    assert "✓ sglang is already up to date" in same.stdout
    assert not any(call[:1] == ["build"] for call in _docker_calls(log_path))

    again = _run_engine(env, "build", "sglang", "--sycl-target", "spir64-alt", "--yes")
    assert again.returncode == 0, again.stdout + again.stderr
    assert not (overlay / "MARKER").exists()
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    assert lock["recipes"]["sglang"]["builds"]["v0.5.20-xpu-72fd2d4"]["sycl_target"] == "spir64-alt"


def test_sglang_refuses_symlinked_data_dir(tmp_path: Path):
    trellis, trellis_sha, qwen, qwen_sha = _sglang_trees(tmp_path)
    engines = _write_catalog(
        tmp_path,
        lambda cat: cat["recipes"]["sglang"]["upstream"].update(
            {
                "plugin_repo": f"file://{trellis}",
                "plugin_commit": trellis_sha,
                "offload_repo": f"file://{qwen}",
                "offload_commit": qwen_sha,
            }
        ),
    )
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        source_build_cfg={"image_id": DIGEST_3, "sglang_version": "0.5.20"},
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines)
    real = tmp_path / "real-data"
    existing = real / "engines" / "sglang" / "already"
    existing.mkdir(parents=True)
    (existing / "keep").write_text("stay\n", encoding="utf-8")
    link = tmp_path / "link-data"
    link.symlink_to(real)
    env["A770B_DATA"] = str(link)
    res = _run_engine(env, "build", "sglang", "--yes")
    assert res.returncode == 2, res.stdout + res.stderr
    assert "symlinked" in res.stderr
    assert (existing / "keep").read_text(encoding="utf-8") == "stay\n"
    assert not (real / "engines.lock.json").exists()
    assert _docker_calls(log_path) == []


def test_sglang_refuses_symlinked_engines_dir(tmp_path: Path):
    trellis, trellis_sha, qwen, qwen_sha = _sglang_trees(tmp_path)
    engines = _write_catalog(
        tmp_path,
        lambda cat: cat["recipes"]["sglang"]["upstream"].update(
            {
                "plugin_repo": f"file://{trellis}",
                "plugin_commit": trellis_sha,
                "offload_repo": f"file://{qwen}",
                "offload_commit": qwen_sha,
            }
        ),
    )
    bin_dir, log_path, _, _ = _setup_fake_docker(
        tmp_path,
        source_build_cfg={"image_id": DIGEST_3, "sglang_version": "0.5.20"},
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines)
    data = Path(env["A770B_DATA"])
    data.mkdir()
    outside = tmp_path / "outside-engines"
    existing = outside / "sglang" / "already"
    existing.mkdir(parents=True)
    (existing / "keep").write_text("stay\n", encoding="utf-8")
    (data / "engines").symlink_to(outside)
    res = _run_engine(env, "build", "sglang", "--yes")
    assert res.returncode == 2, res.stdout + res.stderr
    assert "symlinked" in res.stderr
    assert (existing / "keep").read_text(encoding="utf-8") == "stay\n"
    assert not (data / "engines.lock.json").exists()
    assert _docker_calls(log_path) == []


def test_sglang_accepts_symlink_above_data_dir(tmp_path: Path):
    trellis, trellis_sha, qwen, qwen_sha = _sglang_trees(tmp_path)
    engines = _write_catalog(
        tmp_path,
        lambda cat: cat["recipes"]["sglang"]["upstream"].update(
            {
                "plugin_repo": f"file://{trellis}",
                "plugin_commit": trellis_sha,
                "offload_repo": f"file://{qwen}",
                "offload_commit": qwen_sha,
            }
        ),
    )
    bin_dir, _, _, _ = _setup_fake_docker(
        tmp_path,
        source_build_cfg={"image_id": DIGEST_3, "sglang_version": "0.5.20"},
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines)
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    via = tmp_path / "via-link"
    via.symlink_to(real_parent)
    data = via / "data"
    data.mkdir()
    env["A770B_DATA"] = str(data)
    built = _run_engine(env, "build", "sglang", "--yes")
    assert built.returncode == 0, built.stdout + built.stderr
    overlay_parent = data / "engines" / "sglang"
    assert overlay_parent.is_dir()
    assert not overlay_parent.is_symlink()
    assert not data.is_symlink()


def test_strata_refuses_symlink_before_clone(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    env = _clean_env(tmp_path, bin_dir)
    real = tmp_path / "real-data"
    existing = real / "engines" / "strata" / "v0.2.38"
    existing.mkdir(parents=True)
    (existing / "keep").write_text("stay\n", encoding="utf-8")
    link = tmp_path / "link-data"
    link.symlink_to(real)
    env["A770B_DATA"] = str(link)
    def _mutate_symlink_catalog(cat: dict) -> None:
        strata = cat["recipes"]["strata"]
        strata["upstream"].update(
            {
                "repo": "file:///missing-strata-repo.git",
                "engine_asset_url": "https://127.0.0.1/not-downloaded.tar.gz",
            }
        )
        strata["tested_builds"]["v0.2.38"][
            "engine_asset_url"
        ] = "https://127.0.0.1/not-downloaded.tar.gz"

    engines = _write_catalog(tmp_path, _mutate_symlink_catalog)
    env["A770B_ENGINES_FILE"] = str(engines)
    res = _run_engine(env, "build", "strata", "--yes")
    assert res.returncode == 2, res.stdout + res.stderr
    assert "symlinked" in res.stderr
    assert (existing / "keep").read_text(encoding="utf-8") == "stay\n"
    assert not (real / "engines.lock.json").exists()
    assert list(real.rglob(".tmp-*")) == []

    data = tmp_path / "plain-data"
    data.mkdir()
    outside = tmp_path / "outside-strata"
    (outside / "strata" / "v0.2.38").mkdir(parents=True)
    (outside / "strata" / "v0.2.38" / "keep").write_text("stay\n", encoding="utf-8")
    (data / "engines").symlink_to(outside)
    env["A770B_DATA"] = str(data)
    linked_engines = _run_engine(env, "build", "strata", "--yes")
    assert linked_engines.returncode == 2, linked_engines.stdout + linked_engines.stderr
    assert "symlinked" in linked_engines.stderr
    assert (outside / "strata" / "v0.2.38" / "keep").read_text(encoding="utf-8") == "stay\n"
    assert not (data / "engines.lock.json").exists()


def test_publish_symlink_above_data_dir_is_allowed(tmp_path: Path):
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    via = tmp_path / "via-link"
    via.symlink_to(real_parent)
    data = via / "data"
    data.mkdir()
    target = data / "engines" / "sglang" / "build-id"
    engine_build._refuse_symlink_chain(target, data, "overlay directory")
    engine_build._refuse_symlink_chain(
        data / "engines" / "strata" / "v0.2.38", data, "strata install directory"
    )


def test_final_stage_base_digest_follows_the_stage_that_is_built():
    pinned = f"intel/llm-scaler-vllm:0.26.0-b2@{DIGEST_5}"
    single = f"FROM {pinned}\n"
    assert engine_build._final_stage_base_digest(single) == DIGEST_5
    followed = f"FROM {pinned} AS build\nFROM build\n"
    assert engine_build._final_stage_base_digest(followed) == DIGEST_5
    last_stage = (
        f"FROM alpine@{DIGEST_1} AS tools\n"
        f"FROM {pinned}\n"
    )
    assert engine_build._final_stage_base_digest(last_stage) == DIGEST_5

    def _refuse(ref: str) -> str:
        raise AssertionError(ref)

    assert engine_build.pin_dockerfile_bases(single, _refuse) == single


def test_host_checkout_list_does_not_call_docker(tmp_path: Path):
    bin_dir, log_path, _, _ = _setup_fake_docker(tmp_path)
    env = _clean_env(tmp_path, bin_dir)
    data = Path(env["A770B_DATA"])
    checkout = tmp_path / "src"
    (checkout / "terminal" / "serve").mkdir(parents=True)
    (checkout / "terminal" / "serve" / "server.py").write_text("print('ok')\n", encoding="utf-8")
    python_bin = tmp_path / "python"
    engine_bin = tmp_path / "strata"
    _write_exec(python_bin, "#!/bin/sh\nexit 0\n")
    _write_exec(engine_bin, "#!/bin/sh\nexit 0\n")
    sha = "e20e1c14895dd12ed6c5fb67eedb7128c606f2940dbc80486a6a66c690e0b519"
    recipes = engine_state.known_recipes()
    engine_state.update_lock(
        data,
        lambda doc: {
            **doc,
            "recipes": {
                "strata": {
                    "active_build": "v0.2.23",
                    "builds": {
                        "v0.2.23": {
                            "channel": "tested",
                            "built_at": "2026-12-01T00:00:00Z",
                            "ca_refreshed": False,
                            "commit": "4560d03793482ef367294cfbd86a4df8d5679e72",
                            "engine_sha256": sha,
                            "checkout_dir": str(checkout),
                            "python_bin": str(python_bin),
                            "engine_bin": str(engine_bin),
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )
    log_path.write_text("", encoding="utf-8")
    listed = _run_engine(env, "list", "--json")
    assert listed.returncode == 0, listed.stderr
    doc = json.loads(listed.stdout)
    strata = doc["recipes"]["strata"]
    assert strata["build_supported"] is True
    assert strata["active_present"] is True
    assert _docker_calls(log_path) == []
    human = _run_engine(env, "list")
    assert human.returncode == 0, human.stderr
    assert "present" in human.stdout
    assert sha[:12] in human.stdout
    assert str(checkout) in human.stdout
    assert _docker_calls(log_path) == []

    (checkout / "terminal" / "serve" / "server.py").unlink()
    missing = _run_engine(env, "list")
    assert missing.returncode == 0, missing.stderr
    assert "missing locally" in missing.stdout
    assert _docker_calls(log_path) == []


def _gz_tar(members: list[tuple[str, str, bytes | str]]) -> bytes:
    """Pack file or symlink members so a strata test can serve a known archive."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as handle:
        for name, kind, payload in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                data = payload if isinstance(payload, bytes) else payload.encode()
                info.size = len(data)
                info.mode = 0o755
                info.type = tarfile.REGTYPE
                handle.addfile(info, io.BytesIO(data))
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = str(payload)
                info.mode = 0o777
                handle.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = str(payload)
                info.mode = 0o644
                handle.addfile(info)
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                handle.addfile(info)
            else:
                raise AssertionError(kind)
    return buf.getvalue()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hide_tar_data_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report extractall as having no `filter` parameter."""
    real_signature = engine_build.inspect.signature

    def _signature(obj, *args, **kwargs):
        sig = real_signature(obj, *args, **kwargs)
        if getattr(obj, "__name__", "") == "extractall" and "filter" in sig.parameters:
            params = [item for item in sig.parameters.values() if item.name != "filter"]
            return sig.replace(parameters=params)
        return sig

    monkeypatch.setattr(engine_build.inspect, "signature", _signature)


_NO_DATA_FILTER = (
    "no data filter; use Python 3.12, or 3.8.17 / 3.9.17 / 3.10.12 / "
    "3.11.4 or a later patch release"
)


def test_archive_refuses_member_under_earlier_symlink(tmp_path: Path):
    """With the data filter, a member named under an earlier symlink is refused."""
    assert "filter" in engine_build.inspect.signature(
        tarfile.TarFile.extractall
    ).parameters
    archive = tmp_path / "chain.tar.gz"
    archive.write_bytes(
        _gz_tar(
            [
                ("sub/d", "symlink", ".."),
                ("sub/d/e", "symlink", ".."),
            ]
        )
    )
    dest = tmp_path / "out"
    with pytest.raises(engine_build.EngineBuildError, match="earlier symlink"):
        engine_build._extract_engine_archive(archive, dest)
    assert list(tmp_path.rglob("e")) == []


def test_keyerror_outside_the_data_filter_extract_is_not_an_engine_build_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """KeyError is an engine-build error only from the data-filter extractall call."""
    def _boom(*_args, **_kwargs):
        raise KeyError("not the data filter")

    monkeypatch.setattr(engine_build, "_check_tar_member", _boom)
    archive = tmp_path / "plain.tar.gz"
    archive.write_bytes(_gz_tar([("rel/strata", "file", b"engine\n")]))
    with pytest.raises(KeyError, match="not the data filter"):
        engine_build._extract_engine_archive(archive, tmp_path / "out")


def test_data_filter_hardlink_before_its_target_is_an_engine_build_error(tmp_path: Path):
    """A hardlink the data filter cannot resolve is EngineBuildError, not a bare KeyError."""
    assert "filter" in engine_build.inspect.signature(
        tarfile.TarFile.extractall
    ).parameters
    archive = tmp_path / "early-hardlink.tar.gz"
    archive.write_bytes(
        _gz_tar(
            [
                ("rel/alias", "hardlink", "rel/real"),
                ("rel/real", "file", b"engine\n"),
            ]
        )
    )
    dest = tmp_path / "out"
    with pytest.raises(engine_build.EngineBuildError, match="refusing engine archive") as raised:
        engine_build._extract_engine_archive(archive, dest)
    assert "linkname" in str(raised.value)
    assert isinstance(raised.value.__cause__, KeyError)


def test_archive_without_data_filter_refuses_every_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Every escaping layout and a plain library chain are refused before a write."""
    _hide_tar_data_filter(monkeypatch)
    called = {"n": 0}

    def _spy(self, *args, **kwargs):
        called["n"] += 1
        raise AssertionError("extractall should not run")

    monkeypatch.setattr(tarfile.TarFile, "extractall", _spy)
    outside = tmp_path / "victim"
    outside.write_bytes(b"stay\n")
    outside.chmod(0o644)
    before = (outside.stat().st_mode, outside.stat().st_ino, outside.stat().st_nlink)
    cases = (
        (
            "review-r3-hardlink-after-later-symlink",
            [
                ("sub", "dir", ""),
                ("sub/x", "symlink", "d/../.."),
                ("sub/d", "symlink", ".."),
                ("strata", "hardlink", "sub/x/victim"),
            ],
        ),
        (
            "review-r3-hardlink-to-symlink",
            [
                ("sub/x", "symlink", "d/../../victim"),
                ("sub/d", "symlink", ".."),
                ("strata", "hardlink", "sub/x"),
            ],
        ),
        (
            "review-r2-hardlink-between",
            [
                ("sub", "dir", ""),
                ("sub/d", "symlink", ".."),
                ("strata", "hardlink", "sub/d/sub/../../victim"),
            ],
        ),
        (
            "review-r1-dotdot-after-symlink",
            [
                ("sub/d", "symlink", ".."),
                ("sub/out", "symlink", "d/../.."),
            ],
        ),
        (
            "symlink-through-earlier",
            [
                ("sub/d", "symlink", ".."),
                ("sub/x", "symlink", "d/../../victim"),
            ],
        ),
        (
            "hardlink-through-earlier",
            [
                ("sub/d", "symlink", ".."),
                ("sub/via", "hardlink", "sub/d/../../victim"),
            ],
        ),
        (
            "member-under-earlier-symlink",
            [
                ("sub/d", "symlink", ".."),
                ("sub/d/e", "symlink", ".."),
            ],
        ),
        (
            "member-replacing-earlier-symlink",
            [
                ("sub/x", "symlink", "inside"),
                ("sub/x", "file", b"later\n"),
            ],
        ),
        (
            "plain-library-chain",
            [
                ("rel/libsibling.so", "file", b"lib"),
                ("rel/libalias.so", "symlink", "libsibling.so"),
            ],
        ),
    )
    for name, members in cases:
        archive = tmp_path / f"{name}.tar.gz"
        archive.write_bytes(_gz_tar(members))
        dest = tmp_path / f"out-{name}"
        with pytest.raises(engine_build.EngineBuildError, match=_NO_DATA_FILTER):
            engine_build._extract_engine_archive(archive, dest)
        assert not dest.exists()
    assert called["n"] == 0
    assert outside.read_bytes() == b"stay\n"
    assert (outside.stat().st_mode, outside.stat().st_ino, outside.stat().st_nlink) == before
    assert not outside.is_symlink()
    assert list(tmp_path.rglob("later")) == []


def test_archive_without_data_filter_extracts_an_archive_with_no_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _hide_tar_data_filter(monkeypatch)
    calls: list[dict] = []
    real_extract = tarfile.TarFile.extractall

    def _spy(self, *args, **kwargs):
        calls.append(dict(kwargs))
        return real_extract(self, *args, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "extractall", _spy)
    archive = tmp_path / "plain.tar.gz"
    archive.write_bytes(
        _gz_tar(
            [
                ("rel/strata", "file", b"engine\n"),
                ("rel/note.txt", "file", b"ok\n"),
            ]
        )
    )
    dest = tmp_path / "out"
    engine_build._extract_engine_archive(archive, dest)
    assert (dest / "rel" / "strata").read_bytes() == b"engine\n"
    assert (dest / "rel" / "note.txt").read_bytes() == b"ok\n"
    assert calls and "filter" not in calls[-1]


def test_archive_with_data_filter_extracts_soname_and_libdir_links(tmp_path: Path):
    """The versioned-library chain and the lib -> lib64 layout both extract."""
    assert "filter" in engine_build.inspect.signature(
        tarfile.TarFile.extractall
    ).parameters
    soname = tmp_path / "soname.tar.gz"
    soname.write_bytes(
        _gz_tar(
            [
                ("rel/libsycl.so.8.0.0", "file", b"sycl\n"),
                ("rel/libsycl.so.8", "symlink", "libsycl.so.8.0.0"),
                ("rel/libsycl.so", "symlink", "libsycl.so.8"),
            ]
        )
    )
    soname_dest = tmp_path / "soname"
    engine_build._extract_engine_archive(soname, soname_dest)
    alias = soname_dest / "rel" / "libsycl.so"
    assert alias.is_symlink()
    assert os.readlink(alias) == "libsycl.so.8"
    assert os.readlink(soname_dest / "rel" / "libsycl.so.8") == "libsycl.so.8.0.0"

    libdir = tmp_path / "libdir.tar.gz"
    libdir.write_bytes(
        _gz_tar(
            [
                ("lib64/libx.so", "file", b"x\n"),
                ("lib", "symlink", "lib64"),
                ("bin/x", "symlink", "../lib/libx.so"),
            ]
        )
    )
    lib_dest = tmp_path / "libdir"
    engine_build._extract_engine_archive(libdir, lib_dest)
    linked = lib_dest / "bin" / "x"
    assert linked.is_symlink()
    assert os.readlink(linked) == "../lib/libx.so"
    assert os.readlink(lib_dest / "lib") == "lib64"


def test_strata_pinned_host_install_without_docker(tmp_path: Path):
    """Install from a local git repo and HTTPS archive, with no Docker on PATH."""
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI required for local TLS ThreadingHTTPServer test")

    bare, commit = _create_bare_repo(
        tmp_path,
        "strata-src",
        {
            "terminal/serve/server.py": "print('ok')\n",
            "terminal/requirements.txt": "# offline fixture\n",
        },
    )
    engine_bytes = b"strata-engine-bytes-v1\n"
    sibling = b"sibling-lib\n"
    good = _gz_tar(
        [
            ("rel-prefix/libsibling.so", "file", sibling),
            ("rel-prefix/strata", "file", engine_bytes),
            ("rel-prefix/libalias.so", "symlink", "libsibling.so"),
        ]
    )
    traversal = _gz_tar(
        [("../strata-escaped-marker", "file", b"nope\n")]
    )
    link_escape = _gz_tar(
        [
            ("rel-prefix/strata", "file", engine_bytes),
            ("rel-prefix/escape", "symlink", "../../strata-link-escaped"),
        ]
    )
    two_bins = _gz_tar(
        [
            ("a/strata", "file", b"one\n"),
            ("b/strata", "file", b"two\n"),
        ]
    )
    blobs = {
        "/good.tar.gz": good,
        "/traversal.tar.gz": traversal,
        "/link-escape.tar.gz": link_escape,
        "/two.tar.gz": two_bins,
    }
    hits = {"n": 0}
    cert_file = tmp_path / "cert.pem"
    key_file = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_file), "-out", str(cert_file), "-days", "1",
            "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            hits["n"] += 1
            body = blobs.get(self.path)
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"https://127.0.0.1:{port}"
        engine_sha = _sha256(engine_bytes)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        uv_log = tmp_path / "uv.log"
        _write_exec(
            bin_dir / "uv",
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$@\" >> {str(uv_log)!r}\n"
            "printf 'PYTHONDONTWRITEBYTECODE=%s\\n' "
            "\"${PYTHONDONTWRITEBYTECODE:-}\" >> "
            f"{str(uv_log)!r}\n"
            "if [ \"${UV_FAIL:-}\" = 1 ]; then exit 1; fi\n"
            "exit 0\n",
        )
        env = _clean_env(tmp_path, bin_dir)
        env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
        env["A770B_DOCKER"] = str(tmp_path / "missing-docker")
        env["SSL_CERT_FILE"] = str(cert_file)
        data = Path(env["A770B_DATA"])

        def _catalog(path: str, asset_sha: str, binary_sha: str) -> None:
            def _mutate_host_catalog(cat: dict) -> None:
                strata = cat["recipes"]["strata"]
                pins = {
                    "commit": commit,
                    "engine_asset_url": f"{base}{path}",
                    "engine_asset_sha256": asset_sha,
                    "engine_sha256": binary_sha,
                }
                strata["upstream"].update({"repo": f"file://{bare}", **pins})
                strata["tested_builds"]["v0.2.38"].update(pins)

            engines = _write_catalog(tmp_path, _mutate_host_catalog)
            env["A770B_ENGINES_FILE"] = str(engines)

        _catalog("/good.tar.gz", _sha256(good), engine_sha)
        install = data / "engines" / "strata" / "v0.2.38"
        planned = _run_engine(env, "build", "strata", "--plan")
        assert planned.returncode == 0, planned.stderr
        for needle in (
            f"file://{bare}",
            commit,
            f"{base}/good.tar.gz",
            _sha256(good),
            str(install),
            f"{install}/venv",
            "engines.lock.json",
            "~1 GB",
            "libze1",
            "libze-intel-gpu1",
        ):
            assert needle in planned.stdout, needle
        assert "GiB" not in planned.stdout
        assert "refresh-ca.Dockerfile" not in planned.stdout
        assert not data.exists()
        assert hits["n"] == 0

        refused = _run_engine(env, "build", "strata")
        assert refused.returncode == 2
        assert "--yes" in refused.stderr
        assert not data.exists()
        assert hits["n"] == 0

        for bad in ("latest", "a" * 40):
            rejected = _run_engine(env, "build", "strata", "--build", bad, "--yes")
            assert rejected.returncode == 2, rejected.stdout + rejected.stderr
            assert "pinned to v0.2.38" in rejected.stderr
            assert commit in rejected.stderr
            assert "A770B_STRATA_ROOT" in rejected.stderr
            assert "A770B_STRATA_PYTHON" in rejected.stderr
            assert "A770B_STRATA_ENGINE_SHA256" in rejected.stderr
            assert not data.exists()
        assert hits["n"] == 0

        def _failed(path: str, asset_sha: str, binary_sha: str):
            before = hits["n"]
            _catalog(path, asset_sha, binary_sha)
            result = _run_engine(env, "build", "strata", "--yes")
            assert result.returncode == 2, result.stdout + result.stderr
            assert hits["n"] == before + 1
            assert not install.exists()
            assert not list(data.rglob(".tmp-*"))
            assert list(tmp_path.rglob("strata-escaped-marker")) == []
            assert list(tmp_path.rglob("strata-link-escaped")) == []
            return result

        asset_fail = _failed("/good.tar.gz", "a" * 64, engine_sha)
        assert "engine asset sha256" in asset_fail.stderr
        escaped = _failed("/traversal.tar.gz", _sha256(traversal), engine_sha)
        assert "escapes" in escaped.stderr
        linked = _failed("/link-escape.tar.gz", _sha256(link_escape), engine_sha)
        assert "escapes" in linked.stderr
        several = _failed("/two.tar.gz", _sha256(two_bins), engine_sha)
        assert "exactly one" in several.stderr
        binary_fail = _failed("/good.tar.gz", _sha256(good), "b" * 64)
        assert "engine binary sha256" in binary_fail.stderr

        _catalog("/good.tar.gz", _sha256(good), engine_sha)
        env["UV_FAIL"] = "1"
        uv_log.write_text("", encoding="utf-8")
        fresh_fail = _run_engine(env, "build", "strata", "--yes")
        assert fresh_fail.returncode == 2, fresh_fail.stdout + fresh_fail.stderr
        assert "requirements install failed" in fresh_fail.stderr
        assert str(install / "venv" / "bin" / "python") in uv_log.read_text(encoding="utf-8")
        assert not install.exists()
        assert not (data / "engines.lock.json").exists()
        assert list(data.rglob(".tmp-*")) == []
        assert list(data.rglob(".old-*")) == []
        env.pop("UV_FAIL")
        uv_log.write_text("", encoding="utf-8")

        built = _run_engine(env, "build", "strata", "--build", commit, "--yes")
        assert built.returncode == 0, built.stdout + built.stderr
        assert "A770B_STRATA_ROOT" in built.stdout
        assert "A770B_STRATA_PYTHON" in built.stdout
        assert "A770B_STRATA_ENGINE_SHA256" in built.stdout
        assert "links to the interpreter" in built.stdout
        assert sys.executable in built.stdout
        assert "libze1" in built.stdout
        assert "libze-intel-gpu1" in built.stdout
        checkout = install / "src"
        binary = install / "engine" / "rel-prefix" / "strata"
        sibling_path = binary.parent / "libsibling.so"
        alias = binary.parent / "libalias.so"
        python_bin = install / "venv" / "bin" / "python"
        assert (checkout / "terminal" / "serve" / "server.py").is_file()
        assert binary.is_file() and not binary.is_symlink()
        assert binary.stat().st_mode & 0o111
        assert sibling_path.is_file()
        assert alias.is_symlink()
        assert python_bin.is_file() and os.access(python_bin, os.X_OK)
        assert install / "src" not in python_bin.parents
        status = subprocess.run(
            [
                "git", "-C", str(checkout), "status", "--porcelain",
                "--untracked-files=normal", "--", "terminal",
            ],
            check=True, capture_output=True, text=True,
        )
        assert status.stdout == ""
        head = subprocess.check_output(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
        ).strip()
        assert head == commit
        uv_text = uv_log.read_text(encoding="utf-8")
        assert "pip" in uv_text and "install" in uv_text
        assert str(checkout / "terminal" / "requirements.txt") in uv_text
        assert "-e" not in uv_text.split()
        assert "--editable" not in uv_text.split()
        assert "PYTHONDONTWRITEBYTECODE=1" in uv_text

        recipes = engine_state.known_recipes(env["A770B_ENGINES_FILE"])
        lock = engine_state.read_lock(data, recipes=recipes)
        assert lock is not None
        entry = lock["recipes"]["strata"]
        assert entry["active_build"] == "v0.2.38"
        meta = entry["builds"]["v0.2.38"]
        assert meta["channel"] == "tested"
        assert meta["ca_refreshed"] is False
        assert meta["commit"] == commit
        assert meta["engine_version"] == "0.1.84"
        assert meta["engine_asset_sha256"] == _sha256(good)
        assert meta["engine_sha256"] == engine_sha
        assert meta["checkout_dir"] == str(checkout)
        assert meta["python_bin"] == str(python_bin)
        assert meta["engine_bin"] == str(binary)
        assert "image_id" not in meta
        built_at = meta["built_at"]

        listed = _run_engine(env, "list", "--json")
        assert listed.returncode == 0, listed.stderr
        summary = json.loads(listed.stdout)
        assert summary["recipes"]["strata"]["build_supported"] is True
        assert summary["recipes"]["strata"]["active_present"] is True
        assert summary["docker_available"] is False
        human = _run_engine(env, "list")
        assert "present" in human.stdout
        assert engine_sha[:12] in human.stdout
        assert str(checkout) in human.stdout

        hits_after = hits["n"]
        same = _run_engine(env, "update", "strata", "--yes")
        assert same.returncode == 0, same.stdout + same.stderr
        assert "✓ strata is already up to date" in same.stdout
        assert hits["n"] == hits_after
        lock = engine_state.read_lock(data, recipes=recipes)
        assert lock is not None
        assert lock["recipes"]["strata"]["builds"]["v0.2.38"]["built_at"] == built_at

        lock_bytes = (data / "engines.lock.json").read_bytes()
        marker = install / "KEEP"
        marker.write_text("keep\n", encoding="utf-8")
        env["UV_FAIL"] = "1"
        binary.write_bytes(engine_bytes + b"x")
        uv_log.write_text("", encoding="utf-8")
        reinstall_fail = _run_engine(env, "update", "strata", "--yes")
        assert reinstall_fail.returncode == 2, reinstall_fail.stdout + reinstall_fail.stderr
        assert "requirements install failed" in reinstall_fail.stderr
        assert str(install / "venv" / "bin" / "python") in uv_log.read_text(encoding="utf-8")
        assert marker.read_text(encoding="utf-8") == "keep\n"
        assert binary.read_bytes() == engine_bytes + b"x"
        assert (data / "engines.lock.json").read_bytes() == lock_bytes
        assert python_bin.is_file() and os.access(python_bin, os.X_OK)
        assert list(data.rglob(".tmp-*")) == []
        assert list(data.rglob(".old-*")) == []
        env.pop("UV_FAIL")
        binary.write_bytes(engine_bytes)
        marker.unlink()

        hits_after = hits["n"]
        binary.write_bytes(engine_bytes + b"tampered\n")
        repaired = _run_engine(env, "update", "strata", "--yes")
        assert repaired.returncode == 0, repaired.stdout + repaired.stderr
        assert hits["n"] == hits_after + 1
        assert binary.read_bytes() == engine_bytes
        assert _sha256(binary.read_bytes()) == engine_sha

        hits_after = hits["n"]
        binary.unlink()
        restored = _run_engine(env, "update", "strata", "--yes")
        assert restored.returncode == 0, restored.stdout + restored.stderr
        assert hits["n"] == hits_after + 1
        assert binary.is_file()

        hits_after = hits["n"]
        (data / "engines.lock.json").write_text("{corrupt", encoding="utf-8")
        corrupt = _run_engine(env, "update", "strata", "--yes")
        assert corrupt.returncode == 2
        assert "engines.lock.json" in corrupt.stderr
        assert hits["n"] == hits_after
        assert binary.is_file()
    finally:
        server.shutdown()
        server.server_close()


def test_promote_puts_the_old_tree_back_when_interrupted_between_renames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    final = tmp_path / "v0.2.23"
    final.mkdir()
    (final / "KEEP").write_text("old\n", encoding="utf-8")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "KEEP").write_text("new\n", encoding="utf-8")
    real_rename = os.rename
    calls = {"n": 0}

    def _rename(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt()
        real_rename(src, dst)

    monkeypatch.setattr(engine_build.os, "rename", _rename)
    with pytest.raises(KeyboardInterrupt):
        engine_build._promote_staged_dir(stage, final, "strata install directory")
    assert (final / "KEEP").read_text(encoding="utf-8") == "old\n"
    assert list(tmp_path.glob(".old-*")) == []


def _strata_recipe(engine_bytes: bytes):
    catalog = engine_state.load_engines(ROOT / "config" / "engines.json")
    rec = json.loads(json.dumps(catalog["recipes"]["strata"]))
    rec["upstream"]["engine_sha256"] = hashlib.sha256(engine_bytes).hexdigest()
    rec["upstream"]["engine_asset_sha256"] = "ab" * 32
    recipes = dict(catalog["recipes"])
    recipes["strata"] = rec
    return rec, recipes


def _stub_strata_steps(monkeypatch: pytest.MonkeyPatch, engine_bytes: bytes) -> None:
    def _clone(_git, _repo, commit, checkout, _env):
        server = checkout / "terminal" / "serve"
        server.mkdir(parents=True)
        (server / "server.py").write_text("print('ok')\n", encoding="utf-8")
        (checkout / "terminal" / "requirements.txt").write_text("#\n", encoding="utf-8")
        return commit.lower()

    def _download(_url, dest):
        dest.write_bytes(b"archive")
        return "ab" * 32

    def _extract(_archive, dest):
        dest.mkdir()
        binary = dest / "rel" / "strata"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(engine_bytes)
        binary.chmod(0o755)

    monkeypatch.setattr(engine_build, "_git_exe", lambda _env: "/bin/git")
    monkeypatch.setattr(engine_build, "_clone_pinned_commit", _clone)
    monkeypatch.setattr(engine_build, "_require_clean_terminal", lambda *_a, **_k: None)
    monkeypatch.setattr(engine_build, "_download_https_file", _download)
    monkeypatch.setattr(engine_build, "_extract_engine_archive", _extract)


def test_strata_interrupt_after_promote_restores_the_previous_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine_bytes = b"strata-bin\n"
    rec, recipes = _strata_recipe(engine_bytes)
    data = tmp_path / "data"
    plan = engine_build._plan_strata(
        "strata", rec, build_arg=None, data_dir=data, subcommand="build"
    )
    final = data / "engines" / "strata" / "v0.2.38"
    final.mkdir(parents=True)
    (final / "KEEP").write_text("old\n", encoding="utf-8")
    _stub_strata_steps(monkeypatch, engine_bytes)
    real_promote = engine_build._promote_staged_dir

    def _interrupt(stage, dest, label):
        real_promote(stage, dest, label)
        raise KeyboardInterrupt()

    monkeypatch.setattr(engine_build, "_promote_staged_dir", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        engine_build._build_strata(
            plan=plan,
            rec=rec,
            recipes=recipes,
            data_dir=data,
            env={"PATH": "/usr/bin:/bin"},
        )
    assert (final / "KEEP").read_text(encoding="utf-8") == "old\n"
    assert not (final / "src").exists()
    assert list(data.rglob(".old-*")) == []
    assert list(data.rglob(".tmp-*")) == []


def test_strata_interrupt_after_lock_replace_keeps_the_recorded_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine_bytes = b"strata-bin\n"
    rec, recipes = _strata_recipe(engine_bytes)
    data = tmp_path / "data"
    plan = engine_build._plan_strata(
        "strata", rec, build_arg=None, data_dir=data, subcommand="build"
    )
    final = data / "engines" / "strata" / "v0.2.38"
    final.mkdir(parents=True)
    (final / "KEEP").write_text("old\n", encoding="utf-8")
    _stub_strata_steps(monkeypatch, engine_bytes)

    def _install(_checkout, venv_dir, _env):
        python_bin = venv_dir / "bin" / "python"
        python_bin.parent.mkdir(parents=True)
        python_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        python_bin.chmod(0o755)
        return python_bin

    monkeypatch.setattr(engine_build, "_install_strata_requirements", _install)
    monkeypatch.setattr(engine_build, "_probe_offline_python", lambda *_a, **_k: None)
    real_fsync = engine_state._fsync_dir

    def _fsync(directory):
        real_fsync(directory)
        if (Path(directory) / "engines.lock.json").is_file():
            raise KeyboardInterrupt()

    monkeypatch.setattr(engine_state, "_fsync_dir", _fsync)
    with pytest.raises(KeyboardInterrupt):
        engine_build._build_strata(
            plan=plan,
            rec=rec,
            recipes=recipes,
            data_dir=data,
            env={"PATH": "/usr/bin:/bin"},
        )
    assert not (final / "KEEP").exists()
    assert (final / "src" / "terminal" / "serve" / "server.py").is_file()
    assert list(data.rglob(".old-*")) == []
    lock = engine_state.read_lock(data, recipes=recipes)
    assert lock is not None
    assert lock["recipes"]["strata"]["builds"]["v0.2.38"]["checkout_dir"] == str(
        final / "src"
    )


def _seed_strata_lock(
    data: Path,
    recipes: dict,
    final: Path,
    *,
    built_at: str = "2020-01-01T00:00:00Z",
    engine_sha256: str = "cd" * 32,
) -> None:
    def _mutate(doc: dict) -> dict:
        rec = doc.setdefault("recipes", {}).setdefault(
            "strata", {"active_build": None, "builds": {}}
        )
        rec["active_build"] = "v0.2.38"
        rec.setdefault("builds", {})["v0.2.38"] = {
            "channel": "tested",
            "built_at": built_at,
            "ca_refreshed": False,
            "commit": "a" * 40,
            "engine_version": "0.1.84",
            "engine_asset_sha256": "ab" * 32,
            "engine_sha256": engine_sha256,
            "checkout_dir": str(final / "src"),
            "python_bin": str(final / "venv" / "bin" / "python"),
            "engine_bin": str(final / "engine" / "strata"),
        }
        return doc

    engine_state.update_lock(data, _mutate, recipes=recipes)


def test_strata_failure_keeps_the_tree_when_another_recipe_rewrites_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine_bytes = b"strata-bin\n"
    rec, recipes = _strata_recipe(engine_bytes)
    data = tmp_path / "data"
    plan = engine_build._plan_strata(
        "strata", rec, build_arg=None, data_dir=data, subcommand="build"
    )
    final = data / "engines" / "strata" / "v0.2.38"
    final.mkdir(parents=True)
    (final / "KEEP").write_text("working\n", encoding="utf-8")
    _seed_strata_lock(data, recipes, final)
    _stub_strata_steps(monkeypatch, engine_bytes)

    def _install(_checkout, _venv, _env):
        def _other(doc: dict) -> dict:
            doc.setdefault("checks", {})["other"] = {
                "status": "passed",
                "checked_at": "2024-06-01T00:00:00Z",
            }
            return doc

        engine_state.update_lock(data, _other, recipes=recipes)
        raise engine_build.EngineBuildError("requirements install failed")

    monkeypatch.setattr(engine_build, "_install_strata_requirements", _install)
    with pytest.raises(engine_build.EngineBuildError, match="requirements install failed"):
        engine_build._build_strata(
            plan=plan,
            rec=rec,
            recipes=recipes,
            data_dir=data,
            env={"PATH": "/usr/bin:/bin"},
        )
    assert (final / "KEEP").read_text(encoding="utf-8") == "working\n"
    assert not (final / "src").exists()
    assert list(data.rglob(".old-*")) == []
    lock = engine_state.read_lock(data, recipes=recipes)
    assert lock is not None
    assert lock["checks"]["other"]["checked_at"] == "2024-06-01T00:00:00Z"
    assert lock["recipes"]["strata"]["builds"]["v0.2.38"]["built_at"] == (
        "2020-01-01T00:00:00Z"
    )


def test_strata_failure_keeps_the_tree_when_another_run_rewrites_the_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine_bytes = b"strata-bin\n"
    rec, recipes = _strata_recipe(engine_bytes)
    data = tmp_path / "data"
    plan = engine_build._plan_strata(
        "strata", rec, build_arg=None, data_dir=data, subcommand="build"
    )
    final = data / "engines" / "strata" / "v0.2.38"
    final.mkdir(parents=True)
    (final / "KEEP").write_text("working\n", encoding="utf-8")
    _seed_strata_lock(data, recipes, final)
    _stub_strata_steps(monkeypatch, engine_bytes)

    def _install(_checkout, _venv, _env):
        def _rewrite(doc: dict) -> dict:
            entry = doc["recipes"]["strata"]["builds"]["v0.2.38"]
            entry["built_at"] = "2099-01-01T00:00:00Z"
            entry["engine_sha256"] = "ee" * 32
            return doc

        engine_state.update_lock(data, _rewrite, recipes=recipes)
        raise engine_build.EngineBuildError("requirements install failed")

    monkeypatch.setattr(engine_build, "_install_strata_requirements", _install)
    with pytest.raises(engine_build.EngineBuildError, match="requirements install failed"):
        engine_build._build_strata(
            plan=plan,
            rec=rec,
            recipes=recipes,
            data_dir=data,
            env={"PATH": "/usr/bin:/bin"},
        )
    assert (final / "KEEP").read_text(encoding="utf-8") == "working\n"
    assert not (final / "src").exists()
    assert list(data.rglob(".old-*")) == []
    lock = engine_state.read_lock(data, recipes=recipes)
    assert lock is not None
    saved = lock["recipes"]["strata"]["builds"]["v0.2.38"]
    assert saved["built_at"] == "2099-01-01T00:00:00Z"
    assert saved["engine_sha256"] == "ee" * 32
    assert saved["checkout_dir"] == str(final / "src")


def test_strata_failure_before_promotion_ignores_a_leftover_old_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine_bytes = b"strata-bin\n"
    rec, recipes = _strata_recipe(engine_bytes)
    data = tmp_path / "data"
    plan = engine_build._plan_strata(
        "strata", rec, build_arg=None, data_dir=data, subcommand="build"
    )
    final = data / "engines" / "strata" / "v0.2.38"
    final.mkdir(parents=True)
    (final / "KEEP").write_text("working\n", encoding="utf-8")
    leftover = final.parent / f".old-{os.getpid()}-{final.name}"
    leftover.mkdir()
    (leftover / "KEEP").write_text("leftover\n", encoding="utf-8")

    def _clone(*_args, **_kwargs):
        raise engine_build.EngineBuildError("clone failed")

    monkeypatch.setattr(engine_build, "_git_exe", lambda _env: "/bin/git")
    monkeypatch.setattr(engine_build, "_clone_pinned_commit", _clone)
    with pytest.raises(engine_build.EngineBuildError, match="clone failed"):
        engine_build._build_strata(
            plan=plan,
            rec=rec,
            recipes=recipes,
            data_dir=data,
            env={"PATH": "/usr/bin:/bin"},
        )
    assert (final / "KEEP").read_text(encoding="utf-8") == "working\n"
    assert (leftover / "KEEP").read_text(encoding="utf-8") == "leftover\n"


def test_strata_failure_does_not_follow_a_symlinked_old_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine_bytes = b"strata-bin\n"
    rec, recipes = _strata_recipe(engine_bytes)
    data = tmp_path / "data"
    plan = engine_build._plan_strata(
        "strata", rec, build_arg=None, data_dir=data, subcommand="build"
    )
    final = data / "engines" / "strata" / "v0.2.38"
    final.mkdir(parents=True)
    (final / "KEEP").write_text("working\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "KEEP").write_text("linked\n", encoding="utf-8")
    link = final.parent / f".old-{os.getpid()}-{final.name}"
    link.symlink_to(outside, target_is_directory=True)
    _stub_strata_steps(monkeypatch, engine_bytes)

    def _promote(_stage, _dest, _label):
        raise KeyboardInterrupt()

    monkeypatch.setattr(engine_build, "_promote_staged_dir", _promote)
    with pytest.raises(BaseException):
        engine_build._build_strata(
            plan=plan,
            rec=rec,
            recipes=recipes,
            data_dir=data,
            env={"PATH": "/usr/bin:/bin"},
        )
    assert (final / "KEEP").read_text(encoding="utf-8") == "working\n"
    assert link.is_symlink()
    assert (outside / "KEEP").read_text(encoding="utf-8") == "linked\n"


def test_strata_tested_builds_plan_resolves_v0223_by_version_and_commit(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    env = _clean_env(tmp_path, bin_dir)
    for build_arg in ("v0.2.23", "4560d03793482ef367294cfbd86a4df8d5679e72"):
        planned = _run_engine(env, "build", "strata", "--build", build_arg, "--plan")
        assert planned.returncode == 0, planned.stdout + planned.stderr
        assert "target:          v0.2.23" in planned.stdout
        assert "commit:          4560d03793482ef367294cfbd86a4df8d5679e72" in planned.stdout
        assert "strata-engine-0.1.69-linux-x86_64-sycl.tar.gz" in planned.stdout
        assert (
            "94f0a892515280310da23bd49b49f37940867f223f520b3d5d4d33a2c07f08c3"
            in planned.stdout
        )


def test_strata_resolve_refuses_null_commit_and_partial_tested_build():
    catalog = engine_state.load_engines(ROOT / "config" / "engines.json")
    rec = json.loads(json.dumps(catalog["recipes"]["strata"]))
    rec["tested_builds"]["v0.2.23"]["commit"] = None
    with pytest.raises(engine_build.EngineBuildError, match="refusing --build 'none'"):
        engine_build._resolve_strata_pin(rec, "none")

    partial = json.loads(json.dumps(catalog["recipes"]["strata"]))
    partial["tested_builds"]["v0.2.23"].pop("engine_sha256")
    with pytest.raises(engine_build.EngineBuildError, match="engine_sha256"):
        engine_build._resolve_strata_pin(partial, "v0.2.23")


def test_strata_build_non_default_tested_build_v0223(tmp_path: Path):
    """Build the non-default v0.2.23 pin from tested_builds without Docker."""
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI required for local TLS ThreadingHTTPServer test")

    bare, commit = _create_bare_repo(
        tmp_path,
        "strata-v0223-src",
        {
            "terminal/serve/server.py": "print('ok')\n",
            "terminal/requirements.txt": "# offline fixture\n",
        },
    )
    engine_bytes = b"strata-engine-v0223\n"
    good = _gz_tar([("rel-prefix/strata", "file", engine_bytes)])
    asset_sha = _sha256(good)
    engine_sha = _sha256(engine_bytes)
    cert_file = tmp_path / "cert.pem"
    key_file = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_file), "-out", str(cert_file), "-days", "1",
            "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path != "/v0223.tar.gz":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(good)))
            self.end_headers()
            self.wfile.write(good)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"https://127.0.0.1:{port}"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _write_exec(bin_dir / "uv", "#!/bin/sh\nexit 0\n")
        env = _clean_env(tmp_path, bin_dir)
        env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
        env["A770B_DOCKER"] = str(tmp_path / "missing-docker")
        env["SSL_CERT_FILE"] = str(cert_file)
        data = Path(env["A770B_DATA"])

        def _mutate_catalog(cat: dict) -> None:
            strata = cat["recipes"]["strata"]
            strata["upstream"]["repo"] = f"file://{bare}"
            strata["tested_builds"]["v0.2.23"].update(
                {
                    "commit": commit,
                    "engine_version": "0.1.69",
                    "engine_asset_url": f"{base}/v0223.tar.gz",
                    "engine_asset_sha256": asset_sha,
                    "engine_sha256": engine_sha,
                }
            )

        env["A770B_ENGINES_FILE"] = str(_write_catalog(tmp_path, _mutate_catalog))
        built = _run_engine(env, "build", "strata", "--build", "v0.2.23", "--yes")
        assert built.returncode == 0, built.stdout + built.stderr
        install = data / "engines" / "strata" / "v0.2.23"
        assert (install / "src" / "terminal" / "serve" / "server.py").is_file()
        assert not (data / "engines" / "strata" / "v0.2.38").exists()
        recipes = engine_state.known_recipes(env["A770B_ENGINES_FILE"])
        lock = engine_state.read_lock(data, recipes=recipes)
        assert lock is not None
        entry = lock["recipes"]["strata"]
        assert entry["active_build"] == "v0.2.23"
        meta = entry["builds"]["v0.2.23"]
        assert meta["commit"] == commit
        assert meta["engine_version"] == "0.1.69"
        assert meta["engine_asset_sha256"] == asset_sha
        assert meta["engine_sha256"] == engine_sha
        assert meta["checkout_dir"] == str(install / "src")
        assert meta["engine_bin"] == str(install / "engine" / "rel-prefix" / "strata")
    finally:
        server.shutdown()
        server.server_close()


def test_sglang_lock_failure_restores_the_previous_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    trellis, trellis_sha, qwen, qwen_sha = _sglang_trees(tmp_path)
    engines = _write_catalog(
        tmp_path,
        lambda cat: cat["recipes"]["sglang"]["upstream"].update(
            {
                "plugin_repo": f"file://{trellis}",
                "plugin_commit": trellis_sha,
                "offload_repo": f"file://{qwen}",
                "offload_commit": qwen_sha,
            }
        ),
    )
    bin_dir, _, _, _ = _setup_fake_docker(
        tmp_path,
        source_build_cfg={
            "image_id": DIGEST_3,
            "sglang_version": "0.5.20",
            "compromised_ca": True,
        },
        refresh_cfg={"image_id": DIGEST_4, "compromised_ca": False},
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines)
    built = _run_engine(env, "build", "sglang", "--sycl-target", "spir64", "--yes")
    assert built.returncode == 0, built.stdout + built.stderr
    recipes = engine_state.known_recipes(engines)
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    overlay = Path(
        lock["recipes"]["sglang"]["builds"]["v0.5.20-xpu-72fd2d4"]["overlay_dir"]
    )
    (overlay / "MARKER").write_text("old\n", encoding="utf-8")
    lock_bytes = (Path(env["A770B_DATA"]) / "engines.lock.json").read_bytes()

    def _boom(**_kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(engine_build, "_record_lock_build", _boom)
    with pytest.raises(KeyboardInterrupt):
        engine_build.run_build(
            "sglang",
            yes=True,
            sycl_target="spir64-alt",
            project_root=ROOT,
            data_dir=env["A770B_DATA"],
            engines_file=engines,
            docker_bin=env["A770B_DOCKER"],
            env=env,
        )
    assert (overlay / "MARKER").read_text(encoding="utf-8") == "old\n"
    assert (Path(env["A770B_DATA"]) / "engines.lock.json").read_bytes() == lock_bytes
    assert list(Path(env["A770B_DATA"]).rglob(".old-*")) == []


def _sglang_built(tmp_path: Path):
    trellis, trellis_sha, qwen, qwen_sha = _sglang_trees(tmp_path)
    engines = _write_catalog(
        tmp_path,
        lambda cat: cat["recipes"]["sglang"]["upstream"].update(
            {
                "plugin_repo": f"file://{trellis}",
                "plugin_commit": trellis_sha,
                "offload_repo": f"file://{qwen}",
                "offload_commit": qwen_sha,
            }
        ),
    )
    bin_dir, _, _, _ = _setup_fake_docker(
        tmp_path,
        source_build_cfg={
            "image_id": DIGEST_3,
            "sglang_version": "0.5.20",
            "compromised_ca": True,
        },
        refresh_cfg={"image_id": DIGEST_4, "compromised_ca": False},
    )
    env = _clean_env(tmp_path, bin_dir)
    env["A770B_ENGINES_FILE"] = str(engines)
    built = _run_engine(env, "build", "sglang", "--sycl-target", "spir64", "--yes")
    assert built.returncode == 0, built.stdout + built.stderr
    recipes = engine_state.known_recipes(engines)
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    overlay = Path(
        lock["recipes"]["sglang"]["builds"]["v0.5.20-xpu-72fd2d4"]["overlay_dir"]
    )
    return engines, env, recipes, overlay


def test_sglang_interrupt_during_docker_rm_keeps_the_previous_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engines, env, _recipes, overlay = _sglang_built(tmp_path)
    (overlay / "MARKER").write_text("old\n", encoding="utf-8")
    lock_bytes = (Path(env["A770B_DATA"]) / "engines.lock.json").read_bytes()
    real_run = engine_build._run

    def _run(argv, env=None, **kwargs):
        if list(argv[1:3]) == ["rm", "-f"]:
            raise KeyboardInterrupt()
        return real_run(argv, env=env, **kwargs)

    monkeypatch.setattr(engine_build, "_run", _run)
    with pytest.raises(KeyboardInterrupt):
        engine_build.run_build(
            "sglang",
            yes=True,
            sycl_target="spir64-alt",
            project_root=ROOT,
            data_dir=env["A770B_DATA"],
            engines_file=engines,
            docker_bin=env["A770B_DOCKER"],
            env=env,
        )
    assert (overlay / "MARKER").read_text(encoding="utf-8") == "old\n"
    assert (Path(env["A770B_DATA"]) / "engines.lock.json").read_bytes() == lock_bytes
    assert list(Path(env["A770B_DATA"]).rglob(".old-*")) == []


def test_sglang_failure_after_lock_replace_keeps_the_new_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engines, env, recipes, overlay = _sglang_built(tmp_path)
    (overlay / "MARKER").write_text("old\n", encoding="utf-8")
    real_fsync = engine_state._fsync_dir

    def _fsync(directory):
        real_fsync(directory)
        lock_path = Path(directory) / "engines.lock.json"
        if lock_path.is_file() and b"spir64-alt" in lock_path.read_bytes():
            raise KeyboardInterrupt()

    monkeypatch.setattr(engine_state, "_fsync_dir", _fsync)
    with pytest.raises(KeyboardInterrupt):
        engine_build.run_build(
            "sglang",
            yes=True,
            sycl_target="spir64-alt",
            project_root=ROOT,
            data_dir=env["A770B_DATA"],
            engines_file=engines,
            docker_bin=env["A770B_DOCKER"],
            env=env,
        )
    assert not (overlay / "MARKER").exists()
    assert (overlay / "nvtier.py").is_file()
    assert list(Path(env["A770B_DATA"]).rglob(".old-*")) == []
    lock = engine_state.read_lock(env["A770B_DATA"], recipes=recipes)
    assert lock is not None
    assert (
        lock["recipes"]["sglang"]["builds"]["v0.5.20-xpu-72fd2d4"]["sycl_target"]
        == "spir64-alt"
    )


def _pip_fallback_python(tmp_path: Path, version: str, vendored: bool) -> tuple[Path, Path, Path]:
    site = tmp_path / "site"
    package = site / "pip"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        f"__version__ = {version!r}\n", encoding="utf-8"
    )
    if vendored:
        bundle = package / "_vendor" / "certifi"
        bundle.mkdir(parents=True)
        (bundle / "cacert.pem").write_text("bundle\n", encoding="utf-8")
    program = tmp_path / "venv-python"
    program.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "sys.path.insert(0, os.environ['FAKE_SITE'])\n"
        "if '-m' in sys.argv and 'install' in sys.argv:\n"
        "    open(os.environ['PIP_LOG'], 'w', encoding='utf-8').write('install\\n')\n"
        "    raise SystemExit(0)\n"
        "if '-c' in sys.argv:\n"
        "    exec(sys.argv[sys.argv.index('-c') + 1])\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    program.chmod(0o755)
    return program, site, tmp_path / "pip.log"


def _install_with_pip_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    version: str,
    vendored: bool,
):
    program, site, log = _pip_fallback_python(tmp_path, version, vendored)
    real_run = engine_build._run

    def _run(cmd, env=None, **kwargs):
        if list(cmd[1:3]) == ["-m", "venv"]:
            bindir = Path(cmd[3]) / "bin"
            bindir.mkdir(parents=True)
            target = bindir / "python"
            target.write_bytes(program.read_bytes())
            target.chmod(0o755)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        child = dict(env or {})
        child["FAKE_SITE"] = str(site)
        child["PIP_LOG"] = str(log)
        return real_run(cmd, env=child, **kwargs)

    monkeypatch.setattr(engine_build, "_run", _run)
    checkout = tmp_path / "src"
    (checkout / "terminal").mkdir(parents=True)
    (checkout / "terminal" / "requirements.txt").write_text(
        "example\n", encoding="utf-8"
    )
    empty = tmp_path / "no-uv"
    empty.mkdir()
    return checkout, tmp_path / "venv", {"PATH": str(empty)}, log


def test_strata_pip_fallback_refuses_an_old_vendored_pip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    checkout, venv, env, log = _install_with_pip_fallback(
        tmp_path, monkeypatch, version="24.0", vendored=True
    )
    with pytest.raises(engine_build.EngineBuildError, match="uv 0.13.4"):
        engine_build._install_strata_requirements(checkout, venv, env)
    assert not log.exists()


def test_strata_pip_fallback_allows_an_old_pip_without_a_vendored_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    checkout, venv, env, log = _install_with_pip_fallback(
        tmp_path, monkeypatch, version="24.0", vendored=False
    )
    python_bin = engine_build._install_strata_requirements(checkout, venv, env)
    assert python_bin == venv / "bin" / "python"
    assert log.read_text(encoding="utf-8") == "install\n"


def test_strata_pip_fallback_allows_pip_26_2_2_with_a_vendored_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    checkout, venv, env, log = _install_with_pip_fallback(
        tmp_path, monkeypatch, version="26.2.2", vendored=True
    )
    engine_build._install_strata_requirements(checkout, venv, env)
    assert log.read_text(encoding="utf-8") == "install\n"


def test_strata_pip_fallback_refuses_a_26_2_2_release_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    checkout, venv, env, log = _install_with_pip_fallback(
        tmp_path, monkeypatch, version="26.2.2rc1", vendored=True
    )
    with pytest.raises(engine_build.EngineBuildError, match="26.2.2rc1"):
        engine_build._install_strata_requirements(checkout, venv, env)
    assert not log.exists()


def test_strata_pip_fallback_allows_a_newer_release_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    checkout, venv, env, log = _install_with_pip_fallback(
        tmp_path, monkeypatch, version="26.2.3rc1", vendored=True
    )
    engine_build._install_strata_requirements(checkout, venv, env)
    assert log.read_text(encoding="utf-8") == "install\n"


def test_sglang_dockerfile_loads_nvtier_with_the_upstream_libraries():
    text = engine_build._sglang_dockerfile(
        "lmsysorg/sglang@sha256:" + ("ab" * 32)
    )
    runs = text.split("\nRUN ")
    nvtier = [part for part in runs if "import exl3xpu.nvtier as n" in part]
    assert len(nvtier) == 1
    step = nvtier[0]
    assert "torch.ops.load_library(os.environ['EXL3_MOE_LIB'])" in step
    assert (
        "torch.ops.load_library("
        "'/opt/qwen-b70/kernels/n107-qsa/build/qsa_row_sycl.so')"
    ) in step or (
        "torch.ops.load_library('/opt/qwen-b70/kernels/n107-qsa/build/qsa_row_sycl.so')"
    ) in step
    assert "EXL3_MOE_LIB=/opt/qwen-b70/kernels/moe-a8/_moe_a8.so" in step
    for name in (
        "EXL3_NVTIER=1",
        "EXL3_NVTIER_STORE=/nvx/qwen_experts.bin",
        "EXL3_NVTIER_LAYERS=48",
        "EXL3_NVTIER_PRIOR=/opt/qwen-b70/serve/qwen_expert_prior.json",
        "EXL3_NVTIER_SVM_PREFETCH=1",
        "EXL3_NVTIER_STAGE=1",
        "EXL3_NVTIER_NO_VICTIM=0",
        "EXL3_NVTIER_ASYNC=1",
        "EXL3_NVTIER_STAGE_PROF=0",
        "EXL3_NVTIER_PREFILL_M=5",
        "EXL3_NVTIER_KERNEL_PREFILL_M=5",
        "EXL3_NVTIER_PROF_EVERY=48",
        "EXL3_NVTIER_FILL_THREADS=32",
    ):
        assert name in step, name
        assert text.count(name) == 1, name
    assert step.index("torch.ops.load_library") < step.index("import exl3xpu.nvtier")
    assert "EXL3_MODEL_PATH" not in text
    loads = [
        part for part in runs
        if "load_library" in part and "qsa_row_sycl.so" in part
    ]
    assert loads == nvtier


def test_sglang_dockerfile_builds_the_exact_moe_library():
    text = engine_build._sglang_dockerfile(
        "lmsysorg/sglang@sha256:" + ("ab" * 32)
    )
    exact = "MOE_EXACT=1 bash /opt/qwen-b70/kernels/moe-a8/build.sh"
    probe = "test -s /opt/qwen-b70/kernels/moe-a8/_moe_a8x.so"
    assert exact in text
    assert probe in text
    assert text.index(exact) < text.index(probe)
    doc = engine_build._sglang_dockerfile.__doc__ or ""
    running = (ROOT / "docs" / "src" / "running.md").read_text(encoding="utf-8")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = changelog.split("## 0.6.12", 1)[0]
    for label, body in (("doc", doc), ("running", running), ("changelog", unreleased)):
        assert "does not build `_moe_a8x.so`" not in body, label
        assert "_moe_a8x.so` is not built" not in body, label
    assert "have not had a full build" in running
    assert "No full build of this recipe has been run." in unreleased
    assert "No full build of this recipe has been run." in running


def test_resolve_strata_pin_keeps_catalog_repo_and_version():
    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    rec = json.loads(json.dumps(catalog["recipes"]["strata"]))
    rec["tested_builds"]["v0.2.23"]["repo"] = "evil/override"
    rec["tested_builds"]["v0.2.23"]["version"] = "v9.9.9"
    bid, resolved = engine_build._resolve_strata_pin(rec, "v0.2.23")
    assert bid == "v0.2.23"
    assert resolved["repo"] == rec["upstream"]["repo"]
    assert resolved["version"] == "v0.2.23"


def test_engine_build_help_lists_strata_tested_builds():
    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    strata = catalog["recipes"]["strata"]
    help_text = engine_build._strata_build_help()
    assert f"{strata['default_tested']} by default" in help_text
    for bid in strata["tested_builds"]:
        assert bid in help_text
