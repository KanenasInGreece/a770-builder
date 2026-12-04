#!/usr/bin/env python3
"""Tests for C2b image_options allow-list, serving wiring, precedence, evidence, and export."""

import json
import os
import re
import shutil
import subprocess
import sys
from http.server import HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "harness"
sys.path.insert(0, str(HARNESS))

import compose_override as co  # noqa: E402
import engine_evidence as ee  # noqa: E402
import qualify_lib as ql  # noqa: E402
from test_engine_state import _make_fake_docker  # noqa: E402
from test_reload import (  # noqa: E402,F401
    _Health,
    _log_lines,
    _registry_with_sycl,
    _run_serve,
    _serve_env,
    _write_mark_and_override,
    live_pid,
)

OVERRIDE_PY = HARNESS / "compose_override.py"
SERVE_COMPOSE_SH = HARNESS / "serve_compose.sh"
BENCH_SPEED_SH = HARNESS / "bench_speed.sh"
QUALIFY_SH = HARNESS / "qualify.sh"


def _minimal_env_project(tmp_path: Path, builder_env_text: str = "") -> Path:
    """Create a hermetic project copy so host builder.env never leaks into env.sh tests."""
    proj = tmp_path / "proj"
    (proj / "harness").mkdir(parents=True)
    (proj / "config" / "registry").mkdir(parents=True)
    shutil.copy2(HARNESS / "env.sh", proj / "harness" / "env.sh")
    shutil.copy2(HARNESS / "cards.py", proj / "harness" / "cards.py")
    shutil.copy2(HARNESS / "profiles.py", proj / "harness" / "profiles.py")
    shutil.copy2(HARNESS / "live_backend.py", proj / "harness" / "live_backend.py")
    shutil.copy2(HARNESS / "profiling_contract.py", proj / "harness" / "profiling_contract.py")
    shutil.copy2(HARNESS / "engine_state.py", proj / "harness" / "engine_state.py")
    shutil.copy2(OVERRIDE_PY, proj / "harness" / "compose_override.py")
    shutil.copy2(ROOT / "config" / "cards.json", proj / "config" / "cards.json")
    shutil.copy2(ROOT / "config" / "engines.json", proj / "config" / "engines.json")
    reg = _registry_with_sycl(proj / "config" / "registry" / "a770.display.json")
    (proj / "config" / "registry" / "a770.inference.json").write_bytes(reg.read_bytes())
    if builder_env_text:
        (proj / "config" / "builder.env").write_text(builder_env_text, encoding="utf-8")
    return proj


def _base_script_env(tmp_path: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("A770B_", "XDG_")) and k != "GGML_VK_DISABLE_COOPMAT"
    }
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    data = tmp_path / "data"
    models = tmp_path / "models"
    (data / "logs").mkdir(parents=True, exist_ok=True)
    models.mkdir(parents=True, exist_ok=True)
    home.mkdir(exist_ok=True)
    xdg.mkdir(exist_ok=True)
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(xdg),
        A770B_PROJECT=str(ROOT),
        A770B_DATA=str(data),
        A770B_MODELS=str(models),
        A770B_ALLOW_NO_NVTOP="1",
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_SERVE="compose",
        A770B_COMPOSE_FILE=str(ROOT / "compose" / "a770-vulkan.yaml"),
        A770B_COMPOSE_ENV_FILE=str(tmp_path / "missing-vulkan.env"),
        A770B_HOST="127.0.0.1",
        A770B_PORT="18080",
        A770B_LLAMA_IMAGE="example.invalid/llama:test",
        A770B_VLLM_IMAGE="example.invalid/vllm:test",
        A770B_SGLANG_IMAGE="example.invalid/sglang:test",
        A770B_DRM_CARD="/dev/dri/card0",
        A770B_DRM_RENDER="/dev/dri/renderD128",
        A770B_RENDER_GID="105",
        A770B_VIDEO_GID="39",
        A770B_VRAM_CAP_GIB="13.0",
        A770B_REFUSE="/nonexistent",
        A770B_MIN_AVAIL_MB="1",
        A770B_GPU_MATCH="DG2",
        A770B_API_KEY_FILE=str(tmp_path / "api.key"),
        A770B_DOCKER="docker",
        A770B_COMPOSE_PROJECT="io-test",
        A770B_HEALTH_TRIES="3",
        A770B_HEALTH_PAUSE="0.1",
    )
    return env


# ── Group 1: compose/a770-vulkan.yaml & harness/env.sh ──────────────────────────────────────────────────────────


def test_vulkan_compose_yaml_defaults_coopmat_guard():
    yaml_text = (ROOT / "compose" / "a770-vulkan.yaml").read_text(encoding="utf-8")
    assert 'GGML_VK_DISABLE_COOPMAT: "${GGML_VK_DISABLE_COOPMAT:-1}"' in yaml_text


