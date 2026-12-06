#!/usr/bin/env python3
"""Command fixes that go through the real local-build.sh.

Scratch home, config, builder.env and data. No download, build, container or GPU.
"""

import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
PROFILE = "qwen35-9b-q4km-vulkan"


def _script(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _base_env(tmp_path: Path) -> dict:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    (xdg / "a770-builder").mkdir(parents=True)
    home.mkdir()
    env = os.environ.copy()
    env.pop("A770B_SEAT_PROFILE", None)
    for name in list(env):
        if name.startswith("A770B_"):
            env.pop(name)
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(xdg),
        A770B_PROJECT=str(ROOT),
        A770B_CARD="a770",
        A770B_CARD_MODE="display",
        A770B_REFUSE="/nonexistent",
        A770B_ALLOW_NO_NVTOP="1",
    )
    (xdg / "a770-builder" / "builder.env").write_text(
        "\n".join((
            "A770B_CARD=a770",
            "A770B_CARD_MODE=display",
            "A770B_REFUSE=/nonexistent",
        )) + "\n",
        encoding="utf-8",
    )
    return env


def _run(env: dict, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(LOCAL_BUILD), *args],
        cwd=cwd or ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_missing_brief_is_not_an_unknown_argument(tmp_path):
    env = _base_env(tmp_path)
    done = _run(env, "run", "/nonexistent/brief.md", "--profile", PROFILE)
    text = done.stdout + done.stderr
    assert done.returncode != 0, text
    assert "brief not found: /nonexistent/brief.md" in text
    assert "unknown arg" not in text
    bare = _run(env, "run", "missing.md")
    bare_text = bare.stdout + bare.stderr
    assert bare.returncode != 0, bare_text
    assert "brief not found: missing.md" in bare_text
    assert "unknown arg" not in bare_text
    assert "unbound variable" not in bare_text


def test_a_missing_brief_is_reported_before_the_seat_lock(tmp_path):
    env = _base_env(tmp_path)
    env["A770B_SEAT_PROFILE"] = "gemma4-8b-e4b-q4km-vulkan"
    done = _run(env, "run", "/nonexistent/brief.md", "--profile", PROFILE)
    text = done.stdout + done.stderr
    assert done.returncode == 2, text
    assert "brief not found: /nonexistent/brief.md" in text
    assert "seat lock" not in text


