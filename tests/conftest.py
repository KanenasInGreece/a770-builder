"""Keep an ambient registry path out of the suite.

The transcription file outside this checkout is not a shipped registry. A shell
that points A770B_PROFILES_FILE at it must not make env.sh refuse the tests.
"""

import os
from pathlib import Path

import pytest


_SETUP_FORBIDDEN_TOOLS = (
    "sudo", "dnf", "apt", "apt-get", "yum", "pacman", "zypper", "apk", "rpm", "dpkg",
)
_SETUP_HIDDEN_TOOLS = (
    "bwrap", "socat", "uv", "uvx", "curl", "git", "flock", "timeout",
    "setpriv", "nvtop", "docker", "getent", "opencode",
) + _SETUP_FORBIDDEN_TOOLS


@pytest.fixture(scope="session")
def setup_system_bin(tmp_path_factory):
    """One per-session mirror of /usr/bin and /bin without tools stubbed or hidden by setup tests."""
    mirror = tmp_path_factory.mktemp("setup-system-bin")
    hidden = set(_SETUP_HIDDEN_TOOLS)
    for sysdir in ("/usr/bin", "/bin"):
        for entry in Path(sysdir).iterdir():
            if entry.name in hidden or os.path.lexists(mirror / entry.name):
                continue
            if entry.is_file() and os.access(entry, os.X_OK):
                (mirror / entry.name).symlink_to(entry)
    if not os.path.lexists(mirror / "python3"):
        (mirror / "python3").symlink_to("/usr/bin/python3")
    return mirror


@pytest.fixture(autouse=True)
def _isolate_xdg_config_home(monkeypatch, tmp_path):
    """Card tests and the loader must not read this machine's ~/.config."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-home"))


@pytest.fixture(autouse=True)
def _no_ambient_profiles_file(monkeypatch):
    # An empty export wins over ~/.config/a770-builder/builder.env. env.sh then
    # resolves the card's shipped registry. A test that names a file sets it itself.
    monkeypatch.setenv("A770B_PROFILES_FILE", "")
