#!/usr/bin/env python3
"""models, menu, doctor, report and render go through the installed command.

The scratch home, config, data and model directories are the only ones these
tests use. Nothing here contacts the network, a container runtime, or a GPU.
"""

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
PROFILES_PY = ROOT / "harness" / "profiles.py"
DISPLAY = ROOT / "config" / "registry" / "a770.display.json"
INFERENCE = ROOT / "config" / "registry" / "b70.inference.json"
WEIGHT = "Qwen3.5-9B-Q4_K_M.gguf"
QWEN = "qwen35-9b-q4km-vulkan"
GEMMA = "gemma4-8b-e4b-q4km-vulkan"
LARGE = "qwen38-27b-iq3xxs-vulkan"
IMAGE = "sha256:" + ("ab" * 32)


def _script(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _layout(tmp_path: Path, **overrides) -> tuple[dict, Path, Path, Path]:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    data = tmp_path / "data"
    models = tmp_path / "models"
    store = tmp_path / "store"
    for path in (home, xdg / "a770-builder", models, store):
        path.mkdir(parents=True)
    bind = tmp_path / "bin"
    bind.mkdir()
    node = tmp_path / "dri-node"
    node.write_bytes(b"")
    _script(bind / "docker", """#!/bin/bash
if [ "$1" = image ] && [ "$2" = inspect ]; then
  name="${!#}"
  case " ${FAKE_DOCKER_MISSING_IMAGES:-} " in
    *" $name "*) echo "Error: No such image: $name" >&2; exit 1 ;;
  esac
  if [ "${FAKE_DOCKER_DOWN:-}" = 1 ]; then
    echo "Cannot connect to the Docker daemon" >&2
    exit 1
  fi
  printf 'sha256:%s\\n' '0000000000000000000000000000000000000000000000000000000000000000'
  exit 0
fi
exit 1
""")
    env = {
        "HOME": str(home),
        "PATH": f"{bind}:{os.environ.get('PATH', '')}",
        "XDG_CONFIG_HOME": str(xdg),
        "A770B_PROJECT": str(ROOT),
        "A770B_CARD": "a770",
        "A770B_CARD_MODE": "display",
        "A770B_REFUSE": "/nonexistent",
        "A770B_DATA": str(data),
        "A770B_MODELS": str(models),
        "A770B_MODEL_STORE": str(store),
        "A770B_VRAM_CAP_GIB": "14",
        "A770B_CARD_VRAM_TOTAL": "16",
        "A770B_VK_DEVICE_SELECT": "8086:56a0!",
        "A770B_DRM_CARD": str(node),
        "A770B_DRM_RENDER": str(node),
        "A770B_RENDER_GID": "105",
        "A770B_VIDEO_GID": "39",
        "A770B_GPU_MATCH": "unused",
        "A770B_ALLOW_NO_NVTOP": "1",
        "PYTEST_CURRENT_TEST": "models-command",
    }
    env.update(overrides)
    lines = [f"{key}={env[key]}" for key in (
        "A770B_CARD", "A770B_CARD_MODE", "A770B_REFUSE", "A770B_DATA",
        "A770B_MODELS", "A770B_MODEL_STORE", "A770B_VRAM_CAP_GIB",
        "A770B_CARD_VRAM_TOTAL", "A770B_VK_DEVICE_SELECT", "A770B_GPU_MATCH",
        "A770B_ALLOW_NO_NVTOP",
    ) if key in env and env[key] != ""]
    if env.get("A770B_PROFILES_FILE"):
        lines.append(f"A770B_PROFILES_FILE={env['A770B_PROFILES_FILE']}")
    (xdg / "a770-builder" / "builder.env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return env, models, store, data


def _run(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(LOCAL_BUILD), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def _rows(env: dict) -> tuple[dict, subprocess.CompletedProcess]:
    done = _run(env, "models", "--json")
    assert done.returncode == 0, done.stderr + done.stdout
    body = json.loads(done.stdout)
    return {row["name"]: row for row in body["rows"]}, done


def _lock(data: Path, build: str) -> None:
    data.mkdir(parents=True, exist_ok=True)
    (data / "engines.lock.json").write_text(json.dumps({
        "schema": 1,
        "recipes": {
            "llama-vulkan": {
                "active_build": build,
                "builds": {
                    build: {
                        "built_at": "2026-01-01T00:00:00Z",
                        "ca_refreshed": True,
                        "image_id": IMAGE,
                        "channel": "byo",
                    }
                },
            }
        },
    }), encoding="utf-8")


def _copy_registry(tmp_path: Path, edit=None) -> Path:
    data = json.loads(DISPLAY.read_text(encoding="utf-8"))
    if edit is not None:
        edit(data)
    path = tmp_path / "mine.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _git_commit(path: Path, message: str) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git_env = dict(os.environ)
    git_env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    (path / "README").write_text(message + "\n", encoding="utf-8")
    subprocess.run(["git", "add", "README"], cwd=path, check=True, capture_output=True, env=git_env)
    subprocess.run(["git", "commit", "-m", message], cwd=path, check=True, capture_output=True, env=git_env)
    short = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=path, check=True, capture_output=True, text=True, env=git_env,
    )
    return short.stdout.strip()


def test_models_names_the_directories_and_a_compact_measured_summary(tmp_path):
    shipped = json.loads(DISPLAY.read_text(encoding="utf-8"))["profiles"][QWEN]
    env, models, store, _data = _layout(tmp_path)
    done = _run(env, "models")
    assert done.returncode == 0, done.stderr
    assert f"models: {models} · store: {store}" in done.stdout
    decode = shipped["speed"]["decode_tps"]["8k"]
    prefill = shipped["speed"]["prefill_tps"]["8k"]
    assert (
        f"  {QWEN}: " in done.stdout
        and f"ctx {shipped['ctx']:,} (useful ~{shipped['useful_ctx'] // 1000}k)" in done.stdout
    )
    assert f"8k decode {decode} / prefill {prefill:,} tok/s" in done.stdout
    body = json.loads(_run(env, "models", "--json").stdout)
    assert body["models_dir"] == str(models)
    assert body["model_store"] == str(store)
    row = next(item for item in body["rows"] if item["name"] == QWEN)
    assert row["ctx"] == shipped["ctx"]
    assert row["useful_ctx"] == shipped["useful_ctx"]
    assert row["speed_8k"] == {"decode_tps": decode, "prefill_tps": prefill}

    env["A770B_MODEL_STORE"] = ""
    builder = Path(env["XDG_CONFIG_HOME"]) / "a770-builder" / "builder.env"
    kept = [line for line in builder.read_text(encoding="utf-8").splitlines()
            if not line.startswith("A770B_MODEL_STORE=")]
    builder.write_text("\n".join(kept) + "\n", encoding="utf-8")
    bare = _run(env, "models")
    assert bare.returncode == 0, bare.stderr
    assert f"models: {models} · store: (not set)" in bare.stdout
    bare_body = json.loads(_run(env, "models", "--json").stdout)
    assert bare_body["model_store"] == ""


def test_models_counts_recorded_suite_stages_and_a_missing_8k_rate(tmp_path):
    def stage(name, working, counts):
        return {
            "id": name, "working": working, "conformance": True, "lines": 1, "budget_lines": 1,
            "maintainable": 5, "usable": 3, "wall_s": 1.0, "axes": ["usable"],
            "counts_toward_pass": counts,
        }

    def edit(doc):
        speed = doc["profiles"][QWEN]["speed"]
        speed["decode_tps"]["8k"] = None
        speed["prefill_tps"]["8k"] = 1893
        # passed/runs disagree with the stages on purpose. The stages are the count.
        doc["profiles"][QWEN]["suite"] = {
            "briefs": 1, "runs": 9, "passed": 9, "source": "kit",
            "stages": [
                stage("one", True, True),
                stage("two", True, True),
                stage("skip", False, False),
                stage("three", False, True),
            ],
        }
        gemma = doc["profiles"][GEMMA]["speed"]
        gemma["decode_tps"]["8k"] = None
        gemma["prefill_tps"]["8k"] = None

    path = _copy_registry(tmp_path, edit)
    env, _models, _store, _data = _layout(tmp_path, A770B_PROFILES_FILE=str(path))
    done = _run(env, "models")
    assert done.returncode == 0, done.stderr
    assert "8k decode — / prefill 1,893 tok/s · suite 2/3" in done.stdout
    assert "8k speed not measured" in done.stdout
    rows, _finished = _rows(env)
    assert rows[QWEN]["speed_8k"] == {"decode_tps": None, "prefill_tps": 1893}
    assert rows[QWEN]["suite"]["passed"] == 2
    assert rows[QWEN]["suite"]["runs"] == 3
    assert rows[QWEN]["suite"]["instrument"] == json.loads(path.read_text(encoding="utf-8"))["profiles"][QWEN]["instrument"]
    assert rows[GEMMA]["speed_8k"] == {"decode_tps": None, "prefill_tps": None}


def test_status_names_the_seat_head_and_compares_a_repo(tmp_path):
    seat = tmp_path / "seat"
    repo = tmp_path / "repo"
    short = _git_commit(seat, "seat")
    subprocess.run(["git", "clone", "--no-hardlinks", str(seat), str(repo)], check=True, capture_output=True)
    env, _models, _store, _data = _layout(tmp_path, A770B_SEAT=str(seat))
    same = _run(env, "status", "--repo", str(repo))
    assert same.returncode == 0, same.stdout + same.stderr
    assert f"seat: {seat} clean (HEAD {short}, branch main)" in same.stdout
    assert f"seat vs repo: matches {repo} (HEAD {short})" in same.stdout

    git_env = dict(os.environ)
    git_env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    (repo / "README").write_text("moved\n", encoding="utf-8")
    subprocess.run(["git", "add", "README"], cwd=repo, check=True, capture_output=True, env=git_env)
    subprocess.run(["git", "commit", "-m", "move"], cwd=repo, check=True, capture_output=True, env=git_env)
    repo_short = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()
    stale = _run(env, "status", "--repo", str(repo))
    assert stale.returncode == 0, stale.stdout + stale.stderr
    assert (
        f"seat vs repo: STALE — seat HEAD {short} differs from {repo} HEAD {repo_short} "
        "(ask the user before refreshing the seat)"
    ) in stale.stdout

    subprocess.run(["git", "checkout", "--detach"], cwd=seat, check=True, capture_output=True)
    detached = _run(env, "status")
    assert detached.returncode == 0, detached.stdout + detached.stderr
    assert f"seat: {seat} clean (HEAD {short}, branch detached)" in detached.stdout

    plain = tmp_path / "plain"
    plain.mkdir()
    env["A770B_SEAT"] = str(plain)
    skipped = _run(env, "status", "--repo", str(repo))
    assert skipped.returncode == 0, skipped.stdout + skipped.stderr
    assert f"seat: {plain} is not a git clone" in skipped.stdout
    assert f"seat vs repo: cannot compare ({plain} is not a git clone)" in skipped.stdout

    empty_git = tmp_path / "empty-git"
    empty_git.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=empty_git, check=True, capture_output=True)
    env["A770B_SEAT"] = str(empty_git)
    no_head = _run(env, "status", "--repo", str(repo))
    assert no_head.returncode == 0, no_head.stdout + no_head.stderr
    assert f"seat vs repo: cannot compare ({empty_git} has no HEAD)" in no_head.stdout
    assert "is not a git clone" not in no_head.stdout

    missing_repo = tmp_path / "not-a-repo"
    missing_repo.mkdir()
    refused = _run(env, "status", "--repo", str(missing_repo))
    assert refused.returncode == 2
    assert f"status --repo: {missing_repo} is not a git repository with HEAD" in refused.stderr
    unknown = _run(env, "status", "--nope")
    assert unknown.returncode == 2
    assert "unknown arg --nope" in unknown.stderr
    bare_flag = _run(env, "status", "--repo")
    assert bare_flag.returncode == 2
    assert "status --repo needs a directory" in bare_flag.stderr


def test_models_states_the_fit_rule_and_does_not_write(tmp_path):
    absent = tmp_path / "no-data"
    env, _models, _store, _data = _layout(tmp_path, A770B_DATA=str(absent))
    done = _run(env, "models")
    assert done.returncode == 0, done.stderr
    text = done.stdout
    assert "harness/serve_compose.sh" in text
    assert "A770B_VRAM_CAP_GIB" in text
    assert "0.9 * A770B_CARD_VRAM_TOTAL" in text
    assert "A770B_CARD_VRAM_TOTAL" in text
    assert "host_memory.read_meminfo" in text
    assert "does not refuse" in text
    assert not absent.exists()
    body = json.loads(_run(env, "models", "--json").stdout)
    assert body["fit_rules"]["llama.cpp"]["limit"] == "A770B_VRAM_CAP_GIB"
    assert body["fit_rules"]["strata"]["limit"] == "A770B_VRAM_CAP_GIB"
    assert body["fit_rules"]["vllm"]["limit"] == "0.9 * A770B_CARD_VRAM_TOTAL"
    assert body["fit_rules"]["sglang"]["limit"] == "A770B_CARD_VRAM_TOTAL"
    assert body["fit_rules"]["llama.cpp"]["source"] == "harness/serve_compose.sh"
    assert body["fit_rules"]["ram"]["source"] == "host_memory.read_meminfo"


def test_not_eligible_beats_does_not_fit_and_the_lower_reasons_stay(tmp_path):
    env, _models, _store, data = _layout(tmp_path, A770B_VRAM_CAP_GIB="1")
    data.mkdir()
    (data / "engines.lock.json").write_text(
        json.dumps({"schema": 1, "recipes": {}}), encoding="utf-8",
    )
    rows, done = _rows(env)
    assert done.returncode == 0
    qwen = rows[QWEN]
    assert qwen["state"] == "does not fit"
    assert any("above the llama.cpp limit" in item for item in qwen["reasons"])
    assert any("no active build" in item for item in qwen["reasons"])
    assert any("artifact can be fetched" in item for item in qwen["reasons"])
    gemma = rows[GEMMA]
    assert gemma["state"] == "not eligible"
    assert any("task bar" in item for item in gemma["reasons"])
    assert any("above the llama.cpp limit" in item for item in gemma["reasons"])
    assert "kit" in gemma["needs"] and "fit" in gemma["needs"]


def test_ready_needs_check_storage_and_downloadable(tmp_path):
    env, models, store, data = _layout(tmp_path)
    _lock(data, "b10805")
    (models / WEIGHT).write_bytes(b"weights")
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "ready"
    assert rows[QWEN]["needs"] == []
    assert rows[QWEN]["engine_label"] == ""
    assert rows[QWEN]["fitness"] == {"reading": "not measured", "drafting": "not measured"}
    assert not (data / "model-hashes.json").exists()

    (models / WEIGHT).unlink()
    (store / WEIGHT).write_bytes(b"stored")
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "in storage"
    assert "weights" in rows[QWEN]["needs"]

    (store / WEIGHT).unlink()
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "downloadable"

    (models / WEIGHT).write_bytes(b"weights")
    _lock(data, "b99999")
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "needs check"
    assert "newer build b99999" in rows[QWEN]["engine_label"]
    assert "check" in rows[QWEN]["needs"]
    assert not (data / "model-hashes.json").exists()


def test_no_image_to_start_is_needs_engine_and_an_image_override_is_labelled(tmp_path):
    """Ready requires the image resolve_image would hand serve. No lock and no pin is not that."""
    env, models, _store, data = _layout(tmp_path)
    (models / WEIGHT).write_bytes(b"weights")
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "needs engine"
    assert any("engine build" in item for item in rows[QWEN]["reasons"])
    menu = json.loads(_run(env, "menu").stdout)
    listed = next(row for row in menu["slice"] if row["name"] == QWEN)
    assert listed["state"] == "needs engine"
    reported = _run(env, "report")
    assert reported.returncode == 0, reported.stderr
    assert "A770B_LLAMA_IMAGE is not set" in reported.stdout
    assert f"{QWEN}" in reported.stdout

    env["A770B_LLAMA_IMAGE"] = IMAGE
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "ready"
    assert "bypassed" in rows[QWEN]["engine_label"]
    assert not (data / "model-hashes.json").exists()

    env.pop("A770B_LLAMA_IMAGE", None)
    pin = tmp_path / "vulkan.env"
    pin.write_text(f"A770B_LLAMA_IMAGE={IMAGE}\n", encoding="utf-8")
    # This variable is not the file serve reads. The sibling beside the envelope is.
    env["A770B_COMPOSE_ENV_FILE"] = str(pin)
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "needs engine"
    assert "legacy pin" not in rows[QWEN]["engine_label"]
    assert "bypassed" not in rows[QWEN]["engine_label"]


def test_equality_fits_and_a_missing_number_does_not_refuse(tmp_path):
    env, _models, _store, data = _layout(tmp_path, A770B_VRAM_CAP_GIB="10.35")
    _lock(data, "b10805")
    rows, done = _rows(env)
    assert done.returncode == 0
    assert rows[QWEN]["state"] != "does not fit"
    assert not any("above the llama.cpp limit" in item for item in rows[QWEN]["reasons"])

    # A row without vram_gib_after_load does not pass profiles.py check, so env.sh
    # never loads it. An unset cap is the missing number the command can reach.
    env["A770B_VRAM_CAP_GIB"] = ""
    text = (tmp_path / "xdg" / "a770-builder" / "builder.env").read_text(encoding="utf-8")
    kept = [line for line in text.splitlines() if not line.startswith("A770B_VRAM_CAP_GIB=")]
    (tmp_path / "xdg" / "a770-builder" / "builder.env").write_text(
        "\n".join(kept) + "\n", encoding="utf-8",
    )
    rows, done = _rows(env)
    assert done.returncode == 0
    assert rows[QWEN]["state"] != "does not fit"
    assert any("A770B_VRAM_CAP_GIB is unset" in item for item in rows[QWEN]["reasons"])


def test_summary_suffix_names_a_short_window_a_partial_rate_and_the_suite():
    """A useful window under 1,000 tokens is that count. A missing decode rate still names prefill."""
    import sys
    sys.path.insert(0, str(ROOT / "harness"))
    import model_list

    short = model_list._summary_suffix({
        "ctx": 512,
        "useful_ctx": 480,
        "speed_8k": {"decode_tps": None, "prefill_tps": 12.5},
        "suite": {"passed": 2, "runs": 3},
    })
    assert short == " · ctx 512 (useful 480) · 8k decode — / prefill 12.5 tok/s · suite 2/3"
    assert model_list._summary_suffix({"useful_ctx": 480}) == " · useful 480"
    assert model_list._summary_suffix({"ctx": 8000, "useful_ctx": 1000}) == " · ctx 8,000 (useful ~1k)"
    assert model_list._summary_suffix({"useful_ctx": 1000}) == " · useful ~1k"


def test_a_missing_vram_figure_is_not_treated_as_over_the_limit():
    """profiles.py check refuses a row without this key, so the command never loads it."""
    import sys
    sys.path.insert(0, str(ROOT / "harness"))
    import model_list

    row = model_list.classify_profile("plain", {
        "engine": "llama.cpp",
        "model": "plain.gguf",
        "task_t1": "pass",
        "backend": "vulkan",
    }, {
        "A770B_VRAM_CAP_GIB": "1",
        "A770B_CARD_VRAM_TOTAL": "16",
        "A770B_MODELS": "",
        "A770B_MODEL_STORE": "",
    })
    assert row["state"] != "does not fit"
    assert any("vram_gib_after_load is absent" in item for item in row["reasons"])


def test_ram_over_memtotal_reports_and_exits_zero(tmp_path):
    def huge(doc):
        doc["profiles"][QWEN]["ram_gb_extra"] = 1000000

    path = _copy_registry(tmp_path, huge)
    env, _models, _store, _data = _layout(
        tmp_path, A770B_PROFILES_FILE=str(path), A770B_VRAM_CAP_GIB="100",
    )
    rows, done = _rows(env)
    assert done.returncode == 0
    assert rows[QWEN]["state"] == "does not fit"
    assert any("ram_gb_extra" in item and "MemTotal" in item for item in rows[QWEN]["reasons"])
    text = _run(env, "models").stdout
    assert "does not refuse" in text


def test_missing_memtotal_is_not_does_not_fit(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("SwapTotal: 0 kB\n", encoding="ascii")

    def ram(doc):
        doc["profiles"][QWEN]["ram_gb_extra"] = 1

    path = _copy_registry(tmp_path, ram)
    env, _models, _store, data = _layout(
        tmp_path,
        A770B_PROFILES_FILE=str(path),
        A770B_VRAM_CAP_GIB="100",
        A770B_MEMINFO=str(meminfo),
    )
    _lock(data, "b10805")
    rows, done = _rows(env)
    assert done.returncode == 0
    assert rows[QWEN]["state"] != "does not fit"
    assert any("MemTotal was not read" in item for item in rows[QWEN]["reasons"])


def test_unprofiled_weights_are_qualify_only(tmp_path):
    env, models, _store, _data = _layout(tmp_path)
    weight = models / "extra-weight.gguf"
    weight.write_bytes(b"extra")
    rows, _done = _rows(env)
    extra = rows["extra-weight.gguf"]
    assert extra["state"] == "qualify only"
    assert extra["path"] == str(weight)
    assert "ctx" not in extra and "useful_ctx" not in extra
    assert "speed_8k" not in extra and "suite" not in extra
    text = " ".join(extra["reasons"])
    assert "no profile names this weight" in text
    assert "qualify start" in text
    assert str(weight) in text
    assert "--engine llama.cpp" in text


def test_unprofiled_skips_tokenizer_dirs_sidecars_and_duplicate_copies(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    tokenizer = models / "tokenizer-only"
    tokenizer.mkdir()
    (tokenizer / "config.json").write_text("{}\n", encoding="utf-8")
    (tokenizer / "tokenizer.json").write_text("{}\n", encoding="utf-8")
    config_only = models / "tokenizer-config-only"
    config_only.mkdir()
    (config_only / "config.json").write_text("{}\n", encoding="utf-8")
    (config_only / "tokenizer_config.json").write_text("{}\n", encoding="utf-8")

    nested = models / "weights-below"
    (nested / "inner").mkdir(parents=True)
    (nested / "config.json").write_text("{}\n", encoding="utf-8")
    (nested / "tokenizer.json").write_text("{}\n", encoding="utf-8")
    (nested / "inner" / "model.safetensors").write_bytes(b"w")

    (models / "mmproj-vision.gguf").write_bytes(b"mm")
    (models / "mtp-draft.gguf").write_bytes(b"mtp")
    (models / "MTP-upper.gguf").write_bytes(b"MTP")

    shared = "shared-weight.gguf"
    (models / shared).write_bytes(b"work")
    (store / shared).write_bytes(b"work")
    (store / "store-only.gguf").write_bytes(b"only")

    strata_file = models / "packed.strata.json"
    strata_file.write_text("{}\n", encoding="utf-8")
    strata_dir = models / "bundle.strata"
    strata_dir.mkdir()
    (strata_dir / "model.safetensors").write_bytes(b"s")
    vllm = models / "hf-dir"
    vllm.mkdir()
    (vllm / "config.json").write_text("{}\n", encoding="utf-8")
    (vllm / "model.safetensors").write_bytes(b"s")

    rows, done = _rows(env)
    names = [row["name"] for row in json.loads(done.stdout)["rows"]]
    assert "tokenizer-only" not in names
    assert "tokenizer-config-only" not in names
    assert "mmproj-vision.gguf" not in names
    assert "mtp-draft.gguf" not in names
    assert "MTP-upper.gguf" not in names
    assert names.count(shared) == 1
    assert rows[shared]["path"] == str(models / shared)
    assert rows["store-only.gguf"]["path"] == str(store / "store-only.gguf")
    assert rows["weights-below"]["path"] == str(nested)
    assert "--engine llama.cpp --model " + str(models / shared) in " ".join(rows[shared]["reasons"])
    assert "--engine llama.cpp --model " + str(store / "store-only.gguf") in " ".join(rows["store-only.gguf"]["reasons"])
    assert "--engine strata --model " + str(strata_file) in " ".join(rows["packed.strata.json"]["reasons"])
    assert "qualify start --candidate <candidate.json>" in " ".join(rows["bundle.strata"]["reasons"])
    assert "qualify start --candidate <candidate.json>" in " ".join(rows["hf-dir"]["reasons"])
    assert "qualify start --candidate <candidate.json>" in " ".join(rows["weights-below"]["reasons"])


def test_profiled_working_copy_hides_the_identical_store_copy(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    blob = b"profiled-weight"
    (models / WEIGHT).write_bytes(blob)
    (store / WEIGHT).write_bytes(blob)
    _mapped, done = _rows(env)
    body = json.loads(done.stdout)
    assert all(row.get("path") != str(store / WEIGHT) for row in body["rows"])
    qualify = [
        row for row in body["rows"]
        if row.get("name") == WEIGHT and row.get("state") == "qualify only"
    ]
    assert qualify == []


def test_unprofiled_store_copy_is_listed_once_from_the_working_directory(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    name = "plain-weight.gguf"
    blob = b"same-bytes"
    (models / name).write_bytes(blob)
    (store / name).write_bytes(blob)
    _mapped, done = _rows(env)
    found = [row for row in json.loads(done.stdout)["rows"] if row["name"] == name]
    assert len(found) == 1
    assert found[0]["path"] == str(models / name)
    assert found[0]["state"] == "qualify only"


def test_two_same_sized_store_copies_both_stay_listed(tmp_path):
    env, _models, store, _data = _layout(tmp_path)
    org_a = store / "orgA"
    org_b = store / "orgB"
    org_a.mkdir()
    org_b.mkdir()
    (org_a / "model.gguf").write_bytes(b"same")
    (org_b / "model.gguf").write_bytes(b"same")
    _mapped, done = _rows(env)
    paths = {row.get("path") for row in json.loads(done.stdout)["rows"]}
    assert str(org_a / "model.gguf") in paths
    assert str(org_b / "model.gguf") in paths


def test_a_different_nested_weight_keeps_the_store_directory_listed(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    name = "nested-weight"
    for root, blob in ((models, b"aaa"), (store, b"bbbb")):
        directory = root / name
        (directory / "inner").mkdir(parents=True)
        (directory / "config.json").write_text("{}\n", encoding="utf-8")
        (directory / "inner" / "model.safetensors").write_bytes(blob)
    _mapped, done = _rows(env)
    paths = {row.get("path") for row in json.loads(done.stdout)["rows"]}
    assert str(models / name) in paths
    assert str(store / name) in paths


def test_a_different_symlinked_weight_keeps_the_store_directory_listed(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    name = "linked-weight"
    models_blob = tmp_path / "models-blob"
    store_blob = tmp_path / "store-blob"
    models_blob.write_bytes(b"aaa")
    store_blob.write_bytes(b"bbbb")
    for root, blob in ((models, models_blob), (store, store_blob)):
        directory = root / name
        directory.mkdir()
        (directory / "config.json").write_text("{}\n", encoding="utf-8")
        (directory / "model.safetensors").symlink_to(blob)
    _mapped, done = _rows(env)
    paths = {row.get("path") for row in json.loads(done.stdout)["rows"]}
    assert str(models / name) in paths
    assert str(store / name) in paths


def test_aliased_sibling_directory_symlinks_keep_both_directories_listed(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    name = "w"
    shared = tmp_path / "shared"
    empty_dir = tmp_path / "empty_dir"
    shared.mkdir()
    empty_dir.mkdir()
    (shared / "model.safetensors").write_bytes(b"weights")
    models_dir = models / name
    store_dir = store / name
    models_dir.mkdir()
    store_dir.mkdir()
    for directory in (models_dir, store_dir):
        (directory / "config.json").write_text("{}\n", encoding="utf-8")
    (models_dir / "a").symlink_to(shared)
    (models_dir / "b").symlink_to(shared)
    (store_dir / "a").symlink_to(shared)
    (store_dir / "b").symlink_to(empty_dir)
    import sys
    sys.path.insert(0, str(ROOT / "harness"))
    import model_list
    assert model_list._path_signature(str(models_dir)) == (
        "dir",
        (("a/model.safetensors", 7), ("b/model.safetensors", 7), ("config.json", 3)),
    )
    assert model_list._path_signature(str(store_dir)) == (
        "dir",
        (("a/model.safetensors", 7), ("config.json", 3)),
    )
    _mapped, done = _rows(env)
    paths = {row.get("path") for row in json.loads(done.stdout)["rows"]}
    assert str(models_dir) in paths
    assert str(store_dir) in paths


def test_symlink_cycle_fails_open_and_keeps_store_directory_listed(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    name = "w"
    for root in (models, store):
        directory = root / name
        directory.mkdir()
        (directory / "config.json").write_text("{}\n", encoding="utf-8")
        (directory / "model.safetensors").write_bytes(b"weights")
    (models / name / "loop").symlink_to("..")
    _mapped, done = _rows(env)
    paths = {row.get("path") for row in json.loads(done.stdout)["rows"]}
    assert str(models / name) in paths
    assert str(store / name) in paths


def test_a_partial_shard_set_does_not_hide_the_complete_store_set(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    first = "weight-00001-of-00002.gguf"
    second = "weight-00002-of-00002.gguf"
    (models / first).write_bytes(b"one")
    (store / first).write_bytes(b"one")
    (store / second).write_bytes(b"two")
    _mapped, done = _rows(env)
    paths = {row.get("path") for row in json.loads(done.stdout)["rows"]}
    assert str(models / first) in paths
    assert str(store / first) in paths


def test_a_matching_shard_set_in_storage_is_omitted(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    first = "weight-00001-of-00002.gguf"
    second = "weight-00002-of-00002.gguf"
    for root in (models, store):
        (root / first).write_bytes(b"one")
        (root / second).write_bytes(b"two")
    _mapped, done = _rows(env)
    paths = {row.get("path") for row in json.loads(done.stdout)["rows"]}
    assert str(models / first) in paths
    assert str(store / first) not in paths


def test_distinct_weights_that_share_a_basename_both_stay_listed(tmp_path):
    env, models, store, _data = _layout(tmp_path)
    org_a = models / "orgA"
    org_b = models / "orgB"
    org_a.mkdir()
    org_b.mkdir()
    (org_a / "model.gguf").write_bytes(b"aaa")
    (org_b / "model.gguf").write_bytes(b"bbbb")
    (models / "sized.gguf").write_bytes(b"work-copy")
    (store / "sized.gguf").write_bytes(b"store-copy-longer")
    _mapped, done = _rows(env)
    paths = {row.get("path") for row in json.loads(done.stdout)["rows"]}
    assert str(org_a / "model.gguf") in paths
    assert str(org_b / "model.gguf") in paths
    assert str(models / "sized.gguf") in paths
    assert str(store / "sized.gguf") in paths


def test_a_private_registry_is_announced_by_base_name(tmp_path):
    def strip(doc):
        del doc["profiles"][QWEN]["artifact"]

    path = _copy_registry(tmp_path, strip)
    env, _models, _store, data = _layout(tmp_path, A770B_PROFILES_FILE=str(path))
    _lock(data, "b10805")
    rows, done = _rows(env)
    body = json.loads(done.stdout)
    assert body["private_registry"] == "mine.json"
    assert str(tmp_path) not in body["private_registry"]
    assert "private registry: mine.json" in _run(env, "models").stdout
    assert rows[QWEN]["state"] == "not downloadable"

    listed = _run(env, "profiles")
    assert listed.returncode == 0, listed.stderr
    assert json.loads(listed.stdout)["private_registry"] == "mine.json"

    reported = _run(env, "report")
    assert "private registry: mine.json" in reported.stdout
    assert f"private registry: {path}" not in reported.stdout

    rendered = subprocess.run(
        [os.environ.get("PYTHON", "python3"), str(PROFILES_PY), "render", "--installed",
         "--file", str(path), "--card", "a770", "--mode", "display"],
        cwd=ROOT, env={**env, "A770B_PROFILES_FILE": ""}, capture_output=True, text=True, timeout=60,
    )
    assert rendered.returncode == 0, rendered.stderr
    assert rendered.stdout.splitlines()[0] == "private registry: mine.json"
    mismatch = subprocess.run(
        [os.environ.get("PYTHON", "python3"), str(PROFILES_PY), "render", "--installed",
         "--file", str(path), "--card", "b70", "--mode", "inference"],
        cwd=ROOT, env={**env, "A770B_PROFILES_FILE": ""}, capture_output=True, text=True, timeout=60,
    )
    assert mismatch.returncode == 2
    assert "not" in mismatch.stderr and "mine.json" in mismatch.stderr


def test_menu_lists_eligible_rows_with_needs_and_state(tmp_path):
    env, _models, _store, _data = _layout(tmp_path)
    done = _run(env, "menu")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["ready"] == []
    assert payload["also"] == []
    names = [row["name"] for row in payload["slice"]]
    assert QWEN in names
    assert GEMMA not in names
    for row in payload["slice"]:
        assert "needs" in row and "state" in row
        assert row["fitness"] == {"reading": "not measured", "drafting": "not measured"}

    path = _copy_registry(tmp_path)
    env["A770B_PROFILES_FILE"] = str(path)
    (tmp_path / "xdg" / "a770-builder" / "builder.env").write_text(
        (tmp_path / "xdg" / "a770-builder" / "builder.env").read_text(encoding="utf-8")
        + f"A770B_PROFILES_FILE={path}\n",
        encoding="utf-8",
    )
    private = json.loads(_run(env, "menu").stdout)
    assert private["private_registry"] == "mine.json"


def test_a_card_with_no_shipped_rows_lists_compatible_profiles_as_qualify_only(tmp_path):
    env, _models, _store, _data = _layout(
        tmp_path,
        A770B_CARD="localarc",
        A770B_CARD_MODE="display",
        A770B_VRAM_CAP_GIB="11",
        A770B_CARD_VRAM_TOTAL="16",
        A770B_VK_DEVICE_SELECT="8086:56a1!",
        A770B_GPU_MATCH="LocalArc",
    )
    overlay = {
        "schema": 1,
        "cards": {
            "localarc": {
                "pci": "8086:56a1",
                "vram_gib": 16,
                "gpu_match": "LocalArc",
                "vk_device_select": "8086:56a1!",
                "oneapi_selector": "level_zero:gpu",
                "role": "builder",
            }
        },
    }
    path = Path(env["XDG_CONFIG_HOME"]) / "a770-builder" / "cards.local.json"
    path.write_text(json.dumps(overlay), encoding="utf-8")
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "qualify only"
    assert rows[GEMMA]["state"] == "qualify only"
    assert LARGE not in rows
    assert any("not measured" in item for item in rows[QWEN]["reasons"])
    menu = json.loads(_run(env, "menu").stdout)
    assert menu["slice"] == []
    assert "localarc" in menu["note"]
    assert "qualify only" not in json.dumps(menu["slice"])


def test_vllm_and_sglang_use_their_own_limits_and_strata_uses_the_cap(tmp_path):
    env, _models, _store, _data = _layout(
        tmp_path,
        A770B_CARD="b70",
        A770B_CARD_MODE="inference",
        A770B_VRAM_CAP_GIB="100",
        A770B_CARD_VRAM_TOTAL="10",
        A770B_VK_DEVICE_SELECT="8086:e223!",
        A770B_GPU_MATCH="unused",
        A770B_PROFILES_FILE=str(INFERENCE),
    )
    registry = json.loads(INFERENCE.read_text(encoding="utf-8"))
    rows, _done = _rows(env)
    saw_vllm = saw_sglang = saw_strata = False
    for name, prof in registry["profiles"].items():
        engine = prof.get("engine")
        used = prof.get("vram_gib_after_load")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            continue
        reasons = " ".join(rows[name]["reasons"])
        if engine == "vllm" and used > 9:
            saw_vllm = True
            assert "above the vllm limit" in reasons
        if engine == "sglang" and used > 10:
            saw_sglang = True
            assert "above the sglang limit" in reasons
        if engine == "strata" and used > 10:
            saw_strata = True
            assert "above the strata limit" not in reasons
    assert saw_vllm and saw_sglang and saw_strata


def test_doctor_separates_a_missing_model_from_a_host_gap(tmp_path):
    import test_engine_state as eng

    bin_dir, _log = eng._make_fake_docker(tmp_path)
    models = tmp_path / "models"
    models.mkdir()
    seat = tmp_path / "seat"
    (seat / ".git").mkdir(parents=True)
    uv_cache = tmp_path / "uv-cache"
    uv_cache.mkdir()
    reg_file = eng._sample_registry_file(tmp_path)
    env = eng._clean_base_env(tmp_path, bin_dir)
    env.update({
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
    })
    oc = bin_dir / "opencode"
    oc.write_text(
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = --version ]; then echo 1.19.6; exit 0; fi\n"
        "if [ \"${1:-}\" = run ] && [ \"${2:-}\" = --help ]; then echo '  --dir   directory'; exit 0; fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    oc.chmod(0o755)
    recipes = eng.engine_state.known_recipes()
    eng.engine_state.update_lock(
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
                            "image_id": eng.DIGEST_C,
                        }
                    },
                }
            },
        },
        recipes=recipes,
    )
    missing = subprocess.run(
        ["bash", str(LOCAL_BUILD), "doctor"],
        env=env, capture_output=True, text=True, check=False, timeout=90,
    )
    assert missing.returncode == 0, missing.stdout + missing.stderr
    assert "info   models not downloaded: 1" in missing.stdout
    assert "ok   doctor: all checks passed" in missing.stdout
    assert "host not configured" not in missing.stdout
    assert "MISSING model" not in missing.stdout
    assert f"ok   input A770B_MODELS={models} — working model directories" in missing.stdout
    assert 'echo "info   input A770B_MODELS is unset — working model directories"' in LOCAL_BUILD.read_text(encoding="utf-8")
    assert "MISSING input A770B_MODELS is unset" not in LOCAL_BUILD.read_text(encoding="utf-8")
    assert (
        "info   input A770B_MODEL_STORE is unset — no storage directory configured "
        "(weights stored elsewhere look not downloaded)"
    ) in missing.stdout
    assert (
        "info   host checks passed, but 1 profile(s) lack weights here "
        "(run local-build.sh models for next steps)"
    ) in missing.stdout
    store = tmp_path / "store"
    store.mkdir()
    stored = dict(env, A770B_MODEL_STORE=str(store))
    with_store = subprocess.run(
        ["bash", str(LOCAL_BUILD), "doctor"],
        env=stored, capture_output=True, text=True, check=False, timeout=90,
    )
    assert with_store.returncode == 0, with_store.stdout + with_store.stderr
    assert (
        f"ok   input A770B_MODEL_STORE={store} — storage directories "
        "(searched after working directories)"
    ) in with_store.stdout
    assert "A770B_MODEL_STORE is unset" not in with_store.stdout

    env.pop("A770B_VRAM_CAP_GIB")
    host = subprocess.run(
        ["bash", str(LOCAL_BUILD), "doctor"],
        env=env, capture_output=True, text=True, check=False, timeout=90,
    )
    assert host.returncode == 1
    assert "host not configured" in host.stdout
    assert host.stdout.startswith("ok") or "MISSING" in host.stdout


def _digest_cache(data: Path, weight: Path) -> str:
    digest = "cd" * 32
    st = weight.stat()
    data.mkdir(parents=True, exist_ok=True)
    (data / "model-hashes.json").write_text(json.dumps({
        os.path.realpath(weight): {
            "bytes": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "sha256": digest,
        },
    }), encoding="utf-8")
    return digest


def _lock_failed(data: Path, build: str, digest: str, *, accepted: bool) -> None:
    key = f"a770|display|{QWEN}|{build}|{digest}"
    doc = {
        "schema": 1,
        "recipes": {
            "llama-vulkan": {
                "active_build": build,
                "builds": {
                    build: {
                        "built_at": "2026-01-01T00:00:00Z",
                        "ca_refreshed": True,
                        "image_id": IMAGE,
                        "channel": "byo",
                    }
                },
            }
        },
        "checks": {
            key: {
                "status": "failed",
                "failing_step": "load",
                "checked_at": "2026-01-02T00:00:00Z",
            },
        },
    }
    if accepted:
        doc["accepted_engines"] = {f"llama-vulkan|{build}": {"accepted_at": "2026-01-02T00:00:00Z"}}
    data.mkdir(parents=True, exist_ok=True)
    (data / "engines.lock.json").write_text(json.dumps(doc), encoding="utf-8")


def _next_lines(reasons):
    return [item for item in reasons if item.startswith("Next:")]


def test_an_accepted_failed_check_is_not_ready(tmp_path):
    """serve refuses a differing build whose check failed, including after acceptance."""
    env, models, _store, data = _layout(tmp_path)
    weight = models / WEIGHT
    weight.write_bytes(b"weights")
    digest = _digest_cache(data, weight)
    _lock_failed(data, "b99999", digest, accepted=True)
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "needs check"
    blob = " ".join(rows[QWEN]["reasons"]) + " " + rows[QWEN]["engine_label"]
    assert "check failed" in blob
    assert "not checked" not in blob
    assert all("\n" not in item for item in rows[QWEN]["reasons"])
    nxt = _next_lines(rows[QWEN]["reasons"])
    assert nxt
    assert all("local-build.sh check " not in item for item in nxt)
    assert any("--build " in item or "--override-check" in item for item in nxt)

    _lock_failed(data, "b99999", digest, accepted=False)
    rows, _done = _rows(env)
    blob = " ".join(rows[QWEN]["reasons"]) + " " + rows[QWEN]["engine_label"]
    assert rows[QWEN]["state"] == "needs check"
    assert "check failed" in blob
    assert "not checked" not in blob
    nxt = _next_lines(rows[QWEN]["reasons"])
    assert nxt and all("local-build.sh check " not in item for item in nxt)


def test_a_profile_model_override_is_labelled_and_not_qualify_only(tmp_path):
    env, models, _store, data = _layout(tmp_path)
    _lock(data, "b10805")
    override = models / "custom.gguf"
    override.write_bytes(b"custom")
    var = "A770B_QWEN35_9B_Q4KM_VULKAN_MODEL"
    env[var] = str(override)
    rows, done = _rows(env)
    assert rows[QWEN]["state"] == "ready"
    assert any(var in item and "override" in item for item in rows[QWEN]["reasons"])
    assert "custom.gguf" not in rows
    assert all(row["name"] != "custom.gguf" for row in json.loads(done.stdout)["rows"])


def test_every_state_names_a_next_command(tmp_path):
    env, models, store, data = _layout(tmp_path, A770B_VRAM_CAP_GIB="1")
    (models / WEIGHT).write_bytes(b"weights")
    rows, _done = _rows(env)
    qwen_next = _next_lines(rows[QWEN]["reasons"])
    assert qwen_next
    assert all("serve" not in item for item in qwen_next)
    assert any("none applies" in item for item in qwen_next)
    assert any(item.startswith("Next: local-build.sh ") for item in rows[GEMMA]["reasons"])
    env["A770B_VRAM_CAP_GIB"] = "14"
    text = (tmp_path / "xdg" / "a770-builder" / "builder.env").read_text(encoding="utf-8")
    text = text.replace("A770B_VRAM_CAP_GIB=1", "A770B_VRAM_CAP_GIB=14")
    (tmp_path / "xdg" / "a770-builder" / "builder.env").write_text(text, encoding="utf-8")
    _lock(data, "b10805")
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "ready"
    assert any(item.startswith("Next: local-build.sh serve ") for item in rows[QWEN]["reasons"])
    (models / WEIGHT).unlink()
    (store / WEIGHT).write_bytes(b"stored")
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "in storage"
    assert any("swap in" in item for item in rows[QWEN]["reasons"])
    (store / WEIGHT).unlink()
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "downloadable"
    assert any("fetch " in item for item in rows[QWEN]["reasons"])


def test_render_installed_root_ignores_profiles_file(tmp_path):
    root = tmp_path / "project"
    registry = root / "config" / "registry"
    registry.mkdir(parents=True)
    (root / "config" / "cards.json").write_text(
        (ROOT / "config" / "cards.json").read_text(encoding="utf-8"), encoding="utf-8",
    )
    (root / "config" / "engines.json").write_text(
        (ROOT / "config" / "engines.json").read_text(encoding="utf-8"), encoding="utf-8",
    )
    shipped = json.loads(DISPLAY.read_text(encoding="utf-8"))
    shipped["profiles"][QWEN]["model"] = "root-model.gguf"
    (registry / "a770.display.json").write_text(json.dumps(shipped), encoding="utf-8")
    other = tmp_path / "other.json"
    env_doc = json.loads(DISPLAY.read_text(encoding="utf-8"))
    env_doc["profiles"][QWEN]["model"] = "env-model.gguf"
    other.write_text(json.dumps(env_doc), encoding="utf-8")
    env, _models, _store, _data = _layout(tmp_path, A770B_PROFILES_FILE=str(other))
    done = subprocess.run(
        [os.environ.get("PYTHON", "python3"), str(PROFILES_PY), "render", "--installed",
         "--root", str(root), "--card", "a770", "--mode", "display"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr
    # render prints the short model name, with the .gguf suffix removed.
    assert "root-model" in done.stdout
    assert "env-model" not in done.stdout
    assert "other.json" not in done.stdout


def test_doctor_suggests_fetch_only_when_fetch_can_run(tmp_path):
    env, _models, _store, _data = _layout(tmp_path)
    fetched = _run(env, "doctor")
    assert "Next: local-build.sh fetch " + QWEN in fetched.stdout

    def strip(doc):
        del doc["profiles"][QWEN]["artifact"]

    path = _copy_registry(tmp_path, strip)
    env["A770B_PROFILES_FILE"] = str(path)
    plain = _run(env, "doctor")
    qwen_lines = [line for line in plain.stdout.splitlines() if f"model for {QWEN}:" in line]
    assert qwen_lines
    assert all("fetch " not in line for line in qwen_lines)
    assert any("Next:" in line for line in qwen_lines)


def test_menu_keeps_a_loaded_ineligible_row(tmp_path):
    env, _models, _store, data = _layout(tmp_path)
    logs = data / "logs"
    logs.mkdir(parents=True)
    proc = subprocess.Popen(
        [os.environ.get("PYTHON", "python3"), "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        sidecar = {
            "card": "a770",
            "backend": "vulkan",
            "mode": "display",
            "model": "gemma-4-E4B-it-Q4_K_M.gguf",
            "profile": GEMMA,
            "pid": proc.pid,
        }
        (logs / "live-backend.json").write_text(json.dumps(sidecar) + "\n", encoding="utf-8")
        (logs / "llamacpp-a770.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        payload = json.loads(_run(env, "menu").stdout)
    finally:
        proc.kill()
        proc.wait()
    ready = [row for row in payload["ready"] if row["name"] == GEMMA]
    assert ready
    assert ready[0]["state"] == "not eligible"
    assert "not eligible" in ready[0].get("label", "")


def test_models_and_menu_do_not_create_a_directory_or_start_a_container(tmp_path):
    absent = tmp_path / "no-data"
    log = tmp_path / "docker.log"
    env, _models, _store, _data = _layout(tmp_path, A770B_DATA=str(absent))
    bind = Path(env["PATH"].split(":")[0])
    _script(bind / "docker", f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {log}\nexit 1\n")
    assert _run(env, "models").returncode == 0
    assert _run(env, "menu").returncode == 0
    assert not absent.exists()
    text = log.read_text(encoding="utf-8") if log.exists() else ""
    # menu reads a container that is already up: docker ps, then docker inspect.
    # The ps filter names the compose project. That is not `docker compose` or a start.
    for banned in (" run", " start", " up", " compose "):
        assert banned not in f" {text}", text
    assert "ps " in text or text.startswith("ps")


def test_same_name_suggestions_from_two_registries_both_stay(tmp_path):
    project = tmp_path / "project"
    registry = project / "config" / "registry"
    registry.mkdir(parents=True)
    # local-build.sh requires harness/env.sh under A770B_PROJECT. The registries
    # are the only files that differ from this checkout.
    (project / "harness").symlink_to(ROOT / "harness", target_is_directory=True)
    (project / "config" / "cards.json").write_text(
        (ROOT / "config" / "cards.json").read_text(encoding="utf-8"), encoding="utf-8",
    )
    row = {
        "model": "same.gguf",
        "engine": "llama.cpp",
        "backend": "vulkan",
        "task_t1": "pass",
        "vram_gib_after_load": 1,
        "ram_gb_extra": 0,
        "mode": "inference",
    }
    for card in ("cardone", "cardtwo"):
        (registry / f"{card}.inference.json").write_text(json.dumps({
            "schema": 1, "card": card, "mode": "inference",
            "profiles": {"shared-name": {**row, "card": card}},
        }), encoding="utf-8")
    env, _models, _store, _data = _layout(
        tmp_path,
        A770B_PROJECT=str(project),
        A770B_CARD="localarc",
        A770B_CARD_MODE="inference",
        A770B_VK_DEVICE_SELECT="8086:56a1!",
        A770B_GPU_MATCH="LocalArc",
    )
    overlay = {
        "schema": 1,
        "cards": {
            "localarc": {
                "pci": "8086:56a1",
                "vram_gib": 16,
                "gpu_match": "LocalArc",
                "vk_device_select": "8086:56a1!",
                "oneapi_selector": "level_zero:gpu",
                "role": "builder",
            }
        },
    }
    path = Path(env["XDG_CONFIG_HOME"]) / "a770-builder" / "cards.local.json"
    path.write_text(json.dumps(overlay), encoding="utf-8")
    done = _run(env, "models", "--json")
    assert done.returncode == 0, done.stderr + done.stdout
    body = json.loads(done.stdout)
    found = [row for row in body["rows"] if row["name"] == "shared-name"]
    assert {row.get("source_card") for row in found} == {"cardone", "cardtwo"}


REFUSED_IMAGE = "example.invalid/llama@sha256:" + ("33ed2a8936e94ac893a50eed3d2958141d352198233d107e58c1c7ee3b96a9b4")
STRATA = "qwen38-flash-next-iq3s-strata"


def _inspect_docker(env: dict, log: Path) -> None:
    """image inspect answers locally. Every other docker verb exits without starting anything."""
    bind = Path(env["PATH"].split(":")[0])
    _script(bind / "docker", f"""#!/bin/bash
if [ "$1" = image ] && [ "$2" = inspect ]; then
  name="${{!#}}"
  case " ${{FAKE_DOCKER_MISSING_IMAGES:-}} " in
    *" $name "*) echo "Error: No such image: $name" >&2; exit 1 ;;
  esac
  if [ "${{FAKE_DOCKER_DOWN:-}}" = 1 ]; then
    echo "Cannot connect to the Docker daemon" >&2
    exit 1
  fi
  printf 'sha256:%s\\n' '{"0" * 64}'
  exit 0
fi
printf '%s\\n' "$*" >> {log}
exit 1
""")


def _device_nodes(tmp_path: Path, env: dict) -> None:
    node = tmp_path / "dri-node"
    node.write_bytes(b"")
    env["A770B_DRM_CARD"] = str(node)
    env["A770B_DRM_RENDER"] = str(node)
    env["A770B_RENDER_GID"] = "105"
    env["A770B_VIDEO_GID"] = "39"


def _drop_devices(env: dict) -> None:
    for key in ("A770B_DRM_CARD", "A770B_DRM_RENDER", "A770B_RENDER_GID", "A770B_VIDEO_GID"):
        env.pop(key, None)


def _report_groups(env: dict) -> dict:
    done = _run(env, "report", "--json")
    assert done.returncode == 0, done.stderr + done.stdout
    body = json.loads(done.stdout)
    found = {}
    for key in ("runnable", "engine_unusable", "weights_missing"):
        for row in body["profiles"][key]:
            found[row["profile"]] = (key, row)
    return found


def _menu_state(env: dict, name: str) -> str:
    body = json.loads(_run(env, "menu").stdout)
    rows = body.get("slice") or []
    rows += body.get("ready") or []
    rows += body.get("also") or []
    listed = next(row for row in rows if row["name"] == name)
    return listed["state"]


def _assert_same_rows(env: dict, name: str, phrase: str) -> None:
    """models state ready matches report group runnable, for every shared profile name."""
    rows, _done = _rows(env)
    groups = _report_groups(env)
    shared = [item for item in rows if item in groups]
    assert name in shared
    for item in shared:
        ready = rows[item]["state"] == "ready"
        runnable = groups[item][0] == "runnable"
        assert ready == runnable, (item, rows[item]["state"], groups[item][0])
        assert all("\n" not in reason for reason in rows[item]["reasons"])
    reasons = rows[name]["reasons"]
    report_row = groups[name][1]
    report_reasons = report_row.get("reasons") or report_row.get("engine_reasons") or []
    assert all("\n" not in reason for reason in report_reasons)
    if phrase:
        assert any(phrase in reason for reason in reasons), reasons
        assert any(phrase in reason for reason in report_reasons), report_reasons
    assert _menu_state(env, name) == rows[name]["state"]


def test_report_and_models_agree_on_each_row(tmp_path):
    """The three refusals report already makes, plus a row both call ready, on the same scratch layout."""
    log = tmp_path / "docker.log"

    env, models, _store, data = _layout(tmp_path)
    _inspect_docker(env, log)
    _device_nodes(tmp_path, env)
    _lock(data, "b10805")
    (models / WEIGHT).write_bytes(b"weights")
    _assert_same_rows(env, QWEN, "")
    assert json.loads(_run(env, "models", "--json").stdout)
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "ready"
    assert _report_groups(env)[QWEN][0] == "runnable"

    missing = dict(env)
    missing["FAKE_DOCKER_MISSING_IMAGES"] = IMAGE
    _assert_same_rows(missing, QWEN, "is not present locally")
    assert json.loads(_run(missing, "models", "--json").stdout)["rows"]
    rows, _done = _rows(missing)
    assert rows[QWEN]["state"] != "ready"

    down = dict(env)
    down["FAKE_DOCKER_DOWN"] = "1"
    _assert_same_rows(down, QWEN, "could not list images")
    rows, _done = _rows(down)
    assert rows[QWEN]["state"] != "ready"

    unset = dict(env)
    _drop_devices(unset)
    _assert_same_rows(unset, QWEN, "A770B_DRM_CARD")
    rows, _done = _rows(unset)
    assert rows[QWEN]["state"] != "ready"

    mem = tmp_path / "meminfo"
    mem.write_text("MemTotal: 67108864 kB\n", encoding="ascii")
    bad = tmp_path / "bad.strata.json"
    bad.write_text("{}\n", encoding="utf-8")
    strata_env, strata_models, _store, _data = _layout(
        tmp_path / "strata",
        A770B_CARD="b70",
        A770B_CARD_MODE="inference",
        A770B_VRAM_CAP_GIB="40",
        A770B_CARD_VRAM_TOTAL="48",
        A770B_MEMINFO=str(mem),
        A770B_QWEN38_FLASH_NEXT_IQ3S_STRATA_MODEL=str(bad),
    )
    _inspect_docker(strata_env, tmp_path / "strata-docker.log")
    _device_nodes(tmp_path / "strata", strata_env)
    (strata_models / bad.name).write_text("{}\n", encoding="utf-8")
    # The override is the file serve opens. The copy under models is the same bytes.
    strata_env["A770B_QWEN38_FLASH_NEXT_IQ3S_STRATA_MODEL"] = str(strata_models / bad.name)
    _assert_same_rows(strata_env, STRATA, "prepared config refused")
    rows, _done = _rows(strata_env)
    assert rows[STRATA]["state"] != "ready"


def test_an_override_outside_every_directory_is_not_a_working_directory(tmp_path):
    env, _models, _store, data = _layout(tmp_path)
    _lock(data, "b10805")
    outside = tmp_path / "elsewhere" / WEIGHT
    outside.parent.mkdir()
    outside.write_bytes(b"weights")
    env["A770B_QWEN35_9B_Q4KM_VULKAN_MODEL"] = str(outside)
    rows, _done = _rows(env)
    blob = "\n".join(rows[QWEN]["reasons"])
    assert "outside every configured directory" in blob
    assert "working directory" not in blob


def _scratch_project(tmp_path: Path) -> Path:
    """A project whose compose env files are the ones this test writes."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "harness").symlink_to(ROOT / "harness", target_is_directory=True)
    (project / "config").symlink_to(ROOT / "config", target_is_directory=True)
    compose = project / "compose"
    compose.mkdir()
    for name in ("a770-vulkan.yaml", "a770-sycl.yaml", "vllm.yaml", "b70-sglang.yaml"):
        (compose / name).symlink_to(ROOT / "compose" / name)
    return project


def _selected_env_file(project: Path, backend: str, decoy: Path) -> str:
    """The env file select_serve_envelope assigns, even when another path is already set."""
    script = ROOT / "harness" / "serve_envelope.sh"
    done = subprocess.run(
        ["bash", "-c", """
set -u
die() { printf '%s\\n' "$1" >&2; exit 1; }
A770B_PROJECT="$1"
A770B_COMPOSE_ENV_FILE="$2"
. "$3"
select_serve_envelope "$4"
printf '%s\\n' "$A770B_COMPOSE_ENV_FILE"
""", "bash", str(project), str(decoy), str(script), backend],
        capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_report_models_and_serve_read_each_backends_sibling(tmp_path):
    """An existing A770B_COMPOSE_ENV_FILE does not replace every backend's sibling."""
    project = _scratch_project(tmp_path)
    compose = project / "compose"
    decoy = tmp_path / "decoy.env"
    sibling = compose / "a770-vulkan.env"
    node = tmp_path / "dri-node"
    devices = "".join((
        f"A770B_DRM_CARD={node}", "\n",
        f"A770B_DRM_RENDER={node}", "\n",
        "A770B_RENDER_GID=105", "\n",
        "A770B_VIDEO_GID=39", "\n",
    ))
    env, models, _store, _data = _layout(tmp_path, A770B_PROJECT=str(project))
    _inspect_docker(env, tmp_path / "docker.log")
    (models / WEIGHT).write_bytes(b"weights")
    env.pop("A770B_LLAMA_IMAGE", None)
    _drop_devices(env)
    env["A770B_COMPOSE_ENV_FILE"] = str(decoy)
    assert _selected_env_file(project, "vulkan", decoy) == str(sibling)
    assert _selected_env_file(project, "sycl", decoy) == str(compose / "a770-sycl.env")

    decoy.write_text(f"A770B_LLAMA_IMAGE={REFUSED_IMAGE}\n{devices}", encoding="utf-8")
    sibling.write_text(f"A770B_LLAMA_IMAGE={IMAGE}\n{devices}", encoding="utf-8")
    _assert_same_rows(env, QWEN, "")
    rows, models_out = _rows(env)
    assert rows[QWEN]["state"] == "ready"
    reported = _run(env, "report")
    assert str(decoy) not in reported.stdout
    assert str(decoy) not in models_out.stdout
    assert "a770-sycl.env" in reported.stdout

    sibling.write_text(f"A770B_LLAMA_IMAGE={REFUSED_IMAGE}\n{devices}", encoding="utf-8")
    decoy.write_text(f"A770B_LLAMA_IMAGE={IMAGE}\n{devices}", encoding="utf-8")
    _assert_same_rows(env, QWEN, "serve refuses it")
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] != "ready"
    assert str(decoy) not in _run(env, "report").stdout


def test_a_missing_engine_outranks_a_missing_weight(tmp_path):
    """No usable engine and no weights is needs engine. The weight reason stays."""
    env, _models, _store, _data = _layout(tmp_path)
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "needs engine"
    assert rows[QWEN]["state"] != "downloadable"
    assert any("artifact can be fetched" in item for item in rows[QWEN]["reasons"])
    assert any("is not set" in item or "no active build" in item for item in rows[QWEN]["reasons"])


def test_the_next_command_follows_the_blocking_cause(tmp_path):
    """One next line per cause. engine build is only the no-image and no-build row."""
    env, models, _store, _data = _layout(tmp_path)
    _inspect_docker(env, tmp_path / "docker.log")
    _device_nodes(tmp_path, env)
    (models / WEIGHT).write_bytes(b"weights")
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "needs engine"
    built = " ".join(_next_lines(rows[QWEN]["reasons"]))
    assert "engine build llama-vulkan" in built
    assert "serve" not in built

    missing = dict(env)
    missing["A770B_LLAMA_IMAGE"] = IMAGE
    _drop_devices(missing)
    rows, _done = _rows(missing)
    assert rows[QWEN]["state"] == "needs engine"
    named = " ".join(_next_lines(rows[QWEN]["reasons"]))
    assert "A770B_DRM_CARD" in named and "a770-vulkan.env" in named
    assert "engine build" not in named and "serve" not in named

    down = dict(env)
    down["A770B_LLAMA_IMAGE"] = IMAGE
    down["FAKE_DOCKER_DOWN"] = "1"
    rows, _done = _rows(down)
    silent = " ".join(_next_lines(rows[QWEN]["reasons"]))
    assert "start docker" in silent
    assert "engine build" not in silent

    absent = dict(env)
    absent["A770B_LLAMA_IMAGE"] = IMAGE
    absent["FAKE_DOCKER_MISSING_IMAGES"] = IMAGE
    rows, _done = _rows(absent)
    pull = " ".join(_next_lines(rows[QWEN]["reasons"]))
    assert "pull" in pull and IMAGE in pull
    assert "unset" in pull and "A770B_LLAMA_IMAGE" in pull
    assert "your decision" in pull
    assert "engine build" not in pull

    mem = tmp_path / "cause-meminfo"
    mem.write_text("MemTotal: 67108864 kB\n", encoding="ascii")
    bad = tmp_path / "cause.strata.json"
    bad.write_text("{}\n", encoding="utf-8")
    strata_env, strata_models, _store, _data = _layout(
        tmp_path / "cause-strata",
        A770B_CARD="b70",
        A770B_CARD_MODE="inference",
        A770B_VRAM_CAP_GIB="40",
        A770B_CARD_VRAM_TOTAL="48",
        A770B_MEMINFO=str(mem),
        A770B_QWEN38_FLASH_NEXT_IQ3S_STRATA_MODEL=str(bad),
    )
    _inspect_docker(strata_env, tmp_path / "cause-docker.log")
    _device_nodes(tmp_path / "cause-strata", strata_env)
    (strata_models / bad.name).write_text("{}\n", encoding="utf-8")
    strata_env["A770B_QWEN38_FLASH_NEXT_IQ3S_STRATA_MODEL"] = str(strata_models / bad.name)
    rows, _done = _rows(strata_env)
    assert rows[STRATA]["state"] == "needs engine"
    again = " ".join(_next_lines(rows[STRATA]["reasons"]))
    assert "regenerate" in again
    assert "none applies" in again
    assert "engine build" not in again


def test_a_missing_setting_and_a_missing_image_share_the_next_line(tmp_path):
    """The next line names the unset device and the missing image."""
    env, models, _store, _data = _layout(tmp_path)
    _inspect_docker(env, tmp_path / "both.log")
    (models / WEIGHT).write_bytes(b"weights")
    _drop_devices(env)
    rows, _done = _rows(env)
    assert rows[QWEN]["state"] == "needs engine"
    line = " ".join(_next_lines(rows[QWEN]["reasons"]))
    assert "A770B_DRM_CARD" in line and "a770-vulkan.env" in line
    assert "engine build llama-vulkan" in line
    assert line.count("Next:") == 1


VLLM = "qwen38-27b-exl3-4bpw-vllm"


def _image_cases(tmp_path):
    """(label, env, profile, image, recipe) for each resolve_image source."""
    cases = []

    def vulkan(name, **extra):
        env, models, _store, data = _layout(tmp_path / name, **extra)
        _inspect_docker(env, tmp_path / f"{name}.log")
        _device_nodes(tmp_path / name, env)
        (models / WEIGHT).write_bytes(b"weights")
        env.pop("A770B_LLAMA_IMAGE", None)
        return env, data

    env, _data = vulkan("src-env")
    env["A770B_LLAMA_IMAGE"] = IMAGE
    cases.append(("env", env, QWEN, IMAGE, ""))

    env, data = vulkan("src-lock")
    _lock(data, "b10805")
    cases.append(("lock", env, QWEN, IMAGE, "b10805"))

    project = _scratch_project(tmp_path)
    env, _data = vulkan("src-legacy", A770B_PROJECT=str(project))
    decoy = tmp_path / "legacy-decoy.env"
    decoy.write_text("A770B_LLAMA_IMAGE=example.invalid/not-the-pin\n", encoding="utf-8")
    env["A770B_COMPOSE_ENV_FILE"] = str(decoy)
    (project / "compose" / "a770-vulkan.env").write_text(
        f"A770B_LLAMA_IMAGE={IMAGE}\n", encoding="utf-8",
    )
    cases.append(("legacy", env, QWEN, IMAGE, str(project / "compose" / "a770-vulkan.env")))

    def row_image(doc):
        doc["profiles"][VLLM]["vllm_image"] = IMAGE

    registry = json.loads(INFERENCE.read_text(encoding="utf-8"))
    row_image(registry)
    path = tmp_path / "row.json"
    path.write_text(json.dumps(registry), encoding="utf-8")
    env, _models, _store, _data = _layout(
        tmp_path / "src-row",
        A770B_CARD="b70",
        A770B_CARD_MODE="inference",
        A770B_VRAM_CAP_GIB="40",
        A770B_CARD_VRAM_TOTAL="48",
        A770B_PROFILES_FILE=str(path),
        A770B_BY_PATH_DIR=str(tmp_path / "src-row" / "by-path"),
    )
    (tmp_path / "src-row" / "by-path").mkdir()
    _inspect_docker(env, tmp_path / "src-row.log")
    _device_nodes(tmp_path / "src-row", env)
    env.pop("A770B_VLLM_IMAGE", None)
    cases.append(("row", env, VLLM, IMAGE, str(path)))
    return cases


def _use_image(source, env, image, pin):
    """Point this source's pin at image. env is copied by the caller for env."""
    if source == "env":
        env["A770B_LLAMA_IMAGE"] = image
    elif source == "lock":
        data = Path(env["A770B_DATA"])
        doc = json.loads((data / "engines.lock.json").read_text(encoding="utf-8"))
        doc["recipes"]["llama-vulkan"]["builds"]["b10805"]["image_id"] = image
        (data / "engines.lock.json").write_text(json.dumps(doc), encoding="utf-8")
    elif source == "legacy":
        Path(pin).write_text(f"A770B_LLAMA_IMAGE={image}\n", encoding="utf-8")
    else:
        registry = json.loads(Path(pin).read_text(encoding="utf-8"))
        registry["profiles"][VLLM]["vllm_image"] = image
        Path(pin).write_text(json.dumps(registry), encoding="utf-8")


def test_an_unusable_image_follows_its_source(tmp_path):
    """Absent and refused images use the same source-specific next line."""
    for source, env, name, _image, pin in _image_cases(tmp_path):
        digest = "33ed2a8936e94ac893a50eed3d2958141d352198233d107e58c1c7ee3b96a9b4"
        if source == "lock":
            # image_id is sha256: plus 64 hex digits. The same digest is what serve refuses.
            refused_name = "sha256:" + digest
        elif source == "row":
            # vllm_image is a tag of letters, digits, and . _ : / -. @ is refused by the registry.
            refused_name = "example.invalid/llama:" + digest
        else:
            refused_name = REFUSED_IMAGE
        for cause, shown in (("absent", IMAGE), ("refused", refused_name)):
            sample = dict(env)
            _use_image(source, sample if source == "env" else env, shown, pin)
            if cause == "absent":
                sample["FAKE_DOCKER_MISSING_IMAGES"] = shown
            rows, _done = _rows(sample)
            line = " ".join(_next_lines(rows[name]["reasons"]))
            assert rows[name]["state"] == "needs engine", (source, cause, rows[name]["state"], line)
            if source == "env":
                assert "pull" in line and shown in line
                assert "unset" in line and "A770B_LLAMA_IMAGE" in line
                assert "your decision" in line
                assert "engine build" not in line
            elif source == "lock":
                assert "local-build.sh engine build llama-vulkan --build b10805" in line
                assert "pull" not in line and "unset" not in line
            elif source == "legacy":
                assert "engine build llama-vulkan" in line
                assert "correct the pin" in line and "a770-vulkan.env" in line
                assert "A770B_LLAMA_IMAGE" in line
                assert "legacy-decoy" not in line
                assert "--build" not in line
            else:
                assert "engine build vllm-exl3" in line
                assert "correct the pin" in line and "vllm_image" in line
                assert pin in line
                assert "--build" not in line


def test_unset_variables_of_one_file_are_one_line(tmp_path):
    env, _models, _store, _data = _layout(
        tmp_path,
        A770B_CARD="b70",
        A770B_CARD_MODE="inference",
        A770B_VRAM_CAP_GIB="40",
        A770B_CARD_VRAM_TOTAL="48",
    )
    _drop_devices(env)
    text = _run(env, "models").stdout
    lines = []
    in_row = False
    for line in text.splitlines():
        if line.startswith("  flashnext:"):
            in_row = True
            continue
        if in_row and line.startswith("  ") and not line.startswith("   "):
            break
        if in_row and "not set in" in line and "A770B_SGLANG_PACK" in line:
            lines.append(line)
    assert len(lines) == 1, text
    assert "A770B_SGLANG_IMAGE" in lines[0]
    assert "A770B_DRM_CARD" in lines[0]
    assert lines[0].count("A770B_") >= 10


def test_models_suggests_strata_for_raw_and_prepared_dirs_and_vllm_for_hf(tmp_path):
    env, models, _store, _data = _layout(tmp_path)

    raw = models / "Foo-Raw"
    (raw / "tokenizer").mkdir(parents=True)
    (raw / "Foo-Balanced.strata").write_bytes(b"strata")
    (raw / "Foo-PLE-Q4.gguf").write_bytes(b"ple")
    (raw / "tokenizer" / "tokenizer.json").write_text("{}\n", encoding="utf-8")

    prepared = models / "Foo-Prepared"
    (prepared / "pack").mkdir(parents=True)
    (prepared / "Foo-main.gguf").write_bytes(b"main")
    (prepared / "pack" / "native_experts.txt").write_text("0\n", encoding="utf-8")
    (prepared / "profile.bin").write_bytes(b"prof")

    hf = models / "Foo-HF"
    hf.mkdir()
    (hf / "config.json").write_text("{}\n", encoding="utf-8")
    (hf / "model.safetensors").write_bytes(b"weights")

    # An escaping pack symlink inside an HF dir must not misclassify it as strata.
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_experts = outside / "native_experts.txt"
    outside_experts.write_text("0\n", encoding="utf-8")
    (hf / "pack").symlink_to(outside)

    # An escaping top-level native_experts.txt symlink must not misclassify an HF dir either.
    hf_linked = models / "Foo-HF-Linked"
    hf_linked.mkdir()
    (hf_linked / "config.json").write_text("{}\n", encoding="utf-8")
    (hf_linked / "model.safetensors").write_bytes(b"weights")
    (hf_linked / "native_experts.txt").symlink_to(outside_experts)

    # An escaping or dangling .strata symlink inside an HF dir must not misclassify it as strata.
    outside_strata = outside / "real.strata"
    outside_strata.write_bytes(b"strata")
    hf_strata_link = models / "Foo-HF-Strata-Link"
    hf_strata_link.mkdir()
    (hf_strata_link / "config.json").write_text("{}\n", encoding="utf-8")
    (hf_strata_link / "model.safetensors").write_bytes(b"weights")
    (hf_strata_link / "fake.strata").symlink_to(outside_strata)
    (hf_strata_link / "dangling.strata").symlink_to(outside / "missing.strata")

    rows, _done = _rows(env)
    assert "Foo-PLE-Q4.gguf" not in rows
    assert "Foo-main.gguf" not in rows
    assert "Foo-Balanced.strata" not in rows

    for name in ("Foo-Raw", "Foo-Prepared"):
        joined = "\n".join(rows[name]["reasons"])
        assert "prepare a .strata.json config and candidate manifest" in joined
        assert "qualify start --candidate <candidate.json>" in joined
        assert "--engine vllm" not in joined

    for hf_dir in (hf, hf_linked, hf_strata_link):
        hf_joined = "\n".join(rows[hf_dir.name]["reasons"])
        assert "qualify start --candidate <candidate.json>" in hf_joined


def test_models_next_commands_for_strata_json_and_gguf(tmp_path):
    env, models, _store, _data = _layout(tmp_path)
    tok_dir = tmp_path / "hf-tok"
    tok_dir.mkdir()
    (tok_dir / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}), encoding="utf-8")

    stub_dir = tmp_path / "stub-tok"
    stub_dir.mkdir()
    (stub_dir / "tokenizer.json").write_text(json.dumps({"model": "gpt2"}), encoding="utf-8")

    with_tok = models / "WithTok.strata.json"
    with_tok.write_text(
        json.dumps({"eval_tokenizer": str(tok_dir), "args": ["--max-context", "65536"]}),
        encoding="utf-8",
    )
    no_tok = models / "StubTok.strata.json"
    no_tok.write_text(
        json.dumps({"tokenizer": str(stub_dir), "args": ["--max-context=49152"]}),
        encoding="utf-8",
    )
    gguf = models / "Bare.gguf"
    gguf.write_bytes(b"GGUF")

    rows, _done = _rows(env)
    wt_joined = "\n".join(rows["WithTok.strata.json"]["reasons"])
    assert f"qualify start --engine strata --model {with_tok} --ctx 65536" in wt_joined
    assert "--tokenizer" not in wt_joined

    nt_joined = "\n".join(rows["StubTok.strata.json"]["reasons"])
    assert f"qualify start --engine strata --model {no_tok} --ctx 49152 --tokenizer <hf-tokenizer-dir>" in nt_joined

    g_joined = "\n".join(rows["Bare.gguf"]["reasons"])
    assert f"qualify start --engine llama.cpp --model {gguf} --ctx <ctx> --backend <vulkan|sycl> --tokenizer <hf-tokenizer-dir>" in g_joined


def test_models_next_commands_joined_ctx_symlink_and_not_eligible_quoting(tmp_path):
    import sys

    sys.path.insert(0, str(ROOT / "harness"))
    import model_list

    env, models, _store, _data = _layout(tmp_path)
    tok_dir = tmp_path / "hf-tok"
    tok_dir.mkdir()
    (tok_dir / "tokenizer.json").write_text(json.dumps({"model": {"type": "BPE"}}), encoding="utf-8")

    joined_cfg = models / "Joined.strata.json"
    joined_cfg.write_text(
        json.dumps({"eval_tokenizer": str(tok_dir), "args": ["--max-context 65536"]}),
        encoding="utf-8",
    )
    outside = tmp_path / "outside.strata.json"
    outside.write_text(
        json.dumps({"eval_tokenizer": str(tok_dir), "args": ["--max-context", "32768"]}),
        encoding="utf-8",
    )
    linked_cfg = models / "Linked.strata.json"
    linked_cfg.symlink_to(outside)

    rows, _done = _rows(env)
    j_joined = "\n".join(rows["Joined.strata.json"]["reasons"])
    assert f"qualify start --engine strata --model {os.path.realpath(joined_cfg)} --ctx 65536" in j_joined
    l_cmd = model_list._next_command(
        "qualify only",
        "Linked.strata.json",
        {},
        "",
        str(linked_cfg),
        root_real=os.path.realpath(models),
    )
    assert "qualify start --candidate <candidate.json>" in l_cmd

    spaced_profiles = str(tmp_path / "my dir" / "reg.json")
    ne_cmd = model_list._next_command(
        "not eligible",
        "demo-row",
        {"engine": "vllm", "model": "demo-hf"},
        "",
        "demo-hf",
        profiles_file=spaced_profiles,
    )
    assert f"--profiles-file '{spaced_profiles}'" in ne_cmd
    assert "--model demo-row" in ne_cmd


def test_engine_from_candidate_respects_root_real_boundary(tmp_path):
    import sys
    sys.path.insert(0, str(ROOT / "harness"))
    import model_list

    root = tmp_path / "models"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "real.strata").write_bytes(b"s")
    sibling = root / "sibling"
    sibling.mkdir()
    (sibling / "sib.strata").write_bytes(b"s")

    cand = root / "CandDir"
    cand.mkdir()
    (cand / "config.json").write_text("{}\n", encoding="utf-8")
    (cand / "link.strata").symlink_to(sibling / "sib.strata")
    assert model_list._engine_from_candidate(str(cand)) == "vllm"
    assert model_list._engine_from_candidate(str(cand), root_real=os.path.realpath(root)) == "strata"

    escaped = root / "EscapedDir"
    escaped.mkdir()
    (escaped / "config.json").write_text("{}\n", encoding="utf-8")
    (escaped / "link.strata").symlink_to(outside / "real.strata")
    assert model_list._engine_from_candidate(str(escaped), root_real=os.path.realpath(root)) == "vllm"