def test_profiles_env_uses_the_exportable_name(tmp_path):
    sys.path.insert(0, str(ROOT / "harness"))
    import model_resolve
    env = _base_env(tmp_path)
    done = subprocess.run(
        [
            "python3", str(ROOT / "harness" / "profiles.py"), "env",
            "--file", str(ROOT / "config" / "registry" / "a770.display.json"),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    name = model_resolve.profile_env_name(PROFILE, "MODEL")
    assert done.returncode == 0, done.stderr
    assert name in done.stdout
    assert "A770B_QWEN35-9B" not in done.stdout


def test_an_empty_home_uses_the_passwd_home(tmp_path):
    scratch = tmp_path / "passwd-home"
    cfg = scratch / ".config" / "a770-builder"
    cfg.mkdir(parents=True)
    cfg.joinpath("builder.env").write_text(
        "A770B_PROFILES_FILE=/no/such/registry.json\n",
        encoding="utf-8",
    )
    bind = tmp_path / "bin"
    bind.mkdir()
    _script(
        bind / "getent",
        "#!/bin/bash\n"
        "if [ \"$1\" = passwd ]; then\n"
        f"  printf 'builder:x:%s:%s:builder:%s:/bin/bash\\n' \"$(id -u)\" \"$(id -g)\" \"{scratch}\"\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
    )
    env = os.environ.copy()
    env["HOME"] = ""
    env.pop("XDG_CONFIG_HOME", None)
    for name in list(env):
        if name.startswith("A770B_"):
            env.pop(name)
    env["PATH"] = f"{bind}:{env.get('PATH', '')}"
    env["A770B_PROJECT"] = str(ROOT)
    done = _run(env, "models")
    text = done.stdout + done.stderr
    assert "unbound variable" not in text
    assert "HOME is required" not in text
    assert "does not exist" in text


def test_an_unset_home_uses_the_passwd_home(tmp_path):
    scratch = tmp_path / "passwd-home"
    cfg = scratch / ".config" / "a770-builder"
    cfg.mkdir(parents=True)
    cfg.joinpath("builder.env").write_text(
        "A770B_PROFILES_FILE=/no/such/registry.json\n",
        encoding="utf-8",
    )
    bind = tmp_path / "bin"
    bind.mkdir()
    _script(
        bind / "getent",
        "#!/bin/bash\n"
        "if [ \"$1\" = passwd ]; then\n"
        f"  printf 'builder:x:%s:%s:builder:%s:/bin/bash\\n' \"$(id -u)\" \"$(id -g)\" \"{scratch}\"\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
    )
    env = os.environ.copy()
    env.pop("HOME", None)
    env.pop("XDG_CONFIG_HOME", None)
    for name in list(env):
        if name.startswith("A770B_"):
            env.pop(name)
    env["PATH"] = f"{bind}:{env.get('PATH', '')}"
    env["A770B_PROJECT"] = str(ROOT)
    done = _run(env, "models")
    text = done.stdout + done.stderr
    assert "unbound variable" not in text
    assert "HOME is required" not in text
    assert "does not exist" in text
    status = _run(env, "status")
    assert "unbound variable" not in status.stdout + status.stderr


def test_an_empty_passwd_home_says_home_is_required(tmp_path):
    bind = tmp_path / "bin"
    bind.mkdir()
    _script(
        bind / "getent",
        "#!/bin/bash\n"
        "if [ \"$1\" = passwd ]; then printf 'builder:x:1:1:builder::/bin/bash\\n'; exit 0; fi\n"
        "exit 1\n",
    )
    env = os.environ.copy()
    env.pop("HOME", None)
    env.pop("XDG_CONFIG_HOME", None)
    for name in list(env):
        if name.startswith("A770B_"):
            env.pop(name)
    env["PATH"] = f"{bind}:{env.get('PATH', '')}"
    env["A770B_PROJECT"] = str(ROOT)
    done = _run(env, "models")
    text = done.stdout + done.stderr
    assert done.returncode == 2, text
    assert "HOME is required" in text
    assert "unbound variable" not in text


def test_a_relative_xdg_config_home_is_ignored(tmp_path):
    env = _base_env(tmp_path)
    home = Path(env["HOME"])
    # The relative directory is ignored, so the account config is what remains.
    good = home / ".config" / "a770-builder"
    good.mkdir(parents=True)
    good.joinpath("builder.env").write_text(
        "\n".join((
            "A770B_CARD=a770",
            "A770B_CARD_MODE=display",
            "A770B_REFUSE=/nonexistent",
        )) + "\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    work.mkdir()
    poison = work / "relative-config" / "a770-builder"
    poison.mkdir(parents=True)
    poison.joinpath("builder.env").write_text(
        "\n".join(("A770B_CARD=b70", "A770B_CARD_MODE=display")) + "\n",
        encoding="utf-8",
    )
    env["XDG_CONFIG_HOME"] = "relative-config"
    env.pop("A770B_CARD", None)
    env.pop("A770B_CARD_MODE", None)
    status = _run(env, "status", cwd=work)
    text = status.stdout + status.stderr
    assert status.returncode == 0, text
    assert status.stderr.count("XDG_CONFIG_HOME is relative and is ignored") == 1
    assert "b70" not in text
    assert "a770" in status.stdout
    assert not (poison / "seat-profile").exists()
    used = _run(env, "use", PROFILE, cwd=work)
    used_text = used.stdout + used.stderr
    assert used.returncode == 0, used_text
    assert used.stderr.count("XDG_CONFIG_HOME is relative and is ignored") == 1
    seat = home / ".config" / "a770-builder" / "seat-profile"
    assert seat.read_text(encoding="utf-8").strip() == PROFILE
    assert not (poison / "seat-profile").exists()
