#!/usr/bin/env python3
"""The installed command, not a hand-built Python environment.

`fetch` and `swap` go through skills/local-build/scripts/local-build.sh. The
scratch home, config, data and model directories are the only ones these tests
use. Nothing here contacts the network, a container runtime, or a GPU.
"""

import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
REGISTRY = ROOT / "config" / "registry" / "a770.display.json"
PROFILE = "qwen35-9b-q4km-vulkan"
PROJECT = "seat-transfer"


def _row():
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    row = data["profiles"][PROFILE]
    return row["artifact"]


def _script(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _layout(tmp_path: Path, *, download: Path | None = None):
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    data = tmp_path / "data"
    models = tmp_path / "models"
    store = tmp_path / "store"
    log = tmp_path / "docker.log"
    for path in (home, xdg / "a770-builder", data, models, store):
        path.mkdir(parents=True)
    bad = tmp_path / "bad-bin"
    bad.mkdir()
    _script(bad / "docker", "#!/bin/bash\nexit 1\n")
    good = tmp_path / "bin"
    good.mkdir()
    _script(
        good / "docker",
        "#!/bin/bash\nprintf '%s\\n' \"$*\" >> \"$DOCKER_LOG\"\n"
        "if [ \"$1\" = ps ]; then exit 0; fi\nexit 1\n",
    )
    lines = [
        "A770B_CARD=a770",
        "A770B_CARD_MODE=display",
        "A770B_REFUSE=/nonexistent",
        f"A770B_DATA={data}",
        f"A770B_MODELS={models}",
        f"A770B_MODEL_STORE={store}",
        f"A770B_DOCKER={good / 'docker'}",
        f"A770B_COMPOSE_PROJECT={PROJECT}",
    ]
    if download is not None:
        download.mkdir()
        lines.append(f"A770B_DOWNLOAD_DIR={download}")
    (xdg / "a770-builder" / "builder.env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    env = {
        "HOME": str(home),
        "PATH": f"{bad}:{os.environ.get('PATH', '')}",
        "XDG_CONFIG_HOME": str(xdg),
        "A770B_PROJECT": str(ROOT),
        "DOCKER_LOG": str(log),
        "PYTEST_CURRENT_TEST": "model-transfer-command",
    }
    return env, models, store, data, log


def _run(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(LOCAL_BUILD), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_fetch_plan_reads_the_card_registry(tmp_path):
    env, models, _store, _data, _log = _layout(tmp_path)
    artifact = _row()
    done = _run(env, "fetch", PROFILE)
    assert done.returncode == 2, done.stderr
    assert "no profile" not in done.stderr
    text = done.stdout
    assert f"fetch {PROFILE}" in text
    assert f"size: {artifact['files'][0]['bytes']} bytes" in text
    assert f"licence: {artifact['licence']}" in text
    assert f"destination: {models}" in text
    assert "free space:" in text
    assert f"run fetch {PROFILE} --yes to download" in text
    assert "the licence page was not read" in text
    assert list(models.iterdir()) == []


def test_fetch_plan_uses_the_download_directory_from_builder_env(tmp_path):
    download = tmp_path / "download"
    env, models, _store, _data, _log = _layout(tmp_path, download=download)
    done = _run(env, "fetch", PROFILE)
    assert done.returncode == 2, done.stderr
    assert "no profile" not in done.stderr
    assert f"destination: {download}" in done.stdout
    assert f"destination: {models}" not in done.stdout
    assert list(download.iterdir()) == []


def test_swap_in_finds_a_storage_copy_by_profile_name(tmp_path):
    env, models, store, _data, _log = _layout(tmp_path)
    name = _row()["files"][0]["local_path"]
    body = b"stored-weights"
    (store / name).write_bytes(body)
    done = _run(env, "swap", "in", PROFILE)
    assert done.returncode == 0, done.stderr
    assert (models / name).read_bytes() == body
    assert f"swap in {name}" in done.stdout
    assert "no storage copy" not in done.stderr


def test_swap_out_refuses_the_served_model(tmp_path):
    env, models, store, data, log = _layout(tmp_path)
    name = _row()["files"][0]["local_path"]
    body = b"stored-weights"
    (store / name).write_bytes(body)
    (models / name).write_bytes(body)
    mark = data / "logs"
    mark.mkdir(parents=True)
    (mark / "llamacpp-a770.model").write_text(f"{models / name}\n8192\n", encoding="utf-8")
    done = _run(env, "swap", "out", PROFILE, "--yes")
    assert done.returncode == 2, done.stdout + done.stderr
    assert "served model" in done.stderr
    assert (models / name).read_bytes() == body
    recorded = log.read_text(encoding="utf-8")
    assert f"label=com.docker.compose.project={PROJECT}" in recorded


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _directory_row(model: str, files: list[tuple[str, bytes]]) -> dict:
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    row = json.loads(json.dumps(data["profiles"][PROFILE]))
    row["model"] = model
    row["artifact"]["files"] = [
        {"path": name, "bytes": len(body), "sha256": _sha(body)}
        for name, body in files
    ]
    return row


def _write_registry(path: Path, profiles: dict) -> None:
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    data["profiles"] = profiles
    path.write_text(json.dumps(data), encoding="utf-8")


def test_swap_in_a_directory_weight_uses_the_directory(tmp_path):
    env, models, store, _data, _log = _layout(tmp_path)
    config = b'{"model_type":"qwen"}\n'
    weights = b"not-a-real-weight"
    tokenizer = b"{}\n"
    row = _directory_row(
        "CoderAutoRound",
        [("config.json", config), ("model.safetensors", weights), ("tokenizer.json", tokenizer)],
    )
    registry = tmp_path / "registry.json"
    _write_registry(registry, {"coder-dir": row})
    env["A770B_PROFILES_FILE"] = str(registry)
    env["A770B_ALLOW_NO_NVTOP"] = "1"
    folder = store / "CoderAutoRound"
    folder.mkdir()
    (folder / "config.json").write_bytes(config)
    (folder / "model.safetensors").write_bytes(weights)
    (folder / "tokenizer.json").write_bytes(tokenizer)
    done = _run(env, "swap", "in", "coder-dir")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "no storage copy of .gitattributes" not in done.stderr
    copied = models / "CoderAutoRound"
    assert (copied / "config.json").read_bytes() == config
    assert (copied / "model.safetensors").read_bytes() == weights
    assert (copied / "tokenizer.json").read_bytes() == tokenizer
    copied.rename(tmp_path / "moved")
    named = _run(env, "swap", "in", "CoderAutoRound")
    assert named.returncode == 0, named.stdout + named.stderr
    assert "no storage copy of .gitattributes" not in named.stderr
    assert (models / "CoderAutoRound" / "model.safetensors").read_bytes() == weights


def test_swap_in_names_the_model_store_when_the_copy_is_missing(tmp_path):
    env, _models, store, _data, _log = _layout(tmp_path)
    done = _run(env, "swap", "in", PROFILE)
    text = done.stdout + done.stderr
    assert done.returncode != 0, text
    assert "no storage copy" in text
    assert "fetch downloads a profile; swap in does not." in text
    assert "A770B_MODEL_STORE" in text
    assert str(store) in text


def test_swap_in_says_when_the_model_store_is_unset(tmp_path):
    env, _models, _store, _data, _log = _layout(tmp_path)
    cfg = Path(env["XDG_CONFIG_HOME"]) / "a770-builder" / "builder.env"
    kept = [line for line in cfg.read_text(encoding="utf-8").splitlines() if not line.startswith("A770B_MODEL_STORE=")]
    cfg.write_text("\n".join(kept) + "\n", encoding="utf-8")
    done = _run(env, "swap", "in", PROFILE)
    text = done.stdout + done.stderr
    assert done.returncode != 0, text
    assert "fetch downloads a profile; swap in does not." in text
    assert "A770B_MODEL_STORE is unset" in text


def _fill_dir(root: Path, name: str, files: dict[str, bytes]) -> None:
    folder = root / name
    folder.mkdir(exist_ok=True)
    for filename, body in files.items():
        (folder / filename).write_bytes(body)


def test_swap_out_compares_a_file_with_its_own_row_only(tmp_path):
    env, models, store, _data, _log = _layout(tmp_path)
    own = b"own-readme"
    other = b"other-readme"
    shared = b"same-config"
    own_row = _directory_row("OwnDir", [("README.md", own), ("config.json", shared)])
    other_files = [("README.md", other), ("config.json", shared)]
    other_row = _directory_row("OtherDir", other_files)
    # Two rows of one task, class, backend and quant are refused. The other row is a different class.
    other_row["weight_class"] = "8b"
    # The other row is first, so a scan of every row would take its README digest.
    registry = tmp_path / "registry.json"
    _write_registry(registry, {"other-dir": other_row, "own-dir": own_row})
    env["A770B_PROFILES_FILE"] = str(registry)
    env["A770B_ALLOW_NO_NVTOP"] = "1"
    for root in (models, store):
        _fill_dir(root, "OwnDir", {"README.md": own, "config.json": shared})
    done = _run(env, "swap", "out", "OwnDir", "--yes")
    text = done.stdout + done.stderr
    assert done.returncode == 0, text
    assert "artifact sha256" not in text
    assert not (models / "OwnDir").exists()

    for root in (models, store):
        _fill_dir(root, "OwnDir", {"README.md": own, "config.json": shared})
    own_row["artifact"]["files"][0]["sha256"] = "ab" * 32
    _write_registry(registry, {"other-dir": other_row, "own-dir": own_row})
    warned = _run(env, "swap", "out", "OwnDir", "--yes")
    warned_text = warned.stdout + warned.stderr
    assert warned.returncode == 0, warned_text
    assert "matches the storage copy but not the artifact sha256" in warned_text

    # The directory copy would be a second README.md. This case is one loose file.
    for root in (models, store):
        leftover = root / "OwnDir"
        if leftover.exists():
            for child in leftover.iterdir():
                child.unlink()
            leftover.rmdir()
    loose = b"loose-readme"
    (models / "README.md").write_bytes(loose)
    (store / "README.md").write_bytes(loose)
    ambiguous = _run(env, "swap", "out", "README.md", "--yes")
    ambiguous_text = ambiguous.stdout + ambiguous.stderr
    assert ambiguous.returncode == 0, ambiguous_text
    assert "artifact sha256" not in ambiguous_text
    assert not (models / "README.md").exists()


def test_rows_that_share_one_artifact_are_compared_when_they_agree(tmp_path):
    env, models, store, _data, _log = _layout(tmp_path)
    readme = b"shared-readme"
    config = b"shared-config"
    agreed = _directory_row("SharedDir", [("README.md", readme), ("config.json", config)])
    other = _directory_row("SharedDir", [("README.md", readme), ("config.json", config)])
    other["weight_class"] = "8b"
    registry = tmp_path / "registry.json"
    _write_registry(registry, {"shared-a": agreed, "shared-b": other})
    env["A770B_PROFILES_FILE"] = str(registry)
    env["A770B_ALLOW_NO_NVTOP"] = "1"
    for root in (models, store):
        _fill_dir(root, "SharedDir", {"README.md": readme, "config.json": config})
    matched = _run(env, "swap", "out", "SharedDir", "--yes")
    matched_text = matched.stdout + matched.stderr
    assert matched.returncode == 0, matched_text
    assert "artifact sha256" not in matched_text

    for root in (models, store):
        _fill_dir(root, "SharedDir", {"README.md": readme, "config.json": config})
    wrong = "ab" * 32
    agreed["artifact"]["files"][0]["sha256"] = wrong
    other["artifact"]["files"][0]["sha256"] = wrong
    _write_registry(registry, {"shared-a": agreed, "shared-b": other})
    differed = _run(env, "swap", "out", "SharedDir", "--yes")
    differed_text = differed.stdout + differed.stderr
    assert differed.returncode == 0, differed_text
    assert "matches the storage copy but not the artifact sha256" in differed_text

    for root in (models, store):
        _fill_dir(root, "SharedDir", {"README.md": readme, "config.json": config})
    other["artifact"]["files"][0]["sha256"] = "cd" * 32
    _write_registry(registry, {"shared-a": agreed, "shared-b": other})
    split = _run(env, "swap", "out", "SharedDir", "--yes")
    split_text = split.stdout + split.stderr
    assert split.returncode == 0, split_text
    assert "artifact sha256" not in split_text
