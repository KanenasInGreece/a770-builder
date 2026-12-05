#!/usr/bin/env python3
"""The installed command, not a hand-built Python environment.

`fetch` and `swap` go through skills/local-build/scripts/local-build.sh. The
scratch home, config, data and model directories are the only ones these tests
use. Nothing here contacts the network, a container runtime, or a GPU.
"""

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
