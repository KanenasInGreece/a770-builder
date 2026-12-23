"""Identity keys on the shipped registry rows.

Rows that share one model file share one artifact. The llama.cpp check
compares engine_tested with the printed-build table in this file.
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

# llama.cpp prints "N (commit)". b12815 is a shallow local build, and that
# binary prints N as 1. The table mirrors the recorded builds.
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
    ("b70.inference.json", "qwen4-35b-a3b-balanced-strata"): {
        "recipe": "strata",
        "build": "v0.2.38",
        "commit": "91eb3c22e7e3986030e2304a5d6c77d7672c3494",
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

# Named rows that must carry an artifact. A later registry row without the
# optional key stays off this list, so the per-name check does not fail it.
SHIPPED_ROWS = (
    ("a770.display.json", "gemma4-8b-e4b-q4km-vulkan"),
    ("a770.display.json", "qwen35-9b-q4km-vulkan"),
    ("a770.display.json", "qwen38-27b-iq3xxs-vulkan"),
    ("a770.inference.json", "qwen35-9b-q4km-vulkan"),
    ("a770.inference.json", "qwen38-27b-iq3s-sycl"),
    ("a770.inference.json", "qwen38-27b-iq3s-vulkan"),
    ("b70.inference.json", "flashnext"),
    ("b70.inference.json", "flashnext-ram24"),
    ("b70.inference.json", "inkling2-mini-iq4nl-vulkan"),
    ("b70.inference.json", "intel-qwen3-coder-30b-a3b-w4a16-vllm"),
    ("b70.inference.json", "qwen38-27b-exl3-4bpw-vllm"),
    ("b70.inference.json", "qwen38-27b-q6k-oq8-sycl"),
    ("b70.inference.json", "qwen38-27b-q6k-qkv8-mtp-sycl"),
    ("b70.inference.json", "qwen38-27b-udq6k-sycl"),
    ("b70.inference.json", "qwen38-flash-next-iq3s-strata"),
    ("b70.inference.json", "qwen4-35b-a3b-balanced-strata"),
)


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
        if "artifact" not in prof:
            continue
        assert "tokenizer" not in prof["artifact"], name
        groups.setdefault(prof["model"], []).append(prof["artifact"])
    for model, artifacts in groups.items():
        assert all(item == artifacts[0] for item in artifacts), model


def test_single_gguf_local_path_equals_model():
    for _fname, name, prof in _shipped():
        if "artifact" not in prof or not prof["model"].endswith(".gguf"):
            continue
        files = prof["artifact"]["files"]
        assert len(files) == 1, name
        assert files[0]["local_path"] == prof["model"]


def test_directory_artifacts_have_no_local_path_and_strata_names_shards():
    shipped = {(fname, name): prof for fname, name, prof in _shipped()}
    strata = shipped[("b70.inference.json", "qwen38-flash-next-iq3s-strata")]
    prepared = strata["artifact"]
    paths = [item["path"] for item in prepared["files"]]
    assert paths == prepared["prepare"]["inputs"]
    assert prepared["prepare"]["outputs"] == [strata["model"]]
    assert prepared["prepare"]["recipe"] == "strata-pack"
    for item in prepared["files"]:
        assert item["local_path"] == item["path"].rsplit("/", 1)[-1]
    qwen4 = shipped[("b70.inference.json", "qwen4-35b-a3b-balanced-strata")]
    qwen4_art = qwen4["artifact"]
    qwen4_paths = [item["path"] for item in qwen4_art["files"]]
    assert set(qwen4_art["prepare"]["inputs"]).issubset(qwen4_paths)
    assert qwen4_art["prepare"]["outputs"] == [qwen4["model"]]
    assert qwen4_art["prepare"]["recipe"] == "strata-pack"
    for item in qwen4_art["files"]:
        assert item["local_path"] == f"Qwen4-35B-A3B-Balanced/{item['path']}"
    for _fname, name, prof in _shipped():
        if "artifact" not in prof or prof["model"].endswith(".gguf"):
            continue
        if name in {"qwen38-flash-next-iq3s-strata", "qwen4-35b-a3b-balanced-strata"}:
            continue
        artifact = prof["artifact"]
        assert "prepare" not in artifact, name
        assert all("local_path" not in item for item in artifact["files"])


def test_named_rows_carry_an_artifact():
    shipped = {(fname, name): prof for fname, name, prof in _shipped()}
    for key in SHIPPED_ROWS:
        assert "artifact" in shipped[key], f"{key[0]}:{key[1]}"


def test_llama_sycl_catalog_records_the_shipped_b12808_commit():
    catalog = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))
    assert catalog["recipes"]["llama-sycl"]["tested_builds"]["b12808"] == {
        "commit": "ed2153e70"
    }


def test_named_rows_match_the_recorded_engine():
    shipped = {(fname, name): prof for fname, name, prof in _shipped()}
    for key, expected in EXPECTED_ENGINE.items():
        assert shipped[key]["engine_tested"] == expected
    for fname, name, prof in _shipped():
        if name not in NO_ENGINE:
            continue
        assert "engine_tested" not in prof, f"{fname}:{name}"


def test_serve_build_line_confirms_llama_engine_tested():
    """Known limitation: the printed-build table cannot catch a wrong build.

    The printed-build table mirrors the recorded data and is not evidence.
    Re-qualifying the three B70 SYCL rows from the image they were measured
    on leaves engine_tested for the operator to fill in: the matcher refuses
    `1 (2a8bf0f)` and accepts `12815 (2a8bf0f)`.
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
