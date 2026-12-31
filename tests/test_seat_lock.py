#!/usr/bin/env python3
"""Seat lock and model-switch policy, through the real scripts.

Scratch home, config, builder.env and data. Fake docker, curl and nvtop.
Nothing is downloaded, built, or started on a card.
"""

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
REGISTRY = ROOT / "config" / "registry" / "a770.display.json"
QUALIFY = ROOT / "harness" / "qualify.sh"
RUN_SUITE = ROOT / "harness" / "run_suite.sh"
SERVE_COMPOSE = ROOT / "harness" / "serve_compose.sh"
BENCH_MODEL = ROOT / "harness" / "bench_model.sh"
RUN_ONE = ROOT / "harness" / "run_one.sh"
LADDER = ROOT / "harness" / "ladder.sh"
LOCKED = "qwen35-9b-q4km-vulkan"
OTHER = "gemma4-8b-e4b-q4km-vulkan"
QWEN = "Qwen3.5-9B-Q4_K_M.gguf"
GEMMA = "gemma-4-E4B-it-Q4_K_M.gguf"


def _script(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _layout(tmp_path: Path, *, switch=None, file_lock=None, env_lock=None):
    """Scratch config. A770B_* settings live in builder.env unless a test exports one."""
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    data = tmp_path / "data"
    models = tmp_path / "models"
    bind = tmp_path / "bin"
    cfg = xdg / "a770-builder"
    for path in (home, cfg, data / "logs", models, bind):
        path.mkdir(parents=True)
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    for row in registry["profiles"].values():
        (models / row["model"]).write_text("dummy\n", encoding="utf-8")
    serve_log = tmp_path / "serve.log"
    serve_log.write_text("", encoding="utf-8")
    docker_log = tmp_path / "docker.log"
    docker_log.write_text("", encoding="utf-8")
    _script(
        bind / "docker",
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$*" >> "$DOCKER_LOG"
            case " $* " in
              *" ps "*)
                if [ "${SERVE_PS_FAIL:-0}" = 1 ]; then exit 1; fi
                if [ "${SERVE_CONTAINER_UP:-0}" = 1 ]; then printf '%s\\n' cid123; fi
                exit 0 ;;
              *" image inspect "*) printf '%s\\n' sha256:same; exit 0 ;;
              *" inspect "*)
                if [ -n "${DOCKER_MOUNTS:-}" ]; then printf '%s\\n' "$DOCKER_MOUNTS"; fi
                exit 0 ;;
              *) exit 0 ;;
            esac
            """
        ),
    )
    _script(bind / "curl", "#!/usr/bin/env bash\nexit 1\n")
    _script(bind / "nvtop", "#!/usr/bin/env bash\nexit 1\n")
    _script(
        bind / "stub-serve.sh",
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            set -u
            log="${SERVE_LOG:?}"
            if [ "$1" = start ]; then
              printf 'start profile=%s\\n' "${A770B_LIVE_PROFILE-}" >> "$log"
            else
              printf '%s\\n' "$1" >> "$log"
            fi
            case "$1" in
              stop) exit 0 ;;
              start)
                if [ "${SERVE_FAIL_START:-0}" = 1 ]; then exit 1; fi
                if [ "${SERVE_FAIL_FIRST:-0}" = 1 ]; then
                  mark="${SERVE_FAIL_MARK:?}"
                  if [ ! -e "$mark" ]; then
                    : > "$mark"
                    exit 1
                  fi
                fi
                exit 0 ;;
              health) printf '%s\\n' "${STUB_HEALTH:-down}"; exit 0 ;;
              *) exit 0 ;;
            esac
            """
        ),
    )
    lines = [
        "A770B_CARD=a770",
        "A770B_CARD_MODE=display",
        f"A770B_DATA={data}",
        f"A770B_MODELS={models}",
        "A770B_REFUSE=/nonexistent",
        "A770B_SERVE=compose",
        "A770B_ALLOW_NO_NVTOP=1",
        "A770B_HOST=127.0.0.1",
        "A770B_PORT=9",
        f"A770B_API_KEY_FILE={cfg / 'api.key'}",
        "A770B_LLAMA_IMAGE=example.invalid/llama:test",
        f"A770B_DOCKER={bind / 'docker'}",
        "A770B_COMPOSE_PROJECT=seat-test",
        f"A770B_PROFILES_FILE={REGISTRY}",
        "A770B_VRAM_CAP_GIB=13",
    ]
    if switch is not None:
        lines.append(f"A770B_SWITCH={switch}")
    if env_lock is not None:
        lines.append(f"A770B_SEAT_PROFILE={env_lock}")
    (cfg / "builder.env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if file_lock is not None:
        (cfg / "seat-profile").write_text(file_lock + "\n", encoding="utf-8")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("A770B_") and k not in ("GGML_VK_DISABLE_COOPMAT", "XDG_CONFIG_HOME")
    }
    env.update(
        HOME=str(home),
        PATH=f"{bind}:{env.get('PATH', '')}",
        XDG_CONFIG_HOME=str(xdg),
        A770B_PROJECT=str(ROOT),
        SERVE=str(bind / "stub-serve.sh"),
        SERVE_LOG=str(serve_log),
        DOCKER_LOG=str(docker_log),
    )
    return {
        "env": env,
        "xdg": xdg,
        "cfg": cfg,
        "data": data,
        "models": models,
        "bind": bind,
        "serve_log": serve_log,
        "docker_log": docker_log,
        "lock_path": cfg / "seat-profile",
    }


def _run(box, *args, env_extra=None, timeout=40):
    env = dict(box["env"])
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(LOCAL_BUILD), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _lines(box):
    return box["serve_log"].read_text(encoding="utf-8").splitlines()


def _started(box):
    text = box["serve_log"].read_text(encoding="utf-8")
    return "start " in text or "\nstop\n" in f"\n{text}\n" or text.strip() == "stop"


