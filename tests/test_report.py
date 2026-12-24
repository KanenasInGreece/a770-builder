#!/usr/bin/env python3
"""`local-build.sh report`: the groups it prints, and that it changes and starts nothing.

A copy of the project in tmp_path, the fake container runtime from test_serve_compose and empty stand-in files for
weights and device nodes. No server, no GPU, no network.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from test_serve_compose import _fake_runtime, _make_bin  # noqa: E402

ROWS = json.loads((ROOT / "config" / "registry" / "a770.display.json").read_text(encoding="utf-8"))["profiles"]
QWEN = "qwen35-9b-q4km-vulkan"
GEMMA = "gemma4-8b-e4b-q4km-vulkan"
IMAGE = "example.invalid/llama:local"
REFUSED = "33ed2a8936e94ac893a50eed3d2958141d352198233d107e58c1c7ee3b96a9b4"


class Host:
    def __init__(self, tmp_path):
        self.root = tmp_path
        self.project = tmp_path / "project"
        for name in ("harness", "skills", "compose", "config"):
            shutil.copytree(ROOT / name, self.project / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.env", "builder.env"))
        (self.project / "kit").mkdir()
        shutil.copy(ROOT / "kit" / "suite.json", self.project / "kit")
        shutil.copy(ROOT / "VERSION", self.project)
        self.models = tmp_path / "models"
        self.models.mkdir()
        bin_, self.log = _fake_runtime(tmp_path, running=False)
        self.curl_log = tmp_path / "curl.log"
        _make_bin(bin_, "curl", f'echo "$*" >> {self.curl_log}')
        node = tmp_path / "node"
        node.write_text("")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("A770B_", "DOCKER_", "CONTAINER", "PODMAN_", "NOVICT",
                                         "PYTHONDONTWRITEBYTECODE"))}
        self.env.update(
            PATH=f"{bin_}:{self.env['PATH']}", HOME=str(tmp_path / "home"), XDG_CONFIG_HOME=str(tmp_path / "xdg"),
            A770B_PROJECT=str(self.project), A770B_DATA=str(tmp_path / "data"), A770B_CARD="a770",
            A770B_CARD_MODE="display", A770B_MODELS=str(self.models), A770B_VRAM_CAP_GIB="13.0",
            A770B_API_KEY_FILE=str(tmp_path / "api.key"), A770B_PROFILES_FILE="", A770B_LLAMA_IMAGE=IMAGE,
            A770B_DRM_CARD=str(node), A770B_DRM_RENDER=str(node), A770B_RENDER_GID="105", A770B_VIDEO_GID="39",
        )

    def run(self, *args, **env):
        return subprocess.run(["bash", str(self.project / "skills" / "local-build" / "scripts" / "local-build.sh"),
                               "report", *args], env=dict(self.env, **env), capture_output=True, text=True)

    def report(self, **env):
        got = self.run("--json", **env)
        assert got.returncode == 0, got.stderr
        return json.loads(got.stdout)

    def docker_calls(self):
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def weights(self, relative):
        path = self.models / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("weights\n")
        return path

    def snapshot(self):
        return {str(p.relative_to(self.root)): (p.stat().st_mtime_ns, p.stat().st_size if p.is_file() else None)
                for p in self.root.rglob("*") if p != self.log}


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def names(report, group):
    return [row["profile"] for row in report["profiles"][group]]


def engine(report, name, backend):
    return next(e for e in report["engines"] if (e["engine"], e["backend"]) == (name, backend))


def test_groups_and_expected_paths(host):
    host.weights(ROWS[QWEN]["model"])
    spare = host.weights("downloads/spare.gguf")
    split = host.weights("split-00001-of-00002.gguf")
    host.weights("split-00002-of-00002.gguf")
    checkpoint = host.weights("checkpoint/config.json").parent
    report = host.report()
    assert (report["card"], report["mode"]) == ("a770", "display")
    assert engine(report, "llama.cpp", "vulkan") == {
        "engine": "llama.cpp", "backend": "vulkan", "usable": True, "reasons": []}
    assert not engine(report, "vllm", "vllm")["usable"]
    assert not engine(report, "strata", "strata")["usable"]
    assert names(report, "runnable") == [QWEN]
    missing = {row["profile"]: row for row in report["profiles"]["weights_missing"]}
    assert set(missing) == set(ROWS) - {QWEN}
    assert missing[GEMMA]["expected"] == [str(host.models / ROWS[GEMMA]["model"])]
    assert missing[GEMMA]["override"] == "A770B_GEMMA4_8B_E4B_Q4KM_VULKAN_MODEL"
    assert report["unprofiled_weights"] == sorted([str(checkpoint), str(spare), str(split)])
    assert report["model_store"] == ""
    assert " · store: (not set)" in host.run().stdout
    assert report["profiles"]["runnable"][0]["location"] == "working"


def test_storage_is_scanned_and_a_partial_working_list_is_absent(host, tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    weight = store / "stored.gguf"
    weight.write_text("weights\n", encoding="utf-8")
    missing = tmp_path / "absent-models"
    report = host.report(
        A770B_MODELS=f"{host.models}:{missing}",
        A770B_MODEL_STORE=str(store),
    )
    assert report["models_dir_present"] is False
    assert report["model_store"] == str(store)
    assert str(weight) in report["unprofiled_weights"]
    text = host.run(A770B_MODELS=f"{host.models}:{missing}", A770B_MODEL_STORE=str(store))
    assert text.returncode == 0, text.stderr
    assert f" · store: {store}" in text.stdout


def test_a_runnable_weight_only_in_storage_says_to_swap_in(host, tmp_path):
    store = tmp_path / "store"
    relative = ROWS[QWEN]["model"]
    weight = store / relative
    weight.parent.mkdir(parents=True, exist_ok=True)
    weight.write_text("weights\n", encoding="utf-8")
    report = host.report(A770B_MODEL_STORE=str(store))
    row = next(item for item in report["profiles"]["runnable"] if item["profile"] == QWEN)
    assert row["location"] == "store"
    assert row["model"] == str(weight)
    text = host.run(A770B_MODEL_STORE=str(store))
    assert text.returncode == 0, text.stderr
    assert f"{weight} (in storage — run swap in for local copy)" in text.stdout


def test_a_split_model_needs_every_shard(host):
    host.weights("big-00001-of-00002.gguf")
    report = host.report(A770B_QWEN35_9B_Q4KM_VULKAN_MODEL="big-00001-of-00002.gguf")
    row = next(r for r in report["profiles"]["weights_missing"] if r["profile"] == QWEN)
    assert row["expected"] == [str(host.models / "big-00002-of-00002.gguf")]
    assert report["unprofiled_weights"] == []


def test_it_changes_nothing_and_only_inspects_images(host):
    host.weights(ROWS[QWEN]["model"])
    before = host.snapshot()
    assert host.run().returncode == 0
    assert host.run("--json").returncode == 0
    assert host.run("--help").returncode == 0
    after = host.snapshot()
    assert after == before
    assert not (host.root / "data").exists() and not (host.root / "api.key").exists()
    assert not host.curl_log.exists()
    calls = host.docker_calls()
    assert calls and all(call.startswith("image inspect ") for call in calls), calls


def test_an_absent_image_makes_the_engine_unusable(host):
    host.weights(ROWS[QWEN]["model"])
    report = host.report(FAKE_DOCKER_MISSING_IMAGES=IMAGE)
    assert engine(report, "llama.cpp", "vulkan")["reasons"] == [f"image {IMAGE} is not present locally"]
    assert names(report, "runnable") == []
    assert names(report, "engine_unusable") == [QWEN]
    text = host.run(FAKE_DOCKER_MISSING_IMAGES=IMAGE).stdout
    assert "weights present, engine not usable here (1)" in text and f"image {IMAGE} is not present" in text


def test_a_refused_image_is_named_as_refused(host):
    report = host.report(A770B_LLAMA_IMAGE=f"example.invalid/llama@sha256:{REFUSED}")
    assert "serve refuses it" in engine(report, "llama.cpp", "vulkan")["reasons"][0]
    assert host.docker_calls() == []


@pytest.mark.parametrize("variable", ["A770B_VLLM_IMAGE", "A770B_SGLANG_IMAGE"])
def test_a_refused_image_of_another_engine_stops_every_container_engine(host, variable):
    host.weights(ROWS[QWEN]["model"])
    report = host.report(**{variable: f"example.invalid/other@sha256:{REFUSED}"})
    for name, backend in (("llama.cpp", "vulkan"), ("llama.cpp", "sycl"), ("vllm", "vllm"), ("sglang", "sglang")):
        assert any("serve refuses it" in r for r in engine(report, name, backend)["reasons"]), backend
    assert names(report, "runnable") == []


def test_a_vllm_rows_own_image_replaces_the_default_one(host):
    rows = json.loads((ROOT / "config" / "registry" / "b70.inference.json").read_text(encoding="utf-8"))["profiles"]
    own = [n for n, r in rows.items() if r["backend"] == "vllm" and r.get("vllm_image")]
    default = [n for n, r in rows.items() if r["backend"] == "vllm" and not r.get("vllm_image")]
    assert own and default
    (host.project / "compose" / "vllm.env").write_text(
        f"A770B_VLLM_IMAGE=example.invalid/vllm@sha256:{REFUSED}\n", encoding="utf-8"
    )
    report = host.report(A770B_CARD="b70", A770B_CARD_MODE="inference")
    reasons = {r["profile"]: r["engine_reasons"] for r in report["profiles"]["weights_missing"]}
    assert not any("serve refuses it" in r for n in own for r in reasons[n])
    assert all(any("serve refuses it" in r for r in reasons[n]) for n in default)


def test_explicit_vllm_env_image_beats_row_image(host):
    rows = json.loads((ROOT / "config" / "registry" / "b70.inference.json").read_text(encoding="utf-8"))["profiles"]
    own = [n for n, r in rows.items() if r["backend"] == "vllm" and r.get("vllm_image")]
    assert own
    report = host.report(A770B_CARD="b70", A770B_CARD_MODE="inference",
                         A770B_VLLM_IMAGE=f"example.invalid/vllm@sha256:{REFUSED}")
    reasons = {r["profile"]: r["engine_reasons"] for r in report["profiles"]["weights_missing"]}
    assert all(any("serve refuses it" in r for r in reasons[n]) for n in own)


def test_engines_lock_makes_engine_usable_without_compose_env_and_creates_no_files(host):
    sys.path.insert(0, str(ROOT / "harness"))
    import engine_state

    host.weights(ROWS[QWEN]["model"])
    data_dir = Path(host.env["A770B_DATA"])
    engine_state.update_lock(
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
                            "image_id": "sha256:" + ("e" * 64),
                        }
                    },
                }
            },
        },
        recipes=engine_state.known_recipes(),
    )
    before = host.snapshot()
    report = host.report(A770B_LLAMA_IMAGE="")
    assert host.snapshot() == before
    assert engine(report, "llama.cpp", "vulkan") == {
        "engine": "llama.cpp", "backend": "vulkan", "usable": True, "reasons": []}
    assert names(report, "runnable") == [QWEN]


def test_corrupt_engines_lock_fails_closed_in_report(host):
    host.weights(ROWS[QWEN]["model"])
    data_dir = Path(host.env["A770B_DATA"])
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "engines.lock.json").write_text("{corrupt", encoding="utf-8")
    report = host.report(A770B_LLAMA_IMAGE="")
    vk = engine(report, "llama.cpp", "vulkan")
    assert not vk["usable"]
    assert any("engines.lock.json.bak" in r and "local-build.sh engine build llama-vulkan" in r for r in vk["reasons"])
    unusable = {r["profile"]: r["reasons"] for r in report["profiles"]["engine_unusable"]}
    assert QWEN in unusable
    assert any("engines.lock.json.bak" in r and "local-build.sh engine build llama-vulkan" in r for r in unusable[QWEN])


@pytest.mark.parametrize("env", [
    {"DOCKER_HOST": "tcp://example.invalid:2375", "DOCKER_CONTEXT": "default"},
    {"DOCKER_HOST": "unix:///run/docker.sock", "CONTAINER_HOST": "ssh://example.invalid"},
    {"CONTAINER_HOST": "tcp://example.invalid:2375", "DOCKER_CONTEXT": "default"},
])
def test_a_remote_host_variable_wins_over_the_context(host, env):
    reasons = engine(host.report(**env), "llama.cpp", "vulkan")["reasons"]
    assert any("is not a local socket" in r for r in reasons)
    assert host.docker_calls() == []


@pytest.mark.parametrize("how", ["variable", "connections", "containers.conf", "unreadable"])
def test_a_podman_that_may_be_remote_is_not_asked(host, how):
    shutil.copy(host.root / "bin" / "docker", host.root / "bin" / "podman")
    config = host.root / "xdg" / "containers"
    config.mkdir(parents=True)
    env = {"A770B_DOCKER": "podman"}
    if how == "variable":
        env["CONTAINER_CONNECTION"] = "elsewhere"
    elif how == "connections":
        (config / "podman-connections.json").write_text(json.dumps({"Connection": {
            "Default": "far", "Connections": {"far": {"URI": "ssh://example.invalid/run/podman.sock"}}}}))
    elif how == "containers.conf":
        (config / "containers.conf").write_text(
            '[engine]\nactive_service = "far"\n[engine.service_destinations.far]\nuri = "ssh://example.invalid"\n')
    else:
        (config / "containers.conf").write_text("not = = toml\n")
    reasons = engine(host.report(**env), "llama.cpp", "vulkan")["reasons"]
    assert any("images were not listed" in r for r in reasons)
    assert host.docker_calls() == []


def test_a_local_podman_is_asked(host):
    shutil.copy(host.root / "bin" / "docker", host.root / "bin" / "podman")
    assert engine(host.report(A770B_DOCKER="podman"), "llama.cpp", "vulkan")["usable"]
    assert host.docker_calls()


def test_an_ignored_row_recipe_is_named_with_the_reason(tmp_path):
    sys.path.insert(0, str(ROOT / "harness"))
    import report

    model = tmp_path / "weights.gguf"
    model.write_text("weights\n", encoding="utf-8")
    image = "example.invalid/llama:local"
    envelopes = {
        backend: {"compose": "", "env_file": "", "values": {"A770B_LLAMA_IMAGE": image}}
        for backend in ("vulkan", "sycl", "vllm", "sglang")
    }
    host_records = {
        "settings": {
            "A770B_PROJECT": str(ROOT),
            "A770B_DATA": str(tmp_path / "data"),
            "A770B_CARD": "a770",
            "A770B_CARD_MODE": "display",
            "A770B_VRAM_CAP_GIB": "13",
            "A770B_GPU_MATCH": "Arc",
            "A770B_MODELS": str(tmp_path),
            "A770B_DOCKER": "docker-not-on-this-path",
            "A770B_PROFILES_FILE": "",
            "A770B_VK_DEVICE_SELECT": "8086:56a0!",
        },
        "note": "",
        "env_values": {"A770B_LLAMA_IMAGE": image},
        "envelopes": envelopes,
        "profiles": [
            {
                "name": "other-backend",
                "engine": "llama.cpp",
                "backend": "vulkan",
                "model": str(model),
                "image": "",
                "recipe": "llama-sycl",
            },
            {
                "name": "same-backend",
                "engine": "llama.cpp",
                "backend": "vulkan",
                "model": str(model),
                "image": "",
                "recipe": "llama-vulkan",
            },
        ],
    }
    built = report.build_report(host_records)
    rows = {row["profile"]: row for group in built["profiles"].values() for row in group}
    ignored = "recipe llama-sycl ignored: catalog backend sycl, not served backend vulkan"
    assert rows["other-backend"]["recipe_ignored"] == ignored
    assert "recipe_ignored" not in rows["same-backend"]
    text = report.render_text(built)
    assert ignored in text
    assert "recipe llama-vulkan ignored" not in text


def test_a_remote_docker_endpoint_is_not_asked(host):
    report = host.report(DOCKER_HOST="ssh://someone@example.invalid")
    reasons = engine(report, "llama.cpp", "vulkan")["reasons"]
    assert reasons == ["DOCKER_HOST is not a local socket, so images were not listed"]
    assert "someone" not in json.dumps(report)
    assert host.docker_calls() == []


def test_secrets_are_not_printed(host):
    (host.root / "api.key").write_text("a770b-secret-key\n")
    envfile = host.project / "compose" / "a770-vulkan.env"
    envfile.write_text("A770B_VIDEO_GID=39" + "\n" + "HF_TOKEN=hf_secret_token" + "\n")
    for args in ((), ("--json",)):
        got = host.run(*args, HF_TOKEN="hf_secret_environment")
        assert got.returncode == 0, got.stderr
        for secret in ("a770b-secret-key", "hf_secret_token", "hf_secret_environment"):
            assert secret not in got.stdout + got.stderr


def test_a_prepared_strata_config_names_its_weights(host):
    config = host.weights("row.strata.json")
    native = host.models / "native.gguf"
    config.write_text(json.dumps({"cwd": str(host.root), "args": ["--native", str(native)]}))
    env = {"A770B_STRATA_CONFIG": str(config), "A770B_STRATA_CTX": "4096"}
    report = host.report(**env)
    row = next(r for r in report["profiles"]["weights_missing"] if r["profile"] == "strata-candidate")
    assert row["expected"] == [str(native)]
    native.write_text("weights\n")
    report = host.report(**env)
    assert "strata-candidate" in names(report, "engine_unusable")
    assert any("prepared config refused" in r for r in engine(report, "strata", "strata")["reasons"])
    assert report["unprofiled_weights"] == []


def test_a_card_with_no_registry_still_reports(host):
    host.weights("spare.gguf")
    report = host.report(A770B_CARD="b580", A770B_CARD_ROLE="builder")
    assert report["note"].startswith("no measured models for card b580")
    assert report["unprofiled_weights"] == [str(host.models / "spare.gguf")]


def test_help_and_a_bad_argument(host):
    got = host.run("--help")
    assert got.returncode == 0 and "--json" in got.stdout and "starts" in got.stdout
    assert host.run("--nope").returncode == 2


def test_strata_config_accepts_config_selector_and_surfaces_card_mismatch(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT / "harness"))
    import report as report_mod
    import strata_managed

    exe = tmp_path / "strata"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    for name in ("tokenizer.json", "vocab.json"):
        (tmp_path / name).write_text("{}")
    cfg = tmp_path / "sample.strata.json"
    cfg.write_text(json.dumps({
        "exe": str(exe), "cwd": str(tmp_path), "tokenizer": str(tmp_path),
        "backend": "sycl", "model_name": "m",
        "env": {"ONEAPI_DEVICE_SELECTOR": "level_zero:1"},
        "args": ["--vram-reserve-mib", "2048"],
    }))
    monkeypatch.setenv("A770B_STRATA_ENGINE_SHA256", strata_managed.file_digest(exe))
    monkeypatch.setenv("A770B_ONEAPI_DEVICE_SELECTOR", "level_zero:gpu")
    monkeypatch.delenv("A770B_STRATA_ONEAPI_DEVICE_SELECTOR", raising=False)
    monkeypatch.setenv("A770B_CARD", "a770")
    monkeypatch.setenv("A770B_GPU_MATCH", "DG2")

    def missing_ze(_selector):
        raise OSError("libze_loader.so.1 not found")

    monkeypatch.setattr(strata_managed, "require_selected_card", missing_ze)
    _assets, _used, refused = report_mod.strata_config(str(cfg))
    assert refused == ""

    def bad_card(_selector):
        raise ValueError("level_zero:1 does not select the configured card")

    monkeypatch.setattr(strata_managed, "require_selected_card", bad_card)
    _assets, _used, refused = report_mod.strata_config(str(cfg))
    assert refused.startswith("prepared config refused: ")
    assert "does not select the configured card" in refused
