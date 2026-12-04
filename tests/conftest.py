"""Keep an ambient registry path out of the suite.

The transcription file outside this checkout is not a shipped registry. A shell
that points A770B_PROFILES_FILE at it must not make env.sh refuse the tests.
"""

import pytest


@pytest.fixture(autouse=True)
def _isolate_xdg_config_home(monkeypatch, tmp_path):
    """Card tests and the loader must not read this machine's ~/.config."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-home"))


@pytest.fixture(autouse=True)
def _no_ambient_profiles_file(monkeypatch):
    # An empty export wins over ~/.config/a770-builder/builder.env. env.sh then
    # resolves the card's shipped registry. A test that names a file sets it itself.
    monkeypatch.setenv("A770B_PROFILES_FILE", "")