def _live(box, pid, profile=LOCKED):
    logs = box["data"] / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    body = {
        "card": "a770",
        "backend": "vulkan",
        "mode": "display",
        "model": QWEN,
        "profile": profile,
        "pid": pid,
    }
    (logs / "live-backend.json").write_text(json.dumps(body) + "\n", encoding="utf-8")
    (logs / "llamacpp-a770.pid").write_text(f"{pid}\n", encoding="utf-8")


@pytest.fixture
def sleeper():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait()


def test_use_writes_the_lock_and_clear_removes_it(tmp_path):
    box = _layout(tmp_path)
    wrote = _run(box, "use", LOCKED)
    assert wrote.returncode == 0, wrote.stderr
    assert box["lock_path"].read_text(encoding="utf-8").strip() == LOCKED
    shown = _run(box, "use")
    assert shown.returncode == 0, shown.stderr
    assert f"seat lock: {LOCKED}" in shown.stdout
    assert f"source: {box['lock_path']}" in shown.stdout
    cleared = _run(box, "use", "--clear")
    assert cleared.returncode == 0, cleared.stderr
    assert not box["lock_path"].exists()
    again = _run(box, "use", "--clear")
    assert again.returncode == 0, again.stderr


def test_use_replaces_a_symlink_and_leaves_its_target(tmp_path):
    box = _layout(tmp_path)
    target = tmp_path / "other-file"
    target.write_text("keep\n", encoding="utf-8")
    box["lock_path"].symlink_to(target)
    wrote = _run(box, "use", LOCKED)
    assert wrote.returncode == 0, wrote.stderr
    assert target.read_text(encoding="utf-8") == "keep\n"
    assert not box["lock_path"].is_symlink()
    assert box["lock_path"].read_text(encoding="utf-8").strip() == LOCKED
    box["lock_path"].unlink()
    box["lock_path"].symlink_to(target)
    cleared = _run(box, "use", "--clear")
    assert cleared.returncode == 0, cleared.stderr
    assert not box["lock_path"].exists()
    assert target.read_text(encoding="utf-8") == "keep\n"


def test_use_refuses_a_name_outside_the_active_registry(tmp_path):
    box = _layout(tmp_path)
    refused = _run(box, "use", "not-a-profile")
    assert refused.returncode != 0
    assert "not measured" in refused.stderr
    assert "usage: local-build.sh" not in refused.stderr
    assert not box["lock_path"].exists()
    both = _run(box, "use", "--clear", LOCKED)
    assert both.returncode != 0
    assert not box["lock_path"].exists()


def test_environment_lock_wins_over_the_file(tmp_path):
    box = _layout(tmp_path, file_lock=LOCKED, env_lock=OTHER)
    shown = _run(box, "use")
    assert shown.returncode == 0, shown.stderr
    assert f"seat lock: {OTHER}" in shown.stdout
    assert "builder.env" in shown.stdout
    assert "source: environment" not in shown.stdout
    assert str(box["lock_path"]) not in shown.stdout
    refused = _run(box, "serve", LOCKED)
    assert refused.returncode != 0
    assert "seat lock is" in refused.stderr
    assert not _started(box)


def test_empty_environment_lock_stays_unlocked(tmp_path):
    box = _layout(tmp_path, file_lock=LOCKED, env_lock="")
    shown = _run(box, "use")
    assert shown.returncode == 0, shown.stderr
    assert "seat lock: unlocked" in shown.stdout
    assert box["lock_path"].read_text(encoding="utf-8").strip() == LOCKED
    served = _run(box, "serve", OTHER)
    assert served.returncode == 0, served.stdout + served.stderr
    assert any(line.startswith("start ") for line in _lines(box))


def test_a_bad_file_refuses_serve_and_still_allows_clear_status_and_stop(tmp_path):
    box = _layout(tmp_path)
    box["lock_path"].write_text("Not A Profile\n", encoding="utf-8")
    refused = _run(box, "serve", LOCKED, "--override-lock")
    assert refused.returncode != 0
    assert "use --clear" in refused.stderr
    assert not _started(box)
    status = _run(box, "status")
    assert status.returncode == 0, status.stderr
    assert "unusable" in status.stdout
    profiles = _run(box, "profiles")
    assert profiles.returncode == 0, profiles.stderr
    assert LOCKED in profiles.stdout
    shown = _run(box, "use")
    assert shown.returncode == 0, shown.stderr
    assert "unusable" in shown.stdout
    stopped = _run(box, "stop")
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    cleared = _run(box, "use", "--clear")
    assert cleared.returncode == 0, cleared.stderr
    assert not box["lock_path"].exists()


def test_unknown_registry_name_in_the_file_does_not_unlock(tmp_path):
    box = _layout(tmp_path, file_lock="not-a-profile")
    refused = _run(box, "serve", LOCKED)
    assert refused.returncode != 0
    assert "not in the active registry" in refused.stderr
    assert "use --clear" in refused.stderr
    assert not _started(box)
    assert box["lock_path"].read_text(encoding="utf-8").strip() == "not-a-profile"


def test_another_profile_is_refused_before_stop_or_start(tmp_path):
    box = _layout(tmp_path, file_lock=LOCKED)
    brief = tmp_path / "brief.md"
    brief.write_text("task\n", encoding="utf-8")
    for args in (
        ("serve", OTHER),
        ("bench", OTHER),
        ("run", "/nonexistent/seat", str(brief), "--profile", OTHER),
    ):
        box["serve_log"].write_text("", encoding="utf-8")
        refused = _run(box, *args)
        assert refused.returncode != 0, args
        text = refused.stderr
        assert "seat lock is " + LOCKED in text
        assert "source: " in text
        assert "--override-lock" in text
        assert not _started(box)