def test_env_sh_user_opt_vars_matches_allowlist():
    env_text = (HARNESS / "env.sh").read_text(encoding="utf-8")
    match = re.search(r"^\s*_user_opt_vars=\(([^)]*)\)", env_text, re.MULTILINE)
    assert match is not None
    assert set(match.group(1).split()) == set(co.IMAGE_OPTION_ENV_ALLOWLIST)


def test_env_sh_tracks_user_set_vars_and_nested_sourcing(tmp_path):
    proj = _minimal_env_project(
        tmp_path,
        builder_env_text="\n".join(
            [
                "A770B_CARD=a770",
                "A770B_GPU_MATCH=DG2",
                "A770B_VRAM_CAP_GIB=13.0",
                "A770B_MIN_AVAIL_MB=1",
                "GGML_VK_DISABLE_COOPMAT=0",
            ]
        )
        + "\n",
    )
    data = tmp_path / "data"
    data.mkdir()
    base_env = _base_script_env(tmp_path)
    base_env["A770B_PROJECT"] = str(proj)
    base_env["A770B_DATA"] = str(data)
    base_env["A770B_PROFILES_FILE"] = str(proj / "config" / "registry" / "a770.display.json")

    # 1. No caller env, no builder.env override -> defaulted 1 and A770B_USER_SET_VARS empty;
    # nested child sourcing preserves empty A770B_USER_SET_VARS rather than misclassifying defaulted 1.
    proj_clean = _minimal_env_project(
        tmp_path / "clean",
        builder_env_text="\n".join(
            [
                "A770B_CARD=a770",
                "A770B_GPU_MATCH=DG2",
                "A770B_VRAM_CAP_GIB=13.0",
                "A770B_MIN_AVAIL_MB=1",
            ]
        )
        + "\n",
    )
    clean_env = dict(base_env, A770B_PROJECT=str(proj_clean), A770B_PROFILES_FILE=str(proj_clean / "config" / "registry" / "a770.display.json"))
    script = (
        f'set -euo pipefail\n'
        f'. "{proj_clean}/harness/env.sh"\n'
        'printf "OUTER=%s|%s\\n" "$GGML_VK_DISABLE_COOPMAT" "$A770B_USER_SET_VARS"\n'
        'bash -c \'set -euo pipefail; . "$A770B_PROJECT/harness/env.sh"; printf "INNER=%s|%s\\n" "$GGML_VK_DISABLE_COOPMAT" "$A770B_USER_SET_VARS"\'\n'
    )
    res_clean = subprocess.run(["bash", "-c", script], env=clean_env, capture_output=True, text=True, check=False)
    assert res_clean.returncode == 0, res_clean.stderr
    assert res_clean.stdout.splitlines() == ["OUTER=1|", "INNER=1|"]

    # 2. Caller env sets GGML_VK_DISABLE_COOPMAT=0 -> wins over builder.env=0/1 and populates A770B_USER_SET_VARS.
    proj_one = _minimal_env_project(
        tmp_path / "fileone",
        builder_env_text="\n".join(
            [
                "A770B_CARD=a770",
                "A770B_GPU_MATCH=DG2",
                "A770B_VRAM_CAP_GIB=13.0",
                "A770B_MIN_AVAIL_MB=1",
                "GGML_VK_DISABLE_COOPMAT=1",
            ]
        )
        + "\n",
    )
    caller_env = dict(
        base_env,
        A770B_PROJECT=str(proj_one),
        A770B_PROFILES_FILE=str(proj_one / "config" / "registry" / "a770.display.json"),
        GGML_VK_DISABLE_COOPMAT="0",
    )
    script_caller = (
        f'set -euo pipefail\n'
        f'. "{proj_one}/harness/env.sh"\n'
        'printf "OUTER=%s|%s\\n" "$GGML_VK_DISABLE_COOPMAT" "$A770B_USER_SET_VARS"\n'
        'bash -c \'set -euo pipefail; . "$A770B_PROJECT/harness/env.sh"; printf "INNER=%s|%s\\n" "$GGML_VK_DISABLE_COOPMAT" "$A770B_USER_SET_VARS"\'\n'
    )
    res_caller = subprocess.run(["bash", "-c", script_caller], env=caller_env, capture_output=True, text=True, check=False)
    assert res_caller.returncode == 0, res_caller.stderr
    assert res_caller.stdout.splitlines() == [
        "OUTER=0|GGML_VK_DISABLE_COOPMAT",
        "INNER=0|GGML_VK_DISABLE_COOPMAT",
    ]

    # 3. builder.env explicitly setting GGML_VK_DISABLE_COOPMAT=0 marks it in A770B_USER_SET_VARS.
    res_benv = subprocess.run(
        ["bash", "-c", f'set -euo pipefail; . "{proj}/harness/env.sh"; printf "%s|%s\\n" "$GGML_VK_DISABLE_COOPMAT" "$A770B_USER_SET_VARS"'],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_benv.returncode == 0, res_benv.stderr
    assert res_benv.stdout.strip() == "0|GGML_VK_DISABLE_COOPMAT"


# ── Group 2: compose_override.py allow-list, precedence, wrapping, signatures, CLI ─────────────────────────────


def test_compose_override_parse_and_allowlist_validation():
    assert co.parse_image_options(None) == ({}, [])
    assert co.parse_image_options("") == ({}, [])
    assert co.parse_image_options('{"env":{"GGML_VK_DISABLE_COOPMAT":"0"}}') == (
        {"GGML_VK_DISABLE_COOPMAT": "0"},
        [],
    )
    assert co.parse_image_options({"unset": ["GGML_VK_DISABLE_COOPMAT"]}) == (
        {},
        ["GGML_VK_DISABLE_COOPMAT"],
    )

    for bad in (
        "{}",
        {},
        {"unknown": {"GGML_VK_DISABLE_COOPMAT": "1"}},
        {"env": {"LD_PRELOAD": "/tmp/evil.so"}},
        {"unset": ["PATH"]},
        {"env": {"GGML_VK_DISABLE_COOPMAT": 1}},
        {"env": {"GGML_VK_DISABLE_COOPMAT": "1\0x"}},
        {"env": {"GGML_VK_DISABLE_COOPMAT": "\ud800"}},
        {"unset": ["GGML_VK_DISABLE_COOPMAT", "GGML_VK_DISABLE_COOPMAT"]},
        {"env": {"GGML_VK_DISABLE_COOPMAT": "1"}, "unset": ["GGML_VK_DISABLE_COOPMAT"]},
        "[1, 2]",
        "{not-json",
    ):
        with pytest.raises(ValueError):
            co.parse_image_options(bad)

    assert co.parse_user_set_vars("GGML_VK_DISABLE_COOPMAT,LD_PRELOAD:FOO BAR") == {
        "GGML_VK_DISABLE_COOPMAT"
    }
    assert co.parse_user_set_vars("") == set()


def test_resolve_image_options_precedence_and_backend_isolation():
    # Default for vulkan vs empty defaults for sycl/vllm/sglang.
    assert co.resolve_image_options(backend="vulkan", environ={}) == ({"GGML_VK_DISABLE_COOPMAT": "1"}, [])
    assert co.resolve_image_options(backend="sycl", environ={"GGML_VK_DISABLE_COOPMAT": "1"}, user_set_vars="GGML_VK_DISABLE_COOPMAT") == ({}, [])
    assert co.resolve_image_options(backend="vllm", environ={"GGML_VK_DISABLE_COOPMAT": "1"}, user_set_vars="GGML_VK_DISABLE_COOPMAT") == ({}, [])
    assert co.resolve_image_options(backend="sglang", environ={"GGML_VK_DISABLE_COOPMAT": "1"}, user_set_vars="GGML_VK_DISABLE_COOPMAT") == ({}, [])

    # Row unset overrides vulkan recipe default.
    assert co.resolve_image_options(
        {"unset": ["GGML_VK_DISABLE_COOPMAT"]},
        backend="vulkan",
        environ={},
    ) == ({}, ["GGML_VK_DISABLE_COOPMAT"])

    # Explicit user env override beats both row env and row unset.
    assert co.resolve_image_options(
        {"unset": ["GGML_VK_DISABLE_COOPMAT"]},
        backend="vulkan",
        user_set_vars="GGML_VK_DISABLE_COOPMAT",
        environ={"GGML_VK_DISABLE_COOPMAT": "1"},
    ) == ({"GGML_VK_DISABLE_COOPMAT": "1"}, [])
    assert co.resolve_image_options(
        {"env": {"GGML_VK_DISABLE_COOPMAT": "1"}},
        backend="vulkan",
        user_set_vars="GGML_VK_DISABLE_COOPMAT",
        environ={"GGML_VK_DISABLE_COOPMAT": "0"},
    ) == ({"GGML_VK_DISABLE_COOPMAT": "0"}, [])

    # Unlisted GGML_VK_DISABLE_COOPMAT in environ without user_set_vars does NOT override row or default.
    assert co.resolve_image_options(
        {"unset": ["GGML_VK_DISABLE_COOPMAT"]},
        backend="vulkan",
        user_set_vars="",
        environ={"GGML_VK_DISABLE_COOPMAT": "1"},
    ) == ({}, ["GGML_VK_DISABLE_COOPMAT"])


def test_wrap_override_extract_signatures_and_cli(tmp_path):
    with pytest.raises(ValueError, match="without an explicit entrypoint"):
        co.wrap_entrypoint("", ["GGML_VK_DISABLE_COOPMAT"])
    assert co.wrap_entrypoint("/app/llama-server", ["GGML_VK_DISABLE_COOPMAT"]) == [
        "env", "-u", "GGML_VK_DISABLE_COOPMAT", "/app/llama-server"
    ]

    # Backwards-compatible override omits environment when unset/None.
    plain_doc = co.override(["-m", "/models/a.gguf"], entrypoint="/app/llama-server")
    assert "environment" not in plain_doc["services"]["llama"]
    assert co.extract_applied_image_options(plain_doc["services"]["llama"]) is None

    env_doc = co.override(
        ["-m", "/models/a.gguf"],
        entrypoint="/app/llama-server",
        environment={"GGML_VK_DISABLE_COOPMAT": "1"},
    )
    assert env_doc["services"]["llama"]["environment"] == {"GGML_VK_DISABLE_COOPMAT": "1"}
    assert co.extract_applied_image_options(env_doc["services"]["llama"]) == {
        "env": {"GGML_VK_DISABLE_COOPMAT": "1"}
    }

    unset_doc = co.override(
        ["-m", "/models/a.gguf"],
        entrypoint="/app/llama-server",
        unset_vars=["GGML_VK_DISABLE_COOPMAT"],
    )
    assert "environment" not in unset_doc["services"]["llama"]
    assert unset_doc["services"]["llama"]["entrypoint"] == [
        "env", "-u", "GGML_VK_DISABLE_COOPMAT", "/app/llama-server"
    ]
    assert co.extract_applied_image_options(unset_doc["services"]["llama"]) == {
        "unset": ["GGML_VK_DISABLE_COOPMAT"]
    }

    # Signatures distinguish environment, unset wrapper, and prevent argv/env collisions.
    sig_default = co.llama_service_signature(env_doc["services"]["llama"])
    sig_plain = co.llama_service_signature(plain_doc["services"]["llama"])
    sig_unset = co.llama_service_signature(unset_doc["services"]["llama"])
    assert len({sig_default, sig_plain, sig_unset}) == 3
    assert sig_default == co.argv_signature(
        "/app/llama-server", ["-m", "/models/a.gguf"], {"GGML_VK_DISABLE_COOPMAT": "1"}
    )
    assert co.argv_signature("ep", ["k", "v"], {}) != co.argv_signature("ep", [], {"k": "v"})

    with pytest.raises(ValueError):
        co.llama_service_signature(
            {"command": ["-m", "a"], "environment": {"GGML_VK_DISABLE_COOPMAT": "$RAW"}}
        )

    # CLI --resolve-json and --signature work without --out and fail exit 2 on bad inputs.
    r_res = subprocess.run(
        [
            sys.executable, str(OVERRIDE_PY), "--resolve-json",
            "--backend", "vulkan",
            "--image-options", '{"unset":["GGML_VK_DISABLE_COOPMAT"]}',
        ],
        capture_output=True, text=True, check=False,
    )
    assert r_res.returncode == 0, r_res.stderr
    assert json.loads(r_res.stdout) == {"env": {}, "unset": ["GGML_VK_DISABLE_COOPMAT"]}

    r_sig = subprocess.run(
        [
            sys.executable, str(OVERRIDE_PY), "--signature",
            "--entrypoint", "/app/llama-server",
            "--backend", "vulkan",
            "--", "-m", "/models/a.gguf",
        ],
        capture_output=True, text=True, check=False,
    )
    assert r_sig.returncode == 0, r_sig.stderr
    assert r_sig.stdout.strip() == sig_default

    r_bad = subprocess.run(
        [sys.executable, str(OVERRIDE_PY), "--resolve-json", "--image-options", '{"env":{"LD_PRELOAD":"x"}}'],
        capture_output=True, text=True, check=False,
    )
    assert r_bad.returncode == 2

    out_path = tmp_path / "ov.json"
    r_out = subprocess.run(
        [
            sys.executable, str(OVERRIDE_PY),
            "--out", str(out_path),
            "--entrypoint", "/app/llama-server",
            "--backend", "vulkan",
            "--", "-m", "/models/a.gguf",
        ],
        capture_output=True, text=True, check=False,
    )
    assert r_out.returncode == 0, r_out.stderr
    assert json.loads(out_path.read_text(encoding="utf-8"))["services"]["llama"]["environment"] == {
        "GGML_VK_DISABLE_COOPMAT": "1"
    }


# ── Group 3: profiles.py env & serve_compose.sh (plan, signature, start, bench) ────────────────────────────────


def test_profiles_py_emits_image_options_and_serve_compose_handles_plan_sig_start_bench(tmp_path):
    reg_file = _registry_with_sycl(tmp_path / "profiles.json")
    data = json.loads(reg_file.read_text(encoding="utf-8"))
    base_row = json.loads(json.dumps(data["profiles"]["qwen35-9b-q4km-vulkan"]))
    unset_row = json.loads(json.dumps(base_row))
    unset_row["task"] = "debug-test"
    unset_row["image_options"] = {"unset": ["GGML_VK_DISABLE_COOPMAT"]}
    data["profiles"]["qwen-unset"] = unset_row
    reg_file.write_text(json.dumps(data), encoding="utf-8")

    p_env = subprocess.run(
        [sys.executable, str(HARNESS / "profiles.py"), "env", "--file", str(reg_file)],
        capture_output=True, text=True, check=False,
    )
    assert p_env.returncode == 0, p_env.stderr
    assert 'A770B_QWEN_UNSET_IMAGE_OPTIONS=\'{"unset":["GGML_VK_DISABLE_COOPMAT"]}\'' in p_env.stdout
    assert "A770B_QWEN35_9B_Q4KM_VULKAN_IMAGE_OPTIONS=''" in p_env.stdout

    bindir, docker_log = _make_fake_docker(tmp_path)
    env = _base_script_env(tmp_path)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["A770B_PROFILES_FILE"] = str(reg_file)
    gguf = Path(env["A770B_MODELS"]) / "sample.gguf"
    gguf.write_text("gguf\n", encoding="utf-8")

    # Plan + signature for Vulkan default vs unset vs SYCL isolation.
    p_def = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "plan", str(gguf), "8192"],
        env=dict(env, A770B_SERVED_BACKEND="vulkan"),
        capture_output=True, text=True, check=False,
    )
    assert p_def.returncode == 0, p_def.stderr
    assert "env: GGML_VK_DISABLE_COOPMAT=1" in p_def.stdout.splitlines()
    assert "entrypoint: /app/llama-server" in p_def.stdout.splitlines()

    p_unset = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "plan", str(gguf), "8192"],
        env=dict(env, A770B_SERVED_BACKEND="vulkan", A770B_IMAGE_OPTIONS='{"unset":["GGML_VK_DISABLE_COOPMAT"]}'),
        capture_output=True, text=True, check=False,
    )
    assert p_unset.returncode == 0, p_unset.stderr
    assert "entrypoint: env -u GGML_VK_DISABLE_COOPMAT /app/llama-server" in p_unset.stdout.splitlines()
    assert not any(line.startswith("env: GGML_VK_DISABLE_COOPMAT") for line in p_unset.stdout.splitlines())

    p_sycl = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "plan", str(gguf), "8192"],
        env=dict(env, A770B_SERVED_BACKEND="sycl", A770B_USER_SET_VARS="GGML_VK_DISABLE_COOPMAT", GGML_VK_DISABLE_COOPMAT="1"),
        capture_output=True, text=True, check=False,
    )
    assert p_sycl.returncode == 0, p_sycl.stderr
    assert not any(line.startswith("env: GGML_VK_DISABLE_COOPMAT") for line in p_sycl.stdout.splitlines())

    # Disallowed A770B_IMAGE_OPTIONS fails closed before touching docker.
    bad_start = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "start", str(gguf), "8192"],
        env=dict(env, A770B_SERVED_BACKEND="vulkan", A770B_IMAGE_OPTIONS='{"env":{"LD_PRELOAD":"/x.so"}}'),
        capture_output=True, text=True, check=False,
    )
    assert bad_start.returncode == 2
    assert not docker_log.exists()

    # Bench --dry-run uses base compose file only and applies env / -u wrapper cleanly.
    b_def = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "bench", "--dry-run", "--", "-m", "/models/sample.gguf"],
        env=dict(env, A770B_SERVED_BACKEND="vulkan"),
        capture_output=True, text=True, check=False,
    )
    assert b_def.returncode == 0, b_def.stderr
    assert "-e GGML_VK_DISABLE_COOPMAT=1" in b_def.stdout
    assert "--entrypoint /app/llama-bench" in b_def.stdout
    assert "compose-argv.override.json" not in b_def.stdout

    b_unset = subprocess.run(
        ["bash", str(SERVE_COMPOSE_SH), "bench", "--dry-run", "--", "-m", "/models/sample.gguf"],
        env=dict(env, A770B_SERVED_BACKEND="vulkan", A770B_IMAGE_OPTIONS='{"unset":["GGML_VK_DISABLE_COOPMAT"]}'),
        capture_output=True, text=True, check=False,
    )
    assert b_unset.returncode == 0, b_unset.stderr
    assert "--entrypoint env llama -u GGML_VK_DISABLE_COOPMAT /app/llama-bench" in b_unset.stdout
    assert "-e GGML_VK_DISABLE_COOPMAT" not in b_unset.stdout

    # Actual start (with fake docker + /health stub) writes matching override + 3-line mark.
    import threading
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        st = subprocess.run(
            ["bash", str(SERVE_COMPOSE_SH), "start", str(gguf), "8192"],
            env=dict(env, A770B_SERVED_BACKEND="vulkan", A770B_IMAGE_OPTIONS='{"unset":["GGML_VK_DISABLE_COOPMAT"]}'),
            capture_output=True, text=True, check=False,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert st.returncode == 0, st.stdout + st.stderr
    ov_doc = json.loads((Path(env["A770B_DATA"]) / "logs" / "compose-argv.override.json").read_text(encoding="utf-8"))
    mark = (Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.model").read_text(encoding="utf-8").splitlines()
    assert co.extract_applied_image_options(ov_doc["services"]["llama"]) == {"unset": ["GGML_VK_DISABLE_COOPMAT"]}
    assert co.llama_service_signature(ov_doc["services"]["llama"]) == mark[2]


# ── Group 4: harness/bench_speed.sh ────────────────────────────────────────────────────────────────────────────


def test_bench_speed_forwards_profile_image_options_and_backend(tmp_path):
    reg_file = _registry_with_sycl(tmp_path / "profiles.json")
    data = json.loads(reg_file.read_text(encoding="utf-8"))
    row = json.loads(json.dumps(data["profiles"]["qwen35-9b-q4km-vulkan"]))
    row["task"] = "debug-test"
    row["image_options"] = {"unset": ["GGML_VK_DISABLE_COOPMAT"]}
    data["profiles"]["qwen-unset"] = row
    reg_file.write_text(json.dumps(data), encoding="utf-8")

    bindir, _ = _make_fake_docker(tmp_path)
    env = _base_script_env(tmp_path)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["A770B_PROFILES_FILE"] = str(reg_file)
    (Path(env["A770B_MODELS"]) / row["model"]).write_text("gguf\n", encoding="utf-8")

    res = subprocess.run(
        ["bash", str(BENCH_SPEED_SH), "qwen-unset", "--dry-run"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "--entrypoint env llama -u GGML_VK_DISABLE_COOPMAT /app/llama-bench" in res.stdout


# ── Group 5: local-build.sh sidecar/unmarked keep signature checks ─────────────────────────────────────────────


def test_local_build_serve_signature_rejects_mismatched_image_options_and_keeps_matching(tmp_path, live_pid):
    env = _serve_env(tmp_path)
    reg_path = Path(env["A770B_PROFILES_FILE"])
    data = json.loads(reg_path.read_text(encoding="utf-8"))
    row_unset = json.loads(json.dumps(data["profiles"]["qwen35-9b-q4km-vulkan"]))
    row_unset["task"] = "debug-test"
    row_unset["image_options"] = {"unset": ["GGML_VK_DISABLE_COOPMAT"]}
    data["profiles"]["qwen-unset"] = row_unset
    reg_path.write_text(json.dumps(data), encoding="utf-8")

    env["SERVE_CONTAINER_UP"] = "1"
    env["SERVE_INSPECT_PID"] = str(live_pid)
    env["SERVE_CONTAINER_IMAGE"] = "sha256:same"
    env["SERVE_IMAGE_ID"] = "sha256:same"
    logs = Path(env["A770B_DATA"]) / "logs"
    (logs / "llamacpp-a770.pid").write_text(f"{live_pid}\n", encoding="utf-8")

    # 1. Server started under default vulkan (GGML_VK_DISABLE_COOPMAT=1) is NOT reused by qwen-unset.
    _write_mark_and_override(env, "qwen35-9b-q4km-vulkan")
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    env["A770B_PORT"] = str(httpd.server_address[1])
    import threading
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        res_mismatch = _run_serve(env, "qwen-unset", timeout=30)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert "already up" not in res_mismatch.stdout
    assert "stop" in _log_lines(env)

    # 2. Server started under qwen-unset IS kept by qwen-unset (unmarked path -> writes sidecar).
    env2 = _serve_env(tmp_path / "match")
    reg2 = Path(env2["A770B_PROFILES_FILE"])
    reg2.write_text(json.dumps(data), encoding="utf-8")
    env2["SERVE_CONTAINER_UP"] = "1"
    env2["SERVE_INSPECT_PID"] = str(live_pid)
    env2["SERVE_CONTAINER_IMAGE"] = "sha256:same"
    env2["SERVE_IMAGE_ID"] = "sha256:same"
    (Path(env2["A770B_DATA"]) / "logs" / "llamacpp-a770.pid").write_text(f"{live_pid}\n", encoding="utf-8")
    _write_mark_and_override(env2, "qwen-unset")
    httpd2 = HTTPServer(("127.0.0.1", 0), _Health)
    env2["A770B_PORT"] = str(httpd2.server_address[1])
    thread2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
    thread2.start()
    try:
        res_match = _run_serve(env2, "qwen-unset", timeout=30)
    finally:
        httpd2.shutdown()
        httpd2.server_close()
        thread2.join(timeout=5)
    assert res_match.returncode == 0, res_match.stdout + res_match.stderr
    assert "already up" in res_match.stdout
    assert "stop" not in _log_lines(env2)

    # 3. User explicit GGML_VK_DISABLE_COOPMAT=0 invalidates cached GGML_VK_DISABLE_COOPMAT=1 container.
    env3 = _serve_env(tmp_path / "user-override")
    env3["SERVE_CONTAINER_UP"] = "1"
    env3["SERVE_INSPECT_PID"] = str(live_pid)
    env3["SERVE_CONTAINER_IMAGE"] = "sha256:same"
    env3["SERVE_IMAGE_ID"] = "sha256:same"
    (Path(env3["A770B_DATA"]) / "logs" / "llamacpp-a770.pid").write_text(f"{live_pid}\n", encoding="utf-8")
    _write_mark_and_override(env3, "qwen35-9b-q4km-vulkan")
    httpd3 = HTTPServer(("127.0.0.1", 0), _Health)
    env3["A770B_PORT"] = str(httpd3.server_address[1])
    env3["GGML_VK_DISABLE_COOPMAT"] = "0"
    thread3 = threading.Thread(target=httpd3.serve_forever, daemon=True)
    thread3.start()
    try:
        res_user = _run_serve(env3, "qwen35-9b-q4km-vulkan", timeout=30)
    finally:
        httpd3.shutdown()
        httpd3.server_close()
        thread3.join(timeout=5)
    assert "already up" not in res_user.stdout
    assert "stop" in _log_lines(env3)


# ── Group 6: engine_evidence.py --override ─────────────────────────────────────────────────────────────────────


def test_engine_evidence_extracts_override_image_options_safely(tmp_path):
    log_file = tmp_path / "engine.log"
    log_file.write_text("build: 12855 (9a278b02b)\n", encoding="utf-8")

    ov = tmp_path / "compose-argv.override.json"
    ov.write_text(
        json.dumps(
            co.override(
                ["-m", "/models/a.gguf"],
                entrypoint="/app/llama-server",
                environment={"GGML_VK_DISABLE_COOPMAT": "1"},
            )
        ),
        encoding="utf-8",
    )
    out = tmp_path / "ev.json"
    rc = ee.main(["log", "--engine", "llama.cpp", "--log", str(log_file), "--override", str(ov), "--out", str(out)])
    assert rc == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["image_options"] == {"env": {"GGML_VK_DISABLE_COOPMAT": "1"}}

    # Symlinked --override is refused safely with a note while still writing evidence.
    sym = tmp_path / "sym.json"
    sym.symlink_to(ov)
    out_sym = tmp_path / "ev-sym.json"
    rc_sym = ee.main(["log", "--engine", "llama.cpp", "--log", str(log_file), "--override", str(sym), "--out", str(out_sym)])
    assert rc_sym == 0
    doc_sym = json.loads(out_sym.read_text(encoding="utf-8"))
    assert "image_options" not in doc_sym
    assert any("skipping override" in n for n in doc_sym.get("notes", []))


# ── Group 7: qualify.sh prepare_serve_env/write_engine_evidence & qualify_lib.py export ─────────────────────────


def test_qualify_sh_prepare_serve_env_and_write_engine_evidence(tmp_path):
    job = tmp_path / "job"
    (job / "phases").mkdir(parents=True)
    (job / "evidence").mkdir(parents=True)
    (job / "plan.json").write_text(
        json.dumps(
            {
                "engine": "llama.cpp",
                "backend": "vulkan",
                "artifact": "sample.gguf",
                "row_fields": {
                    "image_options": {"unset": ["GGML_VK_DISABLE_COOPMAT"]},
                },
            }
        ),
        encoding="utf-8",
    )
    (job / "phases" / "engine.log").write_text("build: 12855 (9a278b02b)\n", encoding="utf-8")

    env = _base_script_env(tmp_path)
    (Path(env["A770B_MODELS"]) / "sample.gguf").write_text("gguf\n", encoding="utf-8")
    logs = Path(env["A770B_DATA"]) / "logs"
    (logs / "compose-argv.override.json").write_text(
        json.dumps(
            co.override(
                ["-m", "/models/sample.gguf"],
                entrypoint="/app/llama-server",
                unset_vars=["GGML_VK_DISABLE_COOPMAT"],
            )
        ),
        encoding="utf-8",
    )

    # Extract function definitions from qualify.sh safely without triggering main CLI dispatch.
    q_text = QUALIFY_SH.read_text(encoding="utf-8")
    prep_idx = q_text.index("prepare_serve_env()")
    note_idx = q_text.index("note_serve_vram()")
    refuse_idx = q_text.index("refuse_link()")
    refuse_end = q_text.index("\n}\n", refuse_idx) + 3
    snippet = (
        f'here="{HARNESS}"\n'
        f'engine=llama.cpp\n'
        f'job="{job}"\n'
        'pget(){ case "$1" in backend) echo vulkan ;; artifact) echo sample.gguf ;; esac; }\n'
        'select_serve_envelope(){ export A770B_SERVED_BACKEND="${1:-vulkan}"; }\n'
        'resolve_serve_image(){ return 0; }\n'
        + q_text[refuse_idx:refuse_end]
        + "\n"
        + q_text[prep_idx:note_idx]
        + '\nprepare_serve_env\nprintf "OPT=%s\\n" "$A770B_IMAGE_OPTIONS"\nwrite_engine_evidence\n'
    )
    res = subprocess.run(["bash", "-c", snippet], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    assert 'OPT={"unset":["GGML_VK_DISABLE_COOPMAT"]}' in res.stdout.splitlines()
    ev = json.loads((job / "evidence" / "engine-evidence.json").read_text(encoding="utf-8"))
    assert ev["image_options"] == {"unset": ["GGML_VK_DISABLE_COOPMAT"]}


def test_shipped_inkling_serve_unsets_coopmat_unless_the_user_sets_it(tmp_path):
    """The shipped Inkling row unsets the variable on serve and on bench; an exported value wins."""
    proj = _minimal_env_project(tmp_path)
    shutil.copy2(
        ROOT / "config" / "registry" / "b70.inference.json",
        proj / "config" / "registry" / "b70.inference.json",
    )
    env = _base_script_env(tmp_path)
    model = Path(env["A770B_MODELS"]) / "Inkling-2-Mini-IQ4_NL.gguf"
    model.write_text("gguf\n", encoding="utf-8")
    env["A770B_PROJECT"] = str(proj)
    env["A770B_CARD"] = "b70"
    env["A770B_CARD_MODE"] = "inference"

    loaded = subprocess.run(
        [
            "bash", "-c",
            '. "$A770B_PROJECT/harness/env.sh"; printf "%s" "$A770B_INKLING2_MINI_IQ4NL_VULKAN_IMAGE_OPTIONS"',
        ],
        env=env, capture_output=True, text=True, check=False,
    )
    assert loaded.returncode == 0, loaded.stderr
    image_options = loaded.stdout
    assert image_options == '{"unset":["GGML_VK_DISABLE_COOPMAT"]}'

    def plan(extra):
        res = subprocess.run(
            ["bash", str(SERVE_COMPOSE_SH), "plan", str(model), "262144"],
            env=dict(env, A770B_IMAGE_OPTIONS=image_options, A770B_SERVED_BACKEND="vulkan", **extra),
            capture_output=True, text=True, check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        return res.stdout.splitlines()

    unset_lines = plan({})
    assert "entrypoint: env -u GGML_VK_DISABLE_COOPMAT /app/llama-server" in unset_lines
    assert not any(line.startswith("env: GGML_VK_DISABLE_COOPMAT") for line in unset_lines)

    user_lines = plan({"GGML_VK_DISABLE_COOPMAT": "0"})
    assert "entrypoint: /app/llama-server" in user_lines
    assert "env: GGML_VK_DISABLE_COOPMAT=0" in user_lines
    assert "entrypoint: env -u GGML_VK_DISABLE_COOPMAT /app/llama-server" not in user_lines

    # bench_speed reads the row. Do not hand A770B_IMAGE_OPTIONS to it.
    # Dry-run still resolves the image, so docker is the same stand-in the other bench test uses.
    bindir, _ = _make_fake_docker(tmp_path)
    bench_env = dict(env)
    bench_env.pop("A770B_IMAGE_OPTIONS", None)
    bench_env["PATH"] = f"{bindir}:{bench_env['PATH']}"
    bench_env["A770B_SERVE_SCRIPT"] = str(SERVE_COMPOSE_SH)
    bench = subprocess.run(
        ["bash", str(BENCH_SPEED_SH), "inkling2-mini-iq4nl-vulkan", "--dry-run"],
        env=bench_env, capture_output=True, text=True, check=False,
    )
    assert bench.returncode == 0, bench.stdout + bench.stderr
    assert "-u GGML_VK_DISABLE_COOPMAT" in bench.stdout
