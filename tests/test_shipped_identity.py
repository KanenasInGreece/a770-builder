"""Identity keys on the shipped registry rows.

The files under config/registry/ are the rows a card serves. These tests
check that rows for one model file share one artifact, and that a llama.cpp
engine_tested entry agrees with the build text serve evidence stores.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))

import qualify_lib as ql  # noqa: E402

REGISTRY = ROOT / "config" / "registry"

# No engine build was observed for these serves, so they carry no key.
NO_ENGINE = {"flashnext", "flashnext-ram24"}

# Serve evidence stores llama.cpp's "N (commit)" line. b12815 is a shallow
# local build, and that binary prints N as 1.
PRINTED_BUILD = {
    "b10805": "10805 (86b351fd6)",
    "b11870": "11870 (74bca3950)",
    "b12808": "12808 (ed2153e70)",
    "b12855": "12855 (9a278b02b)",
    "b12815": "1 (2a8bf0f)",
}

EXPECTED_ENGINE = {
    ("a770.display.json", "qwen35-9b-q4km-vulkan"): {
        "recipe": "llama-vulkan",
        "build": "b10805",
    },
    ("a770.display.json", "gemma4-8b-e4b-q4km-vulkan"): {
        "recipe": "llama-vulkan",
        "build": "b10805",
    },
    ("a770.display.json", "qwen38-27b-iq3xxs-vulkan"): {
        "recipe": "llama-vulkan",
        "build": "b10805",
    },
    ("a770.inference.json", "qwen35-9b-q4km-vulkan"): {
        "recipe": "llama-vulkan",
        "build": "b10805",
    },
    ("a770.inference.json", "qwen38-27b-iq3s-vulkan"): {
        "recipe": "llama-vulkan",
        "build": "b11870",
        "commit": "74bca3950",
    },
    ("a770.inference.json", "qwen38-27b-iq3s-sycl"): {
        "recipe": "llama-sycl",
        "build": "b12808",
        "commit": "ed2153e70",
    },
    ("b70.inference.json", "inkling2-mini-iq4nl-vulkan"): {
        "recipe": "llama-vulkan",
        "build": "b12855",
        "commit": "9a278b02b",
    },
    ("b70.inference.json", "qwen38-flash-next-iq3s-strata"): {
        "recipe": "strata",
        "build": "v0.2.23",
    },
    ("b70.inference.json", "qwen38-27b-udq6k-sycl"): {
        "recipe": "llama-sycl",
        "build": "b12815",
        "commit": "2a8bf0f",
    },
    ("b70.inference.json", "qwen38-27b-q6k-oq8-sycl"): {
        "recipe": "llama-sycl",
        "build": "b12815",
        "commit": "2a8bf0f",
    },
    ("b70.inference.json", "qwen38-27b-q6k-qkv8-mtp-sycl"): {
        "recipe": "llama-sycl",
        "build": "b12815",
        "commit": "2a8bf0f",
    },
    ("b70.inference.json", "qwen38-27b-exl3-4bpw-vllm"): {
        "recipe": "vllm-exl3",
        "build": "0.26.1.dev0+g568afb3a1.d20260907",
        "commit": "15ded2f",
    },
    ("b70.inference.json", "intel-qwen3-coder-30b-a3b-w4a16-vllm"): {
        "recipe": "vllm",
        "build": "0.26.1.dev0+g568afb3a1.d20260907",
        "base_digest": (
            "sha256:52218ad85513ab6686d4c090c83c2bd8"
            "c5b02423c63aa4dabd41837fe641fe3b"
        ),
    },
}

SHALLOW_REFUSED = [
    "b70.inference.json:qwen38-27b-udq6k-sycl b12815 vs 1 (2a8bf0f)",
    "b70.inference.json:qwen38-27b-q6k-oq8-sycl b12815 vs 1 (2a8bf0f)",
    "b70.inference.json:qwen38-27b-q6k-qkv8-mtp-sycl b12815 vs 1 (2a8bf0f)",
]


def _shipped():
    rows = []
    for path in sorted(REGISTRY.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for name, prof in data["profiles"].items():
            rows.append((path.name, name, prof))
    return rows


def test_same_model_file_carries_one_artifact():
    groups = {}
    for _fname, name, prof in _shipped():
        assert "tokenizer" not in prof["artifact"], name
        groups.setdefault(prof["model"], []).append(prof["artifact"])
    for model, artifacts in groups.items():
        assert all(item == artifacts[0] for item in artifacts), model


def test_single_gguf_local_path_equals_model():
    for _fname, name, prof in _shipped():
        files = prof["artifact"]["files"]
        if not prof["model"].endswith(".gguf"):
            continue
        assert len(files) == 1, name
        assert files[0]["local_path"] == prof["model"]


def test_directory_artifacts_have_no_local_path_and_strata_names_shards():
    for _fname, name, prof in _shipped():
        artifact = prof["artifact"]
        if prof["model"].endswith(".gguf"):
            continue
        if name == "qwen38-flash-next-iq3s-strata":
            paths = [item["path"] for item in artifact["files"]]
            assert paths == artifact["prepare"]["inputs"]
            assert artifact["prepare"]["outputs"] == [prof["model"]]
            assert artifact["prepare"]["recipe"] == "strata-pack"
            for item in artifact["files"]:
                assert item["local_path"] == item["path"].rsplit("/", 1)[-1]
            continue
        assert "prepare" not in artifact, name
        assert all("local_path" not in item for item in artifact["files"])


def test_every_row_except_flashnext_has_the_recorded_engine():
    seen = set()
    for fname, name, prof in _shipped():
        seen.add((fname, name))
        if name in NO_ENGINE:
            assert "engine_tested" not in prof, name
            continue
        assert prof["engine_tested"] == EXPECTED_ENGINE[(fname, name)]
    omitted = {(fname, name) for fname, name, _prof in _shipped() if name in NO_ENGINE}
    assert seen == set(EXPECTED_ENGINE) | omitted


def test_serve_build_line_confirms_llama_engine_tested():
    """The matcher compares the printed build number with the recorded one.

    A shallow binary's line is `1 (2a8bf0f)`, so the b12815 rows stay
    unconfirmed. `12815 (2a8bf0f)` does confirm the same commit.
    """
    refused = []
    for (fname, name), tested in EXPECTED_ENGINE.items():
        if not str(tested["recipe"]).startswith("llama-"):
            continue
        observed = PRINTED_BUILD[tested["build"]]
        if ql._evidence_matches_engine({"build": observed}, tested):
            continue
        refused.append(f"{fname}:{name} {tested['build']} vs {observed}")
    assert refused == SHALLOW_REFUSED
    for (fname, name), tested in EXPECTED_ENGINE.items():
        if tested.get("build") != "b12815":
            continue
        assert ql._evidence_matches_engine(
            {"build": "12815 (2a8bf0f)"}, tested
        ), f"{fname}:{name}"