def test_the_same_profile_is_not_refused_by_the_lock(tmp_path):
    box = _layout(tmp_path, file_lock=LOCKED)
    served = _run(box, "serve", LOCKED)
    assert served.returncode == 0, served.stdout + served.stderr
    assert any(line.startswith("start ") for line in _lines(box))


def test_override_lock_serves_another_profile(tmp_path):
    box = _layout(tmp_path, file_lock=LOCKED)
    served = _run(box, "serve", OTHER, "--override-lock")
    assert served.returncode == 0, served.stdout + served.stderr
    assert any("profile=" + OTHER in line for line in _lines(box))


def test_an_unset_host_still_serves_without_a_replace_flag(tmp_path, sleeper):
    box = _layout(tmp_path)
    _live(box, sleeper, LOCKED)
    served = _run(box, "serve", OTHER)
    assert served.returncode == 0, served.stdout + served.stderr
    assert any(line.startswith("start ") for line in _lines(box))
    status = _run(box, "status")
    assert "seat lock:" not in status.stdout
    assert "switch:" not in status.stdout
    models = _run(box, "models", "--json")
    assert models.returncode == 0, models.stderr
    doc = json.loads(models.stdout)
    assert "seat_lock" not in doc
    assert "switch" not in doc


def test_ask_refuses_a_different_loaded_profile_until_replace(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    refused = _run(box, "serve", OTHER)
    assert refused.returncode != 0
    assert "--replace" in refused.stderr
    assert LOCKED in refused.stderr
    assert not _started(box)
    replaced = _run(box, "serve", OTHER, "--replace")
    assert replaced.returncode == 0, replaced.stdout + replaced.stderr
    assert any(line.startswith("start ") for line in _lines(box))


def test_never_refuses_replacement_even_with_replace(tmp_path, sleeper):
    box = _layout(tmp_path, switch="never")
    _live(box, sleeper, LOCKED)
    refused = _run(box, "serve", OTHER, "--replace")
    assert refused.returncode != 0
    assert "never" in refused.stderr
    assert "A770B_SWITCH" in refused.stderr
    assert not _started(box)


def test_an_unknown_switch_value_refuses_before_start(tmp_path):
    box = _layout(tmp_path, switch="sideways")
    refused = _run(box, "serve", LOCKED)
    assert refused.returncode != 0
    assert "ask, never or allow" in refused.stderr
    assert not _started(box)


def test_status_names_an_invalid_switch_value(tmp_path):
    box = _layout(tmp_path, switch="sometimes")
    status = _run(box, "status")
    assert status.returncode == 0, status.stdout + status.stderr
    assert "sometimes" in status.stdout
    assert "ask, never or allow" in status.stdout
    refused = _run(box, "serve", LOCKED)
    assert refused.returncode != 0
    assert "ask, never or allow" in refused.stderr
    assert not _started(box)


def test_the_same_loaded_profile_may_restart_under_ask(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    requested = (box["models"] / QWEN).resolve()
    _live(box, sleeper, LOCKED)
    # The sidecar stores only the base name. The restart is allowed because the
    # mark names this file, which is the file serve is about to start.
    (box["data"] / "logs" / "llamacpp-a770.model").write_text(f"{requested}\n8192\n", encoding="utf-8")
    served = _run(box, "serve", LOCKED, env_extra={"STUB_HEALTH": "ready"})
    assert served.returncode == 0, served.stdout + served.stderr
    assert "--replace" not in served.stderr
    assert any(line.startswith("start ") for line in _lines(box))


def test_an_unidentified_running_container_is_a_different_model(tmp_path):
    box = _layout(tmp_path, switch="ask")
    refused = _run(box, "serve", LOCKED, env_extra={"SERVE_CONTAINER_UP": "1"})
    assert refused.returncode != 0
    assert "cannot be identified" in refused.stderr
    assert not _started(box)


def test_allow_keeps_the_pidfile_missing_refusal_without_stopping(tmp_path):
    box = _layout(tmp_path, switch="allow")
    refused = _run(box, "serve", LOCKED, env_extra={"SERVE_CONTAINER_UP": "1"})
    assert "pidfile is missing" in refused.stdout + refused.stderr
    assert not _started(box)


def test_a_restored_model_is_a_failed_serve(tmp_path, sleeper):
    box = _layout(tmp_path)
    _live(box, sleeper, LOCKED)
    mark = tmp_path / "failed-once"
    restored = _run(
        box, "serve", OTHER, "--replace",
        env_extra={"SERVE_FAIL_FIRST": "1", "SERVE_FAIL_MARK": str(mark)},
    )
    assert restored.returncode != 0, restored.stdout + restored.stderr
    assert f"rolling back to {LOCKED}" in restored.stdout
    assert f"{LOCKED} is serving" in restored.stdout
    assert any("profile=" + LOCKED in line and line.startswith("start ") for line in _lines(box))


def test_a_missing_weight_names_an_exportable_model_variable(tmp_path):
    box = _layout(tmp_path)
    (box["models"] / QWEN).unlink()
    refused = _run(box, "serve", LOCKED)
    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert "A770B_QWEN35_9B_Q4KM_VULKAN_MODEL" in refused.stderr
    assert "A770B_QWEN35-9B" not in refused.stderr


def test_rollback_after_a_failed_reload_is_not_refused(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    # The sycl row is not in the shipped registry. Lock the comparison by serving
    # the other shipped profile and failing its start, which must bring the old one back.
    refused_first = _run(box, "serve", OTHER, "--replace", env_extra={"SERVE_FAIL_START": "1"})
    assert "rolling back" in refused_first.stdout
    lines = _lines(box)
    assert any("profile=" + OTHER in line for line in lines)
    assert any("profile=" + LOCKED in line and line.startswith("start ") for line in lines)


def test_direct_start_refuses_before_compose_down(tmp_path):
    box = _layout(tmp_path, switch="ask")
    env = dict(box["env"])
    env.update(
        A770B_DATA=str(box["data"]),
        A770B_MODELS=str(box["models"]),
        A770B_SERVE="compose",
        A770B_SERVED_BACKEND="vulkan",
        A770B_SERVED_ENGINE="llama.cpp",
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_REFUSE="/nonexistent",
        A770B_ALLOW_NO_NVTOP="1",
        A770B_VRAM_CAP_GIB="13",
        A770B_LLAMA_IMAGE="example.invalid/llama:test",
        A770B_DRM_CARD="/dev/dri/card0",
        A770B_DRM_RENDER="/dev/dri/renderD128",
        A770B_RENDER_GID="105",
        A770B_VIDEO_GID="39",
        A770B_DOCKER=str(box["bind"] / "docker"),
        A770B_COMPOSE_FILE=str(ROOT / "compose" / "a770-vulkan.yaml"),
        A770B_COMPOSE_PROJECT="seat-test",
        A770B_HOST="127.0.0.1",
        A770B_PORT="9",
        A770B_SWITCH="ask",
        A770B_LIVE_PROFILE=OTHER,
        SERVE_CONTAINER_UP="1",
    )
    done = subprocess.run(
        ["bash", str(SERVE_COMPOSE), "start", str(box["models"] / QWEN), "8192"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    log = box["docker_log"].read_text(encoding="utf-8")
    assert done.returncode != 0, done.stdout + done.stderr
    assert "switch refused" in done.stderr
    assert "down" not in log.split()
    assert "up" not in log.split()


def test_bench_model_refuses_before_its_stop(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    env = dict(box["env"])
    env.update(
        A770B_DATA=str(box["data"]),
        A770B_PROJECT=str(ROOT),
        A770B_SWITCH="ask",
        A770B_LIVE_PROFILE=OTHER,
        A770B_HEALTH_TRIES="1",
        A770B_SERVE_SCRIPT=str(box["bind"] / "stub-serve.sh"),
        A770B_ALLOW_NO_NVTOP="1",
        A770B_DOCKER=str(box["bind"] / "docker"),
        A770B_COMPOSE_PROJECT="seat-test",
        A770B_SERVE="compose",
    )
    done = subprocess.run(
        ["bash", str(BENCH_MODEL), "label", str(box["models"] / QWEN), "8192"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert done.returncode != 0
    assert "--replace" in done.stderr
    assert not _started(box)


def test_qualify_never_refuses_before_a_job(tmp_path):
    box = _layout(tmp_path, switch="never")
    env = dict(box["env"])
    env["A770B_SWITCH"] = "never"
    env["A770B_DATA"] = str(box["data"])
    env["A770B_CARD"] = "a770"
    env["A770B_REFUSE"] = "/nonexistent"
    done = subprocess.run(
        ["bash", str(QUALIFY), "start", "--dry-run", "--engine", "llama.cpp", "--model", QWEN],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert done.returncode != 0
    assert "Nothing was started" in done.stderr
    assert "reviewer" in done.stderr
    assert not (box["data"] / "qualify").exists()
    text = QUALIFY.read_text(encoding="utf-8")
    assert 'serve "$PROFILE_NAME" --measure --override-lock --replace' in text


def test_run_suite_never_refuses_and_ask_dry_run_passes_both_flags(tmp_path):
    box = _layout(tmp_path, switch="never")
    env = dict(box["env"])
    env.update(
        A770B_DATA=str(box["data"]),
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_REFUSE="/nonexistent",
        A770B_PROFILES_FILE=str(REGISTRY),
        A770B_SWITCH="never",
        A770B_PROJECT=str(ROOT),
    )
    refused = subprocess.run(
        ["bash", str(RUN_SUITE), LOCKED, "--stages", "s0", "--dry-run",
         "--reviewer", OTHER],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert refused.returncode != 0
    assert "Nothing was started" in refused.stderr
    assert "reviewer" in refused.stderr
    assert "[dry-run]" not in refused.stdout
    env["A770B_SWITCH"] = "ask"
    (box["cfg"] / "builder.env").write_text(
        (box["cfg"] / "builder.env").read_text(encoding="utf-8").replace(
            "A770B_SWITCH=never", "A770B_SWITCH=ask"
        ),
        encoding="utf-8",
    )
    planned = subprocess.run(
        ["bash", str(RUN_SUITE), LOCKED, "--stages", "s0", "--dry-run",
         "--reviewer", OTHER],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert "--override-lock" in planned.stdout
    assert "--replace" in planned.stdout
    assert "serve " + OTHER in planned.stdout


def test_allow_does_not_replace_yes_for_fetch_or_swap(tmp_path):
    box = _layout(tmp_path, switch="allow")
    before = {path.name: path.read_bytes() for path in box["models"].iterdir()}
    fetched = _run(box, "fetch", LOCKED)
    assert fetched.returncode == 2, fetched.stderr
    assert "--yes" in fetched.stdout
    swapped = _run(box, "swap", "out", LOCKED)
    assert swapped.returncode != 0
    after = {path.name: path.read_bytes() for path in box["models"].iterdir()}
    assert after == before


def test_status_and_models_show_the_lock_and_the_switch_when_set(tmp_path):
    box = _layout(tmp_path, switch="ask", file_lock=LOCKED)
    status = _run(box, "status")
    assert status.returncode == 0, status.stderr
    assert f"seat lock: {LOCKED}" in status.stdout
    assert "source: " in status.stdout
    assert "switch: ask" in status.stdout
    models = _run(box, "models", "--json")
    assert models.returncode == 0, models.stderr
    doc = json.loads(models.stdout)
    assert doc["seat_lock"]["profile"] == LOCKED
    assert "source" in doc["seat_lock"]
    assert doc["switch"] == "ask"
    text = _run(box, "models")
    assert f"seat lock: {LOCKED}" in text.stdout
    assert "switch: ask" in text.stdout


def _append(box, text):
    path = box["cfg"] / "builder.env"
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def _ps_lines(box):
    return [
        line for line in box["docker_log"].read_text(encoding="utf-8").splitlines()
        if " ps " in f" {line} "
    ]


def _direct(box, *args, env_extra=None):
    env = dict(box["env"])
    env.update(
        A770B_DATA=str(box["data"]),
        A770B_MODELS=str(box["models"]),
        A770B_SERVE="compose",
        A770B_SERVED_BACKEND="vulkan",
        A770B_SERVED_ENGINE="llama.cpp",
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_REFUSE="/nonexistent",
        A770B_ALLOW_NO_NVTOP="1",
        A770B_VRAM_CAP_GIB="13",
        A770B_LLAMA_IMAGE="example.invalid/llama:test",
        A770B_DRM_CARD="/dev/dri/card0",
        A770B_DRM_RENDER="/dev/dri/renderD128",
        A770B_RENDER_GID="105",
        A770B_VIDEO_GID="39",
        A770B_DOCKER=str(box["bind"] / "docker"),
        A770B_COMPOSE_FILE=str(ROOT / "compose" / "a770-vulkan.yaml"),
        A770B_COMPOSE_PROJECT="seat-test",
        A770B_HOST="127.0.0.1",
        A770B_PORT="9",
        A770B_PROJECT=str(ROOT),
    )
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(SERVE_COMPOSE), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )


def _project_without_reader(tmp_path):
    proj = tmp_path / "proj"
    harness = proj / "harness"
    harness.mkdir(parents=True)
    for entry in (ROOT / "harness").iterdir():
        if entry.name in ("seat_profile.py", "__pycache__"):
            continue
        os.symlink(entry, harness / entry.name)
    for name in ("config", "compose", "kit", "briefs", "skills"):
        src = ROOT / name
        if src.exists():
            os.symlink(src, proj / name)
    return proj


def test_builder_env_replace_does_not_open_the_fence(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _append(box, "A770B_REPLACE=1\n")
    _live(box, sleeper, LOCKED)
    refused = _run(box, "serve", OTHER)
    assert refused.returncode != 0
    assert "--replace" in refused.stderr
    assert not _started(box)


def test_inherited_replace_does_not_open_the_fence(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    refused = _run(box, "serve", OTHER, env_extra={"A770B_REPLACE": "1"})
    assert refused.returncode != 0
    assert "--replace" in refused.stderr
    assert not _started(box)


def test_builder_env_rollback_does_not_pass_never(tmp_path, sleeper):
    box = _layout(tmp_path, switch="never")
    _append(box, "A770B_SWITCH_ROLLBACK=1\n")
    _live(box, sleeper, LOCKED)
    refused = _run(box, "serve", OTHER)
    assert refused.returncode != 0
    assert "never" in refused.stderr
    assert not _started(box)


def test_inherited_rollback_does_not_pass_never(tmp_path, sleeper):
    box = _layout(tmp_path, switch="never")
    _live(box, sleeper, LOCKED)
    refused = _run(box, "serve", OTHER, env_extra={"A770B_SWITCH_ROLLBACK": "1"})
    assert refused.returncode != 0
    assert "never" in refused.stderr
    assert not _started(box)


def test_builder_env_replace_does_not_open_a_direct_start(tmp_path):
    box = _layout(tmp_path, switch="ask")
    _append(box, "A770B_REPLACE=1\n")
    done = _direct(
        box, "start", str(box["models"] / QWEN), "8192",
        env_extra={"A770B_SWITCH": "ask", "A770B_LIVE_PROFILE": OTHER, "SERVE_CONTAINER_UP": "1"},
    )
    log = box["docker_log"].read_text(encoding="utf-8")
    assert done.returncode != 0, done.stdout + done.stderr
    assert "switch refused" in done.stderr
    assert "down" not in log.split()


def test_a_refused_serve_leaves_the_sidecar(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    other = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _live(box, sleeper, LOCKED)
        (box["data"] / "logs" / "llamacpp-a770.pid").write_text(f"{other.pid}\n", encoding="utf-8")
        side = box["data"] / "logs" / "live-backend.json"
        before = side.read_bytes()
        refused = _run(box, "serve", OTHER, env_extra={"SERVE_CONTAINER_UP": "1"})
        assert refused.returncode != 0
        assert "--replace" in refused.stderr
        assert not _started(box)
        assert side.read_bytes() == before
    finally:
        other.kill()
        other.wait()


def test_ladder_never_refuses_before_the_dry_run(tmp_path):
    box = _layout(tmp_path, switch="never")
    env = dict(box["env"])
    env["A770B_SWITCH"] = "never"
    env["A770B_DATA"] = str(box["data"])
    done = subprocess.run(
        ["bash", str(LADDER), LOCKED, "--dry-run"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert done.returncode != 0
    assert "Nothing was started" in done.stderr
    assert "rung 1" not in done.stdout
    assert "rung 6" not in done.stdout


def test_ladder_refuses_an_unusable_seat_file_before_the_dry_run(tmp_path):
    box = _layout(tmp_path)
    box["lock_path"].write_text("Not A Profile\n", encoding="utf-8")
    env = dict(box["env"])
    env["A770B_DATA"] = str(box["data"])
    done = subprocess.run(
        ["bash", str(LADDER), LOCKED, "--dry-run"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert done.returncode != 0
    assert "Nothing was started" in done.stderr
    assert "unusable" in done.stderr
    assert "rung 1" not in done.stdout


def test_same_label_with_different_weights_is_a_replacement(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    (box["data"] / "logs" / "live-backend.json").write_text(
        json.dumps({
            "card": "a770",
            "backend": "vulkan",
            "mode": "display",
            "model": GEMMA,
            "profile": LOCKED,
            "pid": sleeper,
        }) + "\n",
        encoding="utf-8",
    )
    refused = _run(box, "serve", LOCKED)
    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert "--replace" in refused.stderr
    assert not _started(box)

    env = dict(box["env"])
    env.update(
        A770B_DATA=str(box["data"]),
        A770B_PROJECT=str(ROOT),
        A770B_SWITCH="ask",
        A770B_LIVE_PROFILE=LOCKED,
        PROFILE=LOCKED,
        A770B_HEALTH_TRIES="1",
        A770B_SERVE_SCRIPT=str(box["bind"] / "stub-serve.sh"),
        A770B_ALLOW_NO_NVTOP="1",
        A770B_DOCKER=str(box["bind"] / "docker"),
        A770B_COMPOSE_PROJECT="seat-test",
        A770B_SERVE="compose",
    )
    box["serve_log"].write_text("", encoding="utf-8")
    benched = subprocess.run(
        ["bash", str(BENCH_MODEL), "label", str(box["models"] / QWEN), "8192"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert benched.returncode != 0
    assert "--replace" in benched.stderr
    assert not _started(box)

    box["docker_log"].write_text("", encoding="utf-8")
    started = _direct(
        box, "start", str(box["models"] / QWEN), "8192",
        env_extra={"A770B_SWITCH": "ask", "A770B_LIVE_PROFILE": LOCKED},
    )
    log = box["docker_log"].read_text(encoding="utf-8")
    assert started.returncode != 0, started.stdout + started.stderr
    assert "switch refused" in started.stderr
    assert "down" not in log.split()


def test_run_one_compares_the_loaded_file(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    seat = tmp_path / "seat"
    seat.mkdir()
    subprocess.run(["git", "init", "-q", str(seat)], check=True, capture_output=True)
    opencode = tmp_path / "opencode"
    opencode.mkdir()
    _script(
        opencode / "opencode",
        "#!/bin/sh\ncase \"$1\" in --version) echo 1.19.6;; run) echo ' --dir ';; esac\nexit 0\n",
    )
    env = dict(box["env"])
    env.update(
        A770B_DATA=str(box["data"]),
        A770B_PROJECT=str(ROOT),
        A770B_SWITCH="ask",
        A770B_SEAT=str(seat),
        PROFILE=LOCKED,
        A770B_OPENCODE_BIN=str(opencode),
        A770B_HEALTH_TRIES="1",
        A770B_SERVE_SCRIPT=str(box["bind"] / "stub-serve.sh"),
        A770B_ALLOW_NO_NVTOP="1",
        A770B_DOCKER=str(box["bind"] / "docker"),
        A770B_COMPOSE_PROJECT="seat-test",
        A770B_SERVE="compose",
        A770B_REFUSE="/nonexistent",
    )
    done = subprocess.run(
        ["bash", str(RUN_ONE), "label", str(box["models"] / GEMMA), "8192"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert done.returncode != 0
    assert "--replace" in done.stderr
    # bench_model refuses before its own stop. run_one still stops the server
    # after that refusal; it must not have started the other weights.
    assert "start " not in box["serve_log"].read_text(encoding="utf-8")


def test_a_missing_reader_with_a_seat_file_refuses(tmp_path):
    box = _layout(tmp_path, file_lock=LOCKED)
    proj = _project_without_reader(tmp_path)
    refused = _run(box, "serve", OTHER, env_extra={"A770B_PROJECT": str(proj)})
    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert "could not be read" in refused.stderr
    assert not _started(box)


def test_a_missing_reader_with_no_seat_file_stays_unlocked(tmp_path):
    box = _layout(tmp_path)
    proj = _project_without_reader(tmp_path)
    served = _run(box, "serve", LOCKED, env_extra={"A770B_PROJECT": str(proj)})
    assert served.returncode == 0, served.stdout + served.stderr
    assert any(line.startswith("start ") for line in _lines(box))


def test_use_says_when_builder_env_still_overrides_the_file(tmp_path):
    box = _layout(tmp_path, env_lock=LOCKED)
    wrote = _run(box, "use", OTHER)
    assert wrote.returncode == 0, wrote.stderr
    assert "still overrides the file" in wrote.stdout
    assert "builder.env" in wrote.stdout
    assert box["lock_path"].read_text(encoding="utf-8").strip() == OTHER
    cleared = _run(box, "use", "--clear")
    assert cleared.returncode == 0, cleared.stderr
    assert "seat lock: unlocked" in cleared.stdout
    assert "still overrides the file" in cleared.stdout
    assert "builder.env" in cleared.stdout
    assert not box["lock_path"].exists()


def test_use_clear_says_when_an_empty_setting_still_overrides(tmp_path):
    box = _layout(tmp_path, env_lock="")
    cleared = _run(box, "use", "--clear")
    assert cleared.returncode == 0, cleared.stderr
    assert "still overrides the file" in cleared.stdout
    assert "builder.env" in cleared.stdout


def test_use_clear_does_not_warn_when_only_the_file_was_set(tmp_path):
    box = _layout(tmp_path, file_lock=LOCKED)
    cleared = _run(box, "use", "--clear")
    assert cleared.returncode == 0, cleared.stdout + cleared.stderr
    assert "seat lock: unlocked" in cleared.stdout
    assert "still overrides the file" not in cleared.stdout
    assert not box["lock_path"].exists()


def test_an_exported_seat_profile_is_still_named_environment(tmp_path):
    box = _layout(tmp_path, file_lock=LOCKED)
    shown = _run(box, "status", env_extra={"A770B_SEAT_PROFILE": OTHER})
    assert shown.returncode == 0, shown.stderr
    assert f"seat lock: {OTHER}" in shown.stdout
    assert "source: environment" in shown.stdout


def _direct_env(box, extra=None):
    env = dict(box["env"])
    env.update(
        A770B_DATA=str(box["data"]),
        A770B_MODELS=str(box["models"]),
        A770B_SERVE="compose",
        A770B_SERVED_BACKEND="vulkan",
        A770B_SERVED_ENGINE="llama.cpp",
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_REFUSE="/nonexistent",
        A770B_ALLOW_NO_NVTOP="1",
        A770B_VRAM_CAP_GIB="13",
        A770B_LLAMA_IMAGE="example.invalid/llama:test",
        A770B_DRM_CARD="/dev/dri/card0",
        A770B_DRM_RENDER="/dev/dri/renderD128",
        A770B_RENDER_GID="105",
        A770B_VIDEO_GID="39",
        A770B_DOCKER=str(box["bind"] / "docker"),
        A770B_COMPOSE_FILE=str(ROOT / "compose" / "a770-vulkan.yaml"),
        A770B_COMPOSE_PROJECT="seat-test",
        A770B_HOST="127.0.0.1",
        A770B_PORT="9",
        A770B_PROJECT=str(ROOT),
    )
    if extra:
        env.update(extra)
    return env


def _opencode(tmp_path):
    opencode = tmp_path / "opencode"
    opencode.mkdir()
    _script(
        opencode / "opencode",
        "#!/bin/sh\ncase \"$1\" in --version) echo 1.19.6;; run) echo ' --dir ';; esac\nexit 0\n",
    )
    return opencode


def test_inherited_replace_does_not_open_a_direct_ladder(tmp_path, sleeper):
    """ladder.sh has no --replace flag. A value left in the shell must not replace a loaded model."""
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, OTHER)
    env = _direct_env(box, {
        "A770B_SWITCH": "ask",
        "A770B_REPLACE": "1",
        "A770B_OPENCODE_BIN": str(_opencode(tmp_path)),
        "PATH": f"{box['bind']}:{box['env'].get('PATH', '')}",
    })
    done = subprocess.run(
        ["bash", str(LADDER), LOCKED],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    log = box["docker_log"].read_text(encoding="utf-8")
    assert done.returncode != 0, done.stdout + done.stderr
    assert "switch refused" in done.stderr
    assert "down" not in log.split()


def test_inherited_replace_does_not_open_a_direct_bench_model(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    env = _direct_env(box, {
        "A770B_SWITCH": "ask",
        "A770B_REPLACE": "1",
        "A770B_HEALTH_TRIES": "1",
        "A770B_SERVE_SCRIPT": str(box["bind"] / "stub-serve.sh"),
    })
    done = subprocess.run(
        ["bash", str(BENCH_MODEL), "label", str(box["models"] / GEMMA), "8192"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert done.returncode != 0, done.stdout + done.stderr
    assert "switch refused" in done.stderr
    assert "start " not in box["serve_log"].read_text(encoding="utf-8")


def test_inherited_replace_does_not_open_a_direct_run_one(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    seat = tmp_path / "seat"
    seat.mkdir()
    subprocess.run(["git", "init", "-q", str(seat)], check=True, capture_output=True)
    env = _direct_env(box, {
        "A770B_SWITCH": "ask",
        "A770B_REPLACE": "1",
        "A770B_SEAT": str(seat),
        "PROFILE": LOCKED,
        "A770B_OPENCODE_BIN": str(_opencode(tmp_path)),
        "A770B_HEALTH_TRIES": "1",
        "A770B_SERVE_SCRIPT": str(box["bind"] / "stub-serve.sh"),
    })
    done = subprocess.run(
        ["bash", str(RUN_ONE), "label", str(box["models"] / GEMMA), "8192"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert done.returncode != 0, done.stdout + done.stderr
    assert "switch refused" in done.stderr
    assert "start " not in box["serve_log"].read_text(encoding="utf-8")


def test_a_direct_serve_compose_start_honours_an_exported_replace(tmp_path, sleeper):
    """qualify's llama.cpp phase sets A770B_REPLACE on this one command. A direct start keeps that flag."""
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, OTHER)
    done = _direct(
        box, "start", str(box["models"] / QWEN), "8192",
        env_extra={"A770B_SWITCH": "ask", "A770B_REPLACE": "1", "A770B_LIVE_PROFILE": LOCKED},
    )
    assert "switch refused" not in done.stderr, done.stdout + done.stderr
    assert "down" in box["docker_log"].read_text(encoding="utf-8").split()


def test_same_base_name_with_a_different_resolved_path_is_a_replacement(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    other_dir = tmp_path / "other-weights"
    other_dir.mkdir()
    loaded = other_dir / QWEN
    loaded.write_text("other\n", encoding="utf-8")
    requested = box["models"] / QWEN
    _live(box, sleeper, LOCKED)
    (box["data"] / "logs" / "llamacpp-a770.model").write_text(f"{loaded}\n8192\n", encoding="utf-8")
    env = _direct_env(box, {
        "A770B_SWITCH": "ask",
        "A770B_LIVE_PROFILE": LOCKED,
        "A770B_HEALTH_TRIES": "1",
        "A770B_SERVE_SCRIPT": str(box["bind"] / "stub-serve.sh"),
    })
    benched = subprocess.run(
        ["bash", str(BENCH_MODEL), "label", str(requested), "8192"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert benched.returncode != 0, benched.stdout + benched.stderr
    assert "switch refused" in benched.stderr
    assert str(loaded) in benched.stderr
    assert str(requested) in benched.stderr
    assert "start " not in box["serve_log"].read_text(encoding="utf-8")

    box["docker_log"].write_text("", encoding="utf-8")
    started = _direct(
        box, "start", str(requested), "8192",
        env_extra={"A770B_SWITCH": "ask", "A770B_LIVE_PROFILE": LOCKED},
    )
    assert started.returncode != 0, started.stdout + started.stderr
    assert "switch refused" in started.stderr
    assert str(loaded) in started.stderr
    assert "down" not in box["docker_log"].read_text(encoding="utf-8").split()


def test_same_base_name_with_a_different_mounted_file_is_a_replacement(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    other_dir = tmp_path / "mounted-weights"
    other_dir.mkdir()
    loaded = other_dir / QWEN
    loaded.write_text("mounted\n", encoding="utf-8")
    requested = box["models"] / QWEN
    _live(box, sleeper, LOCKED)
    mounts = json.dumps([
        {"Source": str(loaded), "Destination": f"/models/{QWEN}"},
    ])
    done = _direct(
        box, "start", str(requested), "8192",
        env_extra={
            "A770B_SWITCH": "ask",
            "A770B_LIVE_PROFILE": LOCKED,
            "SERVE_CONTAINER_UP": "1",
            "DOCKER_MOUNTS": mounts,
        },
    )
    assert done.returncode != 0, done.stdout + done.stderr
    assert "switch refused" in done.stderr
    assert str(loaded.resolve()) in done.stderr
    assert "down" not in box["docker_log"].read_text(encoding="utf-8").split()


def test_a_resolved_mark_of_the_same_file_may_restart_under_ask(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    requested = (box["models"] / QWEN).resolve()
    _live(box, sleeper, LOCKED)
    (box["data"] / "logs" / "llamacpp-a770.model").write_text(f"{requested}\n8192\n", encoding="utf-8")
    served = _run(
        box, "serve", LOCKED,
        env_extra={"STUB_HEALTH": "ready", "A770B_SWITCH": "ask"},
    )
    assert served.returncode == 0, served.stdout + served.stderr
    assert "switch refused" not in served.stderr
    assert any(line.startswith("start ") for line in _lines(box))


def test_a_base_name_alone_is_reported_when_the_loaded_path_is_absent(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    served = _run(box, "serve", LOCKED, env_extra={"STUB_HEALTH": "ready", "A770B_SWITCH": "ask"})
    assert served.returncode != 0, served.stdout + served.stderr
    assert "base name" in served.stderr
    assert "not compared" in served.stderr
    refused = [line for line in served.stderr.splitlines() if "switch refused" in line]
    assert refused
    assert ".." not in refused[0]
    assert refused[0].rstrip().endswith(".")
    assert not _started(box)


def test_a_different_loaded_file_is_one_sentence_per_stop(tmp_path, sleeper):
    box = _layout(tmp_path, switch="ask")
    _live(box, sleeper, LOCKED)
    loaded = (box["models"] / QWEN).resolve()
    (box["data"] / "logs" / "llamacpp-a770.model").write_text(f"{loaded}\n8192\n", encoding="utf-8")
    refused = _run(box, "serve", OTHER, env_extra={"A770B_SWITCH": "ask"})
    assert refused.returncode != 0, refused.stdout + refused.stderr
    line = next(item for item in refused.stderr.splitlines() if "switch refused" in item)
    assert ". The loaded file is " in line
    assert ".." not in line
    assert line.rstrip().endswith(".")
    assert not _started(box)


def test_an_unreadable_reader_names_reinstall_or_sync(tmp_path):
    box = _layout(tmp_path, file_lock=LOCKED)
    proj = _project_without_reader(tmp_path)
    refused = _run(box, "serve", OTHER, env_extra={"A770B_PROJECT": str(proj)})
    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert "sync_local_build.sh" in refused.stderr
    assert "use --clear" not in refused.stderr
    assert not _started(box)
    env = dict(box["env"])
    env["A770B_PROJECT"] = str(proj)
    env["A770B_DATA"] = str(box["data"])
    ladder = subprocess.run(
        ["bash", str(LADDER), LOCKED, "--dry-run"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert ladder.returncode != 0, ladder.stdout + ladder.stderr
    assert "sync_local_build.sh" in ladder.stderr
    assert "Nothing was started" in ladder.stderr
    assert "use --clear" not in ladder.stderr


def test_docs_forbid_an_agent_setting_switch_or_the_seat_profile():
    sentence = (
        "A calling agent must not set or override `A770B_SWITCH` or "
        "`A770B_SEAT_PROFILE` in the environment. The environment outranks `builder.env`."
    )
    skill = (ROOT / "skills" / "local-build" / "SKILL.md").read_text(encoding="utf-8")
    running = (ROOT / "docs" / "src" / "running.md").read_text(encoding="utf-8")
    assert "`A770B_SWITCH`" in skill
    assert "`A770B_SEAT_PROFILE`" in skill
    assert "outranks `builder.env`" in skill
    assert "Keep `A770B_SWITCH` and `A770B_SEAT_PROFILE` unset" in skill
    perms = skill.split("## Permissions", 1)[1].split("\n## ", 1)[0]
    ask_line = next(line for line in perms.splitlines() if "**Ask the user first:**" in line)
    assert "`A770B_SWITCH`" in ask_line
    assert "`A770B_SEAT_PROFILE`" in ask_line
    assert "with or without `--replace`" in ask_line
    assert "idle card" in skill
    assert sentence in running
    assert "honours an exported `A770B_REPLACE`" in running


def test_allow_and_unset_do_not_ask_docker_in_the_fence(tmp_path):
    box = _layout(tmp_path / "allow", switch="allow")
    served = _run(box, "serve", LOCKED)
    assert served.returncode == 0, served.stdout + served.stderr
    assert any(line.startswith("start ") for line in _lines(box))
    assert len(_ps_lines(box)) == 1

    box = _layout(tmp_path / "unset")
    served = _run(box, "serve", LOCKED)
    assert served.returncode == 0, served.stdout + served.stderr
    assert len(_ps_lines(box)) == 1

    box = _layout(tmp_path / "ask", switch="ask")
    served = _run(box, "serve", LOCKED)
    assert served.returncode == 0, served.stdout + served.stderr
    assert len(_ps_lines(box)) == 2

    box = _layout(tmp_path / "unreadable", switch="ask")
    refused = _run(box, "serve", LOCKED, env_extra={"SERVE_PS_FAIL": "1"})
    assert refused.returncode != 0
    assert "could not be read" in refused.stderr
    assert not _started(box)
