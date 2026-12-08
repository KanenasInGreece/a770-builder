"""Tests for uninstall, the release-tag update line, and the non-builder card refusal.

Temporary HOME and data directories only. Nothing here runs setup or uninstall
against the machine's own data directory.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness"))
sys.path.insert(0, str(ROOT / "tests"))

import engine_build  # noqa: E402
import setup_apply  # noqa: E402
import strata_managed  # noqa: E402
import test_setup_apply as apply_tests  # noqa: E402
import uninstall  # noqa: E402


@pytest.fixture
def _bind_apply_bin(setup_system_bin: Path) -> None:
    apply_tests._SYSTEM_BIN = setup_system_bin


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    data = tmp_path / "data"
    project = tmp_path / "project"
    xdg = tmp_path / "xdg"
    for path in (home, data, project, xdg):
        path.mkdir()
    return {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg),
        "A770B_DATA": str(data),
        "A770B_PROJECT": str(project),
        "PATH": "/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _data(env: dict[str, str]) -> Path:
    return Path(env["A770B_DATA"])


def _home(env: dict[str, str]) -> Path:
    return Path(env["HOME"])


def _user_builder_env(env: dict[str, str], name: str = "builder.env") -> Path:
    path = Path(env["XDG_CONFIG_HOME"]) / "a770-builder" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _project(env: dict[str, str]) -> Path:
    return Path(env["A770B_PROJECT"])


def _empty() -> dict:
    return setup_apply._empty_manifest()


def _save(env: dict[str, str], doc: dict) -> None:
    path = _data(env) / "setup-manifest.json"
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def _load(env: dict[str, str]) -> dict:
    return json.loads((_data(env) / "setup-manifest.json").read_text(encoding="utf-8"))


def _file(env: dict[str, str], name: str, text: str, *, hashed: bool = True) -> tuple[dict, Path]:
    path = _data(env) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(path)]
    if hashed:
        doc["file_hashes"] = {str(path): _sha(path)}
    return doc, path


def _call(env: dict[str, str], args: list[str], monkeypatch: pytest.MonkeyPatch) -> tuple[int, str, str]:
    import io

    stdout = io.StringIO()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    code = uninstall.main(args, environ=dict(env))
    return code, stdout.getvalue(), stderr.getvalue()


def test_no_manifest_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0
    assert "nothing setup recorded" in out
    assert "Traceback" not in err
    assert not (_data(env) / "setup.flock").exists()


def test_bad_manifest_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    (_data(env) / "setup-manifest.json").write_text("{broken", encoding="utf-8")
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "setup-manifest.json" in err
    assert "Traceback" not in err


def test_symlink_manifest_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    real = _data(env) / "real.json"
    real.write_text("{}\n", encoding="utf-8")
    (_data(env) / "setup-manifest.json").symlink_to(real)
    code, _out, err = _call(env, [], monkeypatch)
    assert code == 2
    assert "Traceback" not in err


def test_unknown_arg_and_repeated_yes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    code, _out, err = _call(env, ["--no"], monkeypatch)
    assert code == 2
    assert "unknown arg" in err
    code, _out, err = _call(env, ["--yes", "--yes"], monkeypatch)
    assert code == 2
    assert "repeated --yes" in err


def test_dry_run_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    before = path.read_bytes()
    manifest_before = (_data(env) / "setup-manifest.json").read_bytes()
    code, out, _err = _call(env, [], monkeypatch)
    assert code == 2
    assert "would remove" in out
    assert str(path) in out
    assert "kept:" in out
    assert "nothing was removed" in out
    assert "images are not removed" in out
    assert path.read_bytes() == before
    assert (_data(env) / "setup-manifest.json").read_bytes() == manifest_before
    assert not (_data(env) / "setup.flock").exists()


def test_yes_removes_matching_file_and_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "removed" in out
    assert "Traceback" not in err
    assert not path.exists()
    assert not (_data(env) / "setup-manifest.json").exists()
    assert not (_data(env) / "setup.flock").exists()


def test_changed_file_is_kept_and_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n")
    path.write_text("made\n" + "MINE=1\n", encoding="utf-8")
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "its contents are not what setup alone wrote" in out
    assert str(path) in out
    assert path.read_text(encoding="utf-8").endswith("MINE=1\n")
    assert str(path) in _load(env)["files"]


def test_missing_hash_keeps_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n", hashed=False)
    _save(env, doc)
    code, out, _err = _call(env, ["--yes"], monkeypatch)
    assert code == 0
    assert "its contents are not what setup alone wrote" in out
    assert "you changed it after setup wrote it" not in out
    assert "sha256" not in out.lower()
    assert path.read_text(encoding="utf-8") == "made\n"
    assert "file_hashes" not in _load(env)


def test_old_manifest_without_hashes_loads(tmp_path: Path) -> None:
    path = tmp_path / "setup-manifest.json"
    path.write_text(json.dumps(setup_apply._empty_manifest()) + "\n", encoding="utf-8")
    doc = setup_apply.read_manifest(path)
    assert doc is not None
    assert "file_hashes" not in doc


def test_record_file_stores_hash_and_second_write_is_stable(tmp_path: Path) -> None:
    target = tmp_path / "made.txt"
    target.write_text("v\n", encoding="utf-8")
    manifest = tmp_path / "setup-manifest.json"
    store = setup_apply.ManifestStore(manifest, None)
    store.record_file(str(target))
    first = manifest.read_text(encoding="utf-8")
    assert store.doc["file_hashes"][str(target)] == _sha(target)
    store.record_file(str(target))
    store.note_written(str(target), _sha(target))
    assert manifest.read_text(encoding="utf-8") == first
    before = _sha(target)
    target.write_text("v2\n", encoding="utf-8")
    store.note_written(str(target), before)
    assert store.doc["file_hashes"][str(target)] == _sha(target)


def test_appended_lines_removed_only_when_they_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    path = _user_builder_env(env)
    path.write_text("KEEP=1\n" + "A770B_PROJECT='x'\n", encoding="utf-8")
    doc = _empty()
    doc["builder_env_keys"] = {str(path): ["A770B_PROJECT"]}
    doc["builder_env_lines"] = {str(path): ["A770B_PROJECT='x'"]}
    doc["backups"] = [{"path": str(_data(env) / "builder.env.bak"), "of": str(path)}]
    backup = _data(env) / "builder.env.bak"
    backup.write_text("KEEP=1\n", encoding="utf-8")
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert path.read_text(encoding="utf-8") == "KEEP=1\n"
    assert backup.read_text(encoding="utf-8") == "KEEP=1\n"
    assert "a backup is a copy from before setup changed that file" in out
    assert str(backup) in out
    saved = _load(env)
    assert "A770B_PROJECT" not in json.dumps(saved.get("builder_env_keys", {}))
    assert saved["backups"][0]["path"] == str(backup)


def test_changed_appended_line_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    path = _user_builder_env(env)
    path.write_text("KEEP=1\n" + "A770B_PROJECT='y'\n", encoding="utf-8")
    original = path.read_text(encoding="utf-8")
    doc = _empty()
    doc["builder_env_keys"] = {str(path): ["A770B_PROJECT"]}
    doc["builder_env_lines"] = {str(path): ["A770B_PROJECT='x'"]}
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert path.read_text(encoding="utf-8") == original
    assert "line no longer matches what setup wrote" in out
    assert "A770B_PROJECT" in out


def test_unrecorded_appended_line_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    path = _user_builder_env(env)
    path.write_text("KEEP=1\n" + "A770B_PROJECT='x'\n", encoding="utf-8")
    original = path.read_bytes()
    doc = _empty()
    doc["builder_env_keys"] = {str(path): ["A770B_PROJECT"]}
    _save(env, doc)
    code, out, _err = _call(env, ["--yes"], monkeypatch)
    assert code == 0
    assert path.read_bytes() == original
    assert "appended line was not recorded" in out


def _block(text: str, start: str) -> list[str]:
    rows: list[str] = []
    taking = False
    absent = " (already absent)"
    for line in text.splitlines():
        if line == start:
            taking = True
            continue
        if not taking:
            continue
        if not line.startswith("  "):
            break
        item = line.strip()
        if item == "(none)":
            continue
        if item.endswith(absent):
            item = item[: -len(absent)]
        rows.append(item)
    return rows


def test_parent_emptied_by_this_run_is_removed_and_the_plan_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    data = _data(env)
    seat = data / "seat-cache"
    uv = seat / "uv"
    uv.mkdir(parents=True)
    (uv / "wheel").write_text("wheel\n", encoding="utf-8")
    doc = _empty()
    doc["directories"] = [str(seat)]
    doc["uv_cache_dir"] = str(uv)
    _save(env, doc)
    code, plan, err = _call(env, [], monkeypatch)
    assert code == 2, err
    assert "directory is not empty" not in plan
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "directory is not empty" not in out
    assert not uv.exists()
    assert not seat.exists()
    assert str(seat) in _block(out, "removed:")
    assert str(uv) in _block(out, "removed:")
    assert _block(plan, "would remove:") == _block(out, "removed:")


def test_record_statement_matches_disk_and_nothing_created_is_left_unrecorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    data = _data(env)
    seat = data / "seat-cache"
    uv = seat / "uv"
    uv.mkdir(parents=True)
    (uv / "wheel").write_text("wheel\n", encoding="utf-8")
    doc = _empty()
    doc["directories"] = [str(seat)]
    doc["uv_cache_dir"] = str(uv)
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    manifest = data / "setup-manifest.json"
    claimed = f"The record file stays at {manifest}" in out
    assert claimed is manifest.is_file()
    if manifest.is_file():
        saved = _load(env)
        if seat.exists():
            assert str(seat) in saved["directories"]
        if uv.exists():
            assert saved.get("uv_cache_dir") == str(uv)
    else:
        assert not seat.exists()
        assert not uv.exists()


def test_a_dropped_hash_does_not_claim_the_user_changed_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No hash means setup has no record of the contents, including after a later setup."""
    env = _env(tmp_path)
    data = _data(env)
    changed = data / "changed.txt"
    other = data / "other.txt"
    changed.write_text("setup\n", encoding="utf-8")
    other.write_text("other\n", encoding="utf-8")
    store = setup_apply.ManifestStore(data / "setup-manifest.json", None)
    store.record_file(str(changed))
    store.record_file(str(other))
    changed.write_text("user\n", encoding="utf-8")
    store.note_written(str(changed), setup_apply.file_sha256(str(changed)))
    assert store.doc["file_hashes"] == {str(other): _sha(other)}

    code, first, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "you changed it after setup wrote it" not in first
    assert "its contents are not what setup alone wrote" in first
    assert not other.exists()
    assert changed.read_text(encoding="utf-8") == "user\n"
    saved = _load(env)
    assert saved.get("file_hashes") == {}
    assert str(changed) in saved["files"]

    code, second, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "you changed it after setup wrote it" not in second
    assert "its contents are not what setup alone wrote" in second

    fresh = data / "fresh.txt"
    fresh.write_text("fresh\n", encoding="utf-8")
    later = setup_apply.ManifestStore(data / "setup-manifest.json", _load(env))
    later.record_file(str(fresh))
    assert str(changed) not in later.doc["file_hashes"]
    code, third, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "you changed it after setup wrote it" not in third
    assert "its contents are not what setup alone wrote" in third
    assert not fresh.exists()
    assert changed.read_text(encoding="utf-8") == "user\n"
    assert _load(env).get("file_hashes") == {}


def test_edited_settings_file_is_explained_without_a_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    path = _user_builder_env(env)
    path.write_text("USER=1\n", encoding="utf-8")
    backup = _data(env) / "builder.env.bak"
    backup.write_text("setup\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(path)]
    doc["file_hashes"] = {}
    doc["backups"] = [{"path": str(backup), "of": str(path)}]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert path.read_text(encoding="utf-8") == "USER=1\n"
    assert "you changed it after setup wrote it" not in out
    assert "its contents are not what setup alone wrote" in out
    assert "a backup is a copy from before setup changed that file" in out
    assert "sha256" not in out.lower()
    assert "You may delete these by hand" not in out
    assert "A kept settings file holds your own settings." not in out
    assert f"  {path} (its contents are not what setup alone wrote)" in out
    assert f"  {backup} (a backup is a copy from before setup changed that file)" in out


def test_yes_is_headed_uninstalled_and_engines_are_named_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    doc, _path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    code, plan, _err = _call(env, [], monkeypatch)
    assert code == 2
    assert plan.startswith("uninstall plan\n")
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert out.startswith("uninstalled\n")
    assert "uninstall plan" not in out
    assert "engines (engines are not removed)" not in out
    assert "container images (images are not removed)" not in out
    assert "\n  engines are not removed\n" in out
    assert "\n  container images are not removed\n" in out


def test_directory_removed_only_when_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    empty = _data(env) / "empty-dir"
    full = _data(env) / "full-dir"
    empty.mkdir()
    full.mkdir()
    (full / "user.txt").write_text("mine\n", encoding="utf-8")
    doc = _empty()
    doc["directories"] = [str(empty), str(full)]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not empty.exists()
    assert (full / "user.txt").read_text(encoding="utf-8") == "mine\n"
    assert "directory is not empty" in out
    assert str(full) in _load(env)["directories"]
    assert str(empty) not in _load(env)["directories"]


def test_uv_cache_and_opencode_stay_when_setup_did_not_create_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    cache = _data(env) / "uv-cache"
    opencode = _data(env) / "opencode"
    cache.mkdir()
    (cache / "wheel").write_text("x", encoding="utf-8")
    opencode.mkdir()
    (opencode / "opencode").write_text("x", encoding="utf-8")
    doc, path = _file(env, "made.txt", "made\n")
    assert doc["uv_cache_dir"] is None
    assert doc["opencode_dir"] is None
    _save(env, doc)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not path.exists()
    assert (cache / "wheel").read_text(encoding="utf-8") == "x"
    assert (opencode / "opencode").read_text(encoding="utf-8") == "x"


def test_created_cache_inside_data_is_removed_with_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    cache = _data(env) / "uv-cache"
    cache.mkdir()
    (cache / "wheel").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret"
    secret.write_text("keep\n", encoding="utf-8")
    (cache / "link").symlink_to(secret)
    doc = _empty()
    doc["uv_cache_dir"] = str(cache)
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not cache.exists()
    assert secret.read_text(encoding="utf-8") == "keep\n"
    assert str(cache) in out


def test_link_removed_only_when_target_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    target = _data(env) / "target.txt"
    target.write_text("keep\n", encoding="utf-8")
    good = _data(env) / "good-link"
    bad = _data(env) / "bad-link"
    good.symlink_to(target.name)
    bad.symlink_to("elsewhere")
    doc = _empty()
    doc["links"] = [
        {"path": str(good), "target": target.name},
        {"path": str(bad), "target": "recorded"},
    ]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not good.exists()
    assert target.read_text(encoding="utf-8") == "keep\n"
    assert bad.is_symlink()
    assert "symlink target differs" in out


def test_recorded_file_that_is_now_a_symlink_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    target = _data(env) / "target.txt"
    target.write_text("keep\n", encoding="utf-8")
    recorded = _data(env) / "recorded"
    recorded.symlink_to(target.name)
    doc = _empty()
    doc["files"] = [str(recorded)]
    doc["file_hashes"] = {str(recorded): hashlib.sha256(b"keep\n").hexdigest()}
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert recorded.is_symlink()
    assert target.read_text(encoding="utf-8") == "keep\n"
    assert "not following a symlink" in out


def test_engines_and_images_are_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    marker = _data(env) / "engines" / "marker"
    marker.parent.mkdir()
    marker.write_text("weight\n", encoding="utf-8")
    doc, path = _file(env, "made.txt", "made\n")
    doc["engines"] = [{"recipe": "llama-vulkan", "build_id": "tested"}]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not path.exists()
    assert marker.read_text(encoding="utf-8") == "weight\n"
    assert "engines are not removed" in out
    assert "images are not removed" in out
    assert _load(env)["engines"] == [{"recipe": "llama-vulkan", "build_id": "tested"}]


def test_engine_list_still_knows_an_engine_setup_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Setup records the lock and its sidecars. Uninstall leaves them while an engine is recorded."""
    env = _env(tmp_path)
    data = _data(env)
    monkeypatch.setenv("A770B_PROJECT", str(ROOT))
    monkeypatch.setenv("A770B_DATA", str(data))
    lock = {
        "schema": 1,
        "recipes": {
            "strata": {
                "active_build": "v0.2.23",
                "builds": {
                    "v0.2.23": {
                        "channel": "tested",
                        "built_at": "2026-01-01T00:00:00Z",
                        "ca_refreshed": False,
                    }
                },
            }
        },
    }

    def child(argv: list[str], *, env: dict, cwd: str, json_mode: bool) -> subprocess.CompletedProcess[str]:
        (data / "engines.lock.json").write_text(json.dumps(lock) + "\n", encoding="utf-8")
        (data / "engines.lock.json.bak").write_text("{}\n", encoding="utf-8")
        (data / "engines.lock.flock").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(setup_apply, "_run_child", child)
    store = setup_apply.ManifestStore(data / "setup-manifest.json", None)
    parsed = _flag_parse()
    parsed["engines_preselected"] = True
    parsed["engines"] = ["strata"]
    setup_apply._step_engines(
        parsed, project=str(ROOT), data_dir=data, manifest=store, remaining=[],
    )
    assert store.doc["engines"] == [{"recipe": "strata", "build_id": "v0.2.23"}]
    sidecars = [
        data / "engines.lock.json",
        data / "engines.lock.json.bak",
        data / "engines.lock.flock",
    ]
    assert all(path.is_file() for path in sidecars)
    assert set(store.doc["files"]) >= {str(path.resolve()) for path in sidecars}

    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    for path in sidecars:
        stored = os.path.realpath(path)
        assert os.path.isfile(stored)
        assert f"{stored} (engines are not removed)" in out
    assert _load(env)["engines"] == [{"recipe": "strata", "build_id": "v0.2.23"}]

    listing = io.StringIO()
    monkeypatch.setattr(sys, "stdout", listing)
    monkeypatch.setenv("A770B_DATA", str(data))
    monkeypatch.setenv("A770B_PROJECT", str(ROOT))
    assert engine_build.main(["list"]) == 0
    text = listing.getvalue()
    assert "strata" in text
    assert "active=v0.2.23" in text


def test_refuses_path_under_a_model_directory_that_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    models = _data(env) / "weights"
    inside = models / "model.bin"
    inside.parent.mkdir()
    inside.write_text("weights\n", encoding="utf-8")
    outside = _data(env) / "safe.txt"
    outside.write_text("safe\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(inside), str(outside)]
    doc["file_hashes"] = {str(inside): _sha(inside), str(outside): _sha(outside)}
    _save(env, doc)
    env["A770B_MODELS"] = str(models)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "overlaps a model directory" in err
    assert inside.read_text(encoding="utf-8") == "weights\n"
    assert outside.read_text(encoding="utf-8") == "safe\n"


def test_absent_model_directory_inside_a_recorded_parent_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    parent = _data(env) / "parent"
    parent.mkdir()
    outside = _data(env) / "safe.txt"
    outside.write_text("safe\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(outside)]
    doc["file_hashes"] = {str(outside): _sha(outside)}
    doc["directories"] = [str(parent)]
    _save(env, doc)
    env["A770B_MODELS"] = str(parent / "weights")
    assert not (parent / "weights").exists()
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "overlaps a model directory" not in err
    assert not parent.exists()
    assert not outside.exists()


def test_refuses_relative_home_root_and_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    safe = _data(env) / "safe.txt"
    safe.write_text("safe\n", encoding="utf-8")

    def manifest(extra_files: list[str] | None = None, directories: list[str] | None = None) -> None:
        doc = _empty()
        doc["files"] = [str(safe), *(extra_files or [])]
        doc["file_hashes"] = {str(safe): _sha(safe)}
        for item in extra_files or []:
            doc["file_hashes"][item] = "a" * 64
        doc["directories"] = directories or []
        _save(env, doc)

    manifest(extra_files=["rel/file"])
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "not an absolute path" in err
    assert safe.read_text(encoding="utf-8") == "safe\n"

    manifest(directories=[env["HOME"]])
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "home directory" in err
    assert safe.read_text(encoding="utf-8") == "safe\n"

    manifest(directories=["/"])
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "root directory" in err
    assert safe.read_text(encoding="utf-8") == "safe\n"

    manifest(directories=[env["A770B_PROJECT"]])
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "project directory" in err
    assert safe.read_text(encoding="utf-8") == "safe\n"


def test_refuses_symlink_ancestor_and_leaves_the_outside_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret"
    secret.write_text("keep\n", encoding="utf-8")
    link = _data(env) / "via"
    link.symlink_to(outside)
    safe = _data(env) / "safe.txt"
    safe.write_text("safe\n", encoding="utf-8")
    recorded = link / "secret"
    doc = _empty()
    doc["files"] = [str(recorded), str(safe)]
    doc["file_hashes"] = {str(recorded): _sha(secret), str(safe): _sha(safe)}
    _save(env, doc)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "not following a symlink" in err
    assert secret.read_text(encoding="utf-8") == "keep\n"
    assert safe.read_text(encoding="utf-8") == "safe\n"


def test_refuses_while_a_server_is_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    logs = _data(env) / "logs"
    logs.mkdir()
    identity = strata_managed.process_identity(os.getpid())
    state = {
        "pid": os.getpid(),
        "start": identity,
        "server_pid": os.getpid(),
        "server_start": None,
        "run": str(tmp_path / "run"),
    }
    (logs / "strata-instance.json").write_text(json.dumps(state), encoding="utf-8")
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "a server of this seat is running" in err
    assert "local-build.sh stop" in err
    assert "then run uninstall again" in err
    assert path.read_text(encoding="utf-8") == "made\n"


def test_refuses_while_a_run_holds_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    logs = _data(env) / "logs"
    logs.mkdir()
    lock = logs / "local-build.lock"
    fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        code, _out, err = _call(env, ["--yes"], monkeypatch)
        assert code == 2
        assert "a run holds the lock" in err
        assert "local-build.sh stop-run" in err
        assert "then run uninstall again" in err
        assert path.read_text(encoding="utf-8") == "made\n"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    probe = os.open(str(lock), os.O_RDWR)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(probe, fcntl.LOCK_UN)
    finally:
        os.close(probe)


def test_partial_removal_updates_the_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    first = _data(env) / "one.txt"
    second = _data(env) / "two.txt"
    first.write_text("one\n", encoding="utf-8")
    second.write_text("two\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(first), str(second)]
    doc["file_hashes"] = {str(first): _sha(first), str(second): _sha(second)}
    _save(env, doc)
    real = os.unlink

    def boom(path: str, *args: object, **kwargs: object) -> None:
        if str(path) == str(second):
            raise OSError("disk")
        real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", boom)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 1
    assert "Traceback" not in err
    assert not first.exists()
    assert second.read_text(encoding="utf-8") == "two\n"
    assert str(first) not in _load(env)["files"]
    assert str(second) in _load(env)["files"]


def test_interrupt_exits_130_without_a_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    real = os.unlink

    def boom(target: str, *args: object, **kwargs: object) -> None:
        if str(target) == str(path):
            raise KeyboardInterrupt
        real(target, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", boom)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 130
    assert "Traceback" not in err
    assert path.read_text(encoding="utf-8") == "made\n"


def test_interrupted_run_can_be_repeated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    first = _data(env) / "one.txt"
    second = _data(env) / "two.txt"
    first.write_text("one\n", encoding="utf-8")
    second.write_text("two\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(first), str(second)]
    doc["file_hashes"] = {str(first): _sha(first), str(second): _sha(second)}
    _save(env, doc)
    real = os.unlink
    state = {"n": 0}

    def boom(target: str, *args: object, **kwargs: object) -> None:
        if Path(str(target)).name in ("one.txt", "two.txt"):
            state["n"] += 1
            if state["n"] >= 2:
                raise KeyboardInterrupt
        real(target, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", boom)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 130
    assert "Traceback" not in err
    assert not first.exists()
    assert second.is_file()
    monkeypatch.setattr(os, "unlink", real)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not second.exists()
    assert not (_data(env) / "setup-manifest.json").exists()


def test_kept_file_stays_recorded_and_matching_lock_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    kept = _data(env) / "kept.txt"
    kept.write_text("original\n", encoding="utf-8")
    original_hash = _sha(kept)
    kept.write_text("edited\n", encoding="utf-8")
    flock = _data(env) / "setup.flock"
    flock.write_text("lock\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(kept), str(flock)]
    doc["file_hashes"] = {str(kept): original_hash, str(flock): _sha(flock)}
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert kept.read_text(encoding="utf-8") == "edited\n"
    assert not flock.exists()
    saved = _load(env)
    assert str(kept) in saved["files"]
    assert str(flock) not in saved["files"]
    assert "its contents are not what setup alone wrote" in out


def test_relative_data_dir_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    env["A770B_DATA"] = "relative/data"
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "absolute" in err


def test_check_update_lines(tmp_path: Path) -> None:
    script = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
    stub = tmp_path / "bin"
    stub.mkdir()
    curl = stub / "curl"
    curl.write_text("#!/bin/sh\nprintf '%s\\n' 9.9.9\n", encoding="utf-8")
    curl.chmod(0o755)
    base = {
        "HOME": str(tmp_path / "home"),
        "PATH": os.pathsep.join((str(stub), "/usr/bin", "/bin")),
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    (tmp_path / "home").mkdir()

    def checkout(detached: bool, git: bool) -> subprocess.CompletedProcess[str]:
        repo = tmp_path / ("detached" if detached else "branch" if git else "plain")
        repo.mkdir()
        (repo / "VERSION").write_text("0.0.0\n", encoding="utf-8")
        env = dict(base)
        env["A770B_PROJECT"] = str(repo)
        if git:
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, env=env, check=True, capture_output=True)
            subprocess.run(["git", "add", "VERSION"], cwd=repo, env=env, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, env=env, check=True, capture_output=True)
            if detached:
                subprocess.run(["git", "tag", "v0.0.0"], cwd=repo, env=env, check=True, capture_output=True)
                subprocess.run(["git", "checkout", "--detach", "v0.0.0"], cwd=repo, env=env, check=True, capture_output=True)
        return subprocess.run(
            ["bash", str(script), "check-update"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def names_copy(proc: subprocess.CompletedProcess[str], repo: Path) -> None:
        assert proc.stdout.index("copy skills/local-build by hand") < proc.stdout.index("npx")
        assert f"{repo}/skills/local-build" in proc.stdout
        assert "<agent-skill-directory>/local-build" in proc.stdout

    branch = checkout(False, True)
    assert branch.returncode == 1, branch.stderr
    assert "fetch --tags" not in branch.stdout
    assert "git -C" in branch.stdout and "pull" in branch.stdout
    names_copy(branch, tmp_path / "branch")

    detached = checkout(True, True)
    assert detached.returncode == 1, detached.stderr
    assert "fetch --tags" in detached.stdout
    assert "checkout v9.9.9" in detached.stdout
    assert "pull" not in detached.stdout
    names_copy(detached, tmp_path / "detached")

    plain = checkout(False, False)
    assert plain.returncode == 1, plain.stderr
    assert "git -C" not in plain.stdout
    assert "pull" not in plain.stdout
    assert "fetch --tags" not in plain.stdout
    assert f"{tmp_path / 'plain'}/skills/local-build" not in plain.stdout
    assert "npx skills add" in plain.stdout

    missing = tmp_path / "missing-project"
    env = dict(base)
    env["A770B_PROJECT"] = str(missing)
    gone = subprocess.run(
        ["bash", str(script), "check-update"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert gone.returncode == 1, gone.stderr
    assert "git -C" not in gone.stdout
    assert f"{missing}/skills/local-build" not in gone.stdout
    assert "npx skills add" in gone.stdout


def test_kept_list_names_a_changed_file_and_a_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The kept list is the whole explanation. A shared parent is not named."""
    env = _env(tmp_path)
    config = Path(env["XDG_CONFIG_HOME"])
    (config / "other-program").mkdir()
    (config / "other-program" / "cfg").write_text("used\n", encoding="utf-8")
    own = config / "a770-builder"
    own.mkdir()
    preexisting = own / "builder.env"
    preexisting.write_text("KEEP=1\n" + "A770B_PROJECT='x'\n", encoding="utf-8")
    created = _data(env) / "made.txt"
    created.write_text("setup\n", encoding="utf-8")
    digest = _sha(created)
    created.write_text("user\n", encoding="utf-8")
    backup = _data(env) / "builder.env.bak"
    backup.write_text("KEEP=1\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(created)]
    doc["file_hashes"] = {str(created): digest}
    doc["directories"] = [str(config), str(own)]
    doc["builder_env_keys"] = {str(preexisting): ["A770B_PROJECT"]}
    doc["builder_env_lines"] = {str(preexisting): ["A770B_PROJECT='x'"]}
    doc["backups"] = [{"path": str(backup), "of": str(preexisting)}]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert (config / "other-program" / "cfg").read_text(encoding="utf-8") == "used\n"
    assert preexisting.read_text(encoding="utf-8") == "KEEP=1\n"
    assert "You may delete these by hand" not in out
    assert f"  {config} (" not in out
    assert f"  {created} (its contents are not what setup alone wrote)" in out
    assert f"  {backup} (a backup is a copy from before setup changed that file)" in out
    saved = _load(env)
    assert str(config) not in saved["directories"]
    assert str(own) in saved["directories"]


def test_opencode_folders_under_the_builder_folder_stay_in_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    share = tmp_path / "share"
    env["XDG_DATA_HOME"] = str(share)
    root = share / "a770-builder"
    parent = root / "opencode"
    dest = parent / "1.19.6"
    dest.mkdir(parents=True)
    (dest / "opencode").write_text("bin\n", encoding="utf-8")
    store = setup_apply.ManifestStore(_data(env) / "setup-manifest.json", None)
    store.record_dirs([str(root), str(parent)])
    store.record_opencode_dir(str(dest))
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert dest.is_dir()
    assert (dest / "opencode").read_text(encoding="utf-8") == "bin\n"
    assert "nothing to do" not in out
    assert "The record file stays" in out
    saved = _load(env)
    assert str(root) in saved["directories"]
    assert str(parent) in saved["directories"]
    assert saved.get("opencode_dir") == str(dest)


def test_nonempty_shared_parent_does_not_keep_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    share = tmp_path / "share"
    share.mkdir()
    (share / "other").write_text("used\n", encoding="utf-8")
    doc = _empty()
    doc["directories"] = [str(share)]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert share.is_dir()
    assert (share / "other").read_text(encoding="utf-8") == "used\n"
    assert f"  {share} (" not in out
    assert "You may delete these by hand" not in out
    assert "directory is not empty" not in out
    assert "The record file stays" not in out
    assert "nothing to do" not in out
    assert "Nothing setup created is left, except what the lines above name." in out
    assert not (_data(env) / "setup-manifest.json").exists()


def test_a_missing_file_is_dropped_with_or_without_a_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    plain = _data(env) / "plain.txt"
    hashed = _data(env) / "hashed.txt"
    doc = _empty()
    doc["files"] = [str(plain), str(hashed)]
    doc["file_hashes"] = {str(hashed): "ab" * 32}
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "you changed it after setup wrote it" not in out
    assert "older record" not in out
    assert str(plain) not in _block(out, "removed:")
    assert str(hashed) not in _block(out, "removed:")
    assert not (_data(env) / "setup-manifest.json").exists()


def test_a_file_with_no_hash_is_not_called_changed_when_another_file_has_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    old = _data(env) / "old.txt"
    new = _data(env) / "new.txt"
    old.write_text("old\n", encoding="utf-8")
    new.write_text("new\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(old), str(new)]
    doc["file_hashes"] = {str(new): _sha(new)}
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "you changed it after setup wrote it" not in out
    assert "its contents are not what setup alone wrote" in out
    assert old.read_text(encoding="utf-8") == "old\n"
    assert not new.exists()
    assert str(old) in _load(env)["files"]
    assert str(new) not in _load(env)["files"]


def test_symlinked_config_records_builder_env_as_one_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    xdg = Path(env["XDG_CONFIG_HOME"])
    xdg.rmdir()
    real = tmp_path / "dotfiles"
    (real / "a770-builder").mkdir(parents=True)
    xdg.symlink_to(real, target_is_directory=True)
    logical = xdg / "a770-builder" / "builder.env"
    logical.write_text("# header\n" + "A770B_CARD='a770'\n", encoding="utf-8")
    target = Path(os.path.realpath(logical))
    assert str(logical) != str(target)
    store = setup_apply.ManifestStore(_data(env) / "setup-manifest.json", None)
    store.record_file(str(logical))
    prior = setup_apply.file_sha256(str(target))
    added = "A770B_REFUSE='/live'"
    target.write_text(target.read_text(encoding="utf-8") + added + "\n", encoding="utf-8")
    if str(target) not in store.doc["files"]:
        store.record_builder_env_keys(str(target), ["A770B_REFUSE"], [added])
    else:
        store.note_written(str(target), prior)
    assert store.doc["files"] == [str(target)]
    assert store.doc["builder_env_keys"] == {}
    assert store.doc["file_hashes"][str(target)] == _sha(target)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "its contents are not what setup alone wrote" not in out
    assert "you changed it after setup wrote it" not in out
    assert not target.exists()


def test_running_container_is_seen_through_local_build(tmp_path: Path) -> None:
    script = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    stub = tmp_path / "bin"
    stub.mkdir()
    docker = stub / "docker"
    docker.write_text("#!/bin/sh\nprintf '%s\\n' abcdef\nexit 0\n", encoding="utf-8")
    docker.chmod(0o755)
    env["PATH"] = os.pathsep.join((str(stub), "/usr/bin", "/bin"))
    env["A770B_PROJECT"] = str(ROOT)
    proc = subprocess.run(
        ["bash", str(script), "uninstall", "--yes"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2, proc.stderr
    assert "a container of this seat is running" in proc.stderr
    assert path.read_text(encoding="utf-8") == "made\n"
    assert (_data(env) / "setup-manifest.json").is_file()
    assert "containers could not be checked" not in proc.stdout


def test_docker_that_cannot_be_checked_does_not_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing program, an empty docker command, or a docker that cannot be reached continues."""
    def once(name: str, docker: str) -> None:
        root = tmp_path / name
        root.mkdir()
        env = _env(root)
        doc, path = _file(env, "made.txt", "made\n")
        _save(env, doc)
        env["A770B_DOCKER"] = docker
        env["A770B_COMPOSE_PROJECT"] = "a770-builder"
        code, out, err = _call(env, ["--yes"], monkeypatch)
        assert code == 0, err
        assert "containers could not be checked" in out
        assert out.count("containers could not be checked") == 1
        assert "a container of this seat is running" not in err
        assert not path.exists()

    once("missing", str(tmp_path / "missing-docker"))
    once("empty", "")
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    once("unreachable", str(stub))


def test_uv_cache_permission_error_names_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    cache = _data(env) / "uv-cache"
    cache.mkdir()
    (cache / "wheel").write_text("x", encoding="utf-8")
    doc = _empty()
    doc["uv_cache_dir"] = str(cache)
    doc["directories"] = [str(cache)]
    _save(env, doc)
    cache.chmod(0)
    try:
        code, _out, err = _call(env, ["--yes"], monkeypatch)
    finally:
        cache.chmod(0o755)
    assert code == 1
    assert "symlink" not in err.lower()
    assert "Permission denied" in err
    assert "Fix the permissions, then run uninstall again." in err
    assert cache.is_dir()
    assert (cache / "wheel").read_text(encoding="utf-8") == "x"


def test_usage_lists_uninstall() -> None:
    text = (ROOT / "skills" / "local-build" / "scripts" / "local-build.sh").read_text(encoding="utf-8")
    assert "uninstall [--yes]" in text


def test_apply_refuses_non_builder_card_before_write(
    tmp_path: Path, _bind_apply_bin: None,
) -> None:
    layout = apply_tests._make_layout(tmp_path)
    roots = apply_tests._roots(layout)
    before = apply_tests._snapshot(roots)
    result = apply_tests._run_setup(
        layout,
        ["--apply", "--yes", "--engines", "llama-vulkan"],
        extra_env={"A770B_CARD": "b580"},
    )
    assert result.returncode == 2, result.stderr
    assert "has role 'encoder'" in result.stderr
    assert "must be a card with role 'builder'" in result.stderr
    assert "Traceback" not in result.stderr
    assert apply_tests._snapshot(roots) == before
    assert not (layout["proj"] / "compose" / "a770-vulkan.env").exists()


def test_plan_names_the_non_builder_gap_and_a_role_override_clears_it(
    tmp_path: Path, _bind_apply_bin: None,
) -> None:
    layout = apply_tests._make_layout(tmp_path)
    named = apply_tests._run_setup(layout, [], extra_env={"A770B_CARD": "b580"})
    assert named.returncode == 0, named.stderr
    assert "has role 'encoder'" in named.stdout
    overridden = apply_tests._run_setup(
        layout,
        [],
        extra_env={"A770B_CARD": "b580", "A770B_CARD_ROLE": "builder"},
    )
    assert overridden.returncode == 0, overridden.stderr
    assert "has role" not in overridden.stdout


def _flag_parse() -> dict:
    return {
        "models_flag": False,
        "store_flag": False,
        "download_flag": False,
        "refuse_flag": False,
        "seat_flag": False,
        "models": [],
        "engines_preselected": False,
        "engines": [],
        "json": False,
    }


def test_note_written_drops_a_hash_when_the_user_edited(tmp_path: Path) -> None:
    target = tmp_path / "made.txt"
    target.write_text("v\n", encoding="utf-8")
    store = setup_apply.ManifestStore(tmp_path / "setup-manifest.json", None)
    store.record_file(str(target))
    target.write_text("user\n", encoding="utf-8")
    store.note_written(str(target), _sha(target))
    assert store.doc["file_hashes"] == {}


def test_note_written_never_adds_a_hash_that_was_not_recorded(tmp_path: Path) -> None:
    target = tmp_path / "made.txt"
    target.write_text("v\n", encoding="utf-8")
    store = setup_apply.ManifestStore(tmp_path / "setup-manifest.json", None)
    store.doc["files"].append(str(target))
    store.note_written(str(target), _sha(target))
    assert "file_hashes" not in store.doc
    store.doc["file_hashes"] = {}
    store.note_written(str(target), _sha(target))
    assert store.doc["file_hashes"] == {}


def test_builder_env_rewrite_drops_hash_after_a_user_edit(
    tmp_path: Path, _bind_apply_bin: None,
) -> None:
    layout = apply_tests._make_layout(tmp_path)
    first = apply_tests._run_setup(layout, ["--apply", "--yes"])
    assert first.returncode == 0, first.stderr
    user_env = layout["xdg"] / "a770-builder" / "builder.env"
    manifest_path = layout["data"] / "setup-manifest.json"
    recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert recorded["file_hashes"][str(user_env)] == _sha(user_env)

    user_env.write_text("USER=1\n", encoding="utf-8")
    second = apply_tests._run_setup(layout, ["--apply", "--yes"])
    assert second.returncode == 0, second.stderr
    rewritten = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert str(user_env) not in rewritten.get("file_hashes", {})
    text = user_env.read_text(encoding="utf-8")
    assert text.startswith("USER=1\n")
    assert "A770B_PROJECT=" in text


def test_vllm_by_path_rewrite_drops_hash_after_a_user_edit(tmp_path: Path) -> None:
    env_file = tmp_path / "vllm.env"
    env_file.write_text("OTHER=1\n", encoding="utf-8")
    store = setup_apply.ManifestStore(tmp_path / "setup-manifest.json", None)
    store.record_file(str(env_file))
    env_file.write_text("OTHER=1\nUSER=1\n", encoding="utf-8")
    setup_apply._update_vllm_by_path_line(
        env_file, tmp_path / "dri", manifest=store, take_backup=False,
    )
    assert str(env_file) not in store.doc.get("file_hashes", {})


def _engine_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, user_edit: bool) -> tuple:
    data = tmp_path / "data"
    project = tmp_path / "project"
    data.mkdir()
    project.mkdir()
    sidecar = data / "engines.lock.json"
    sidecar.write_text("one\n", encoding="utf-8")
    store = setup_apply.ManifestStore(data / "setup-manifest.json", None)
    store.record_file(str(sidecar))
    if user_edit:
        sidecar.write_text("user\n", encoding="utf-8")

    def child(argv: list[str], *, env: dict, cwd: str, json_mode: bool) -> subprocess.CompletedProcess[str]:
        sidecar.write_text("two\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(setup_apply.setup_plan, "_catalog_recipes", lambda: ({"llama-vulkan": {}}, None))
    monkeypatch.setattr(setup_apply.engine_state, "read_lock", lambda *_a, **_k: {})
    monkeypatch.setattr(setup_apply, "_run_child", child)
    parsed = _flag_parse()
    parsed["engines_preselected"] = True
    parsed["engines"] = ["llama-vulkan"]
    setup_apply._step_engines(
        parsed, project=str(project), data_dir=data, manifest=store, remaining=[],
    )
    return store, sidecar


def test_engine_sidecar_rewrite_drops_hash_after_a_user_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, sidecar = _engine_step(tmp_path, monkeypatch, user_edit=True)
    assert str(sidecar) not in store.doc.get("file_hashes", {})
    assert sidecar.read_text(encoding="utf-8") == "two\n"


def test_engine_sidecar_hash_tracks_a_rewrite_the_user_did_not_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, sidecar = _engine_step(tmp_path, monkeypatch, user_edit=False)
    assert store.doc["file_hashes"][str(sidecar)] == _sha(sidecar)
    assert sidecar.read_text(encoding="utf-8") == "two\n"


def _file_under_default_models(env: dict[str, str]) -> Path:
    data = _home(env) / "LLM" / "tested" / "seat-data"
    data.mkdir(parents=True)
    env["A770B_DATA"] = str(data)
    doc, path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    return path


def test_unset_models_leaves_a_data_directory_inside_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    path = _file_under_default_models(env)
    outside = _user_builder_env(env)
    outside.write_text("A=1\n", encoding="utf-8")
    doc = _load(env)
    doc["files"].append(str(outside))
    doc["file_hashes"][str(outside)] = _sha(outside)
    _save(env, doc)
    assert "A770B_MODELS" not in env
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "overlaps a model directory" not in err
    assert "uninstall will not remove files there. This path stays." in out
    assert str(path) in out
    assert path.read_text(encoding="utf-8") == "made\n"
    assert not outside.exists()
    assert str(path) in _load(env)["files"]


def test_empty_models_leaves_a_data_directory_inside_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    env["A770B_MODELS"] = ""
    path = _file_under_default_models(env)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "overlaps a model directory" not in err
    assert "uninstall will not remove files there. This path stays." in out
    assert path.read_text(encoding="utf-8") == "made\n"


def test_setup_data_under_default_models_leaves_the_model_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _bind_apply_bin: None,
) -> None:
    """HOME is new and the data directory is $HOME/LLM/tested/data.

    Setup records $HOME/LLM, $HOME/LLM/tested, and the data directory.
    Uninstall removes the config it wrote outside that tree and leaves every
    other path under $HOME/LLM in place. The setup manifest stays, rewritten
    so it no longer lists that config.
    """
    layout = apply_tests._make_layout(tmp_path, create_data_dir=False)
    home = layout["home"]
    models = home / "LLM" / "tested"
    data = models / "data"
    assert not (home / "LLM").exists()
    result = apply_tests._run_setup(
        layout, ["--apply", "--yes"], extra_env={"A770B_DATA": str(data)},
    )
    assert result.returncode == 0, result.stderr
    manifest_path = data / "setup-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert str(home / "LLM") in manifest["directories"]
    assert str(models) in manifest["directories"]
    assert str(data) in manifest["directories"]
    config = layout["xdg"] / "a770-builder" / "builder.env"
    assert config.is_file()
    manifest_rel = str(manifest_path.relative_to(home / "LLM"))
    before = _tree_snapshot(home / "LLM")
    del before[manifest_rel]

    env = dict(layout["env"])
    env["A770B_DATA"] = str(data)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "overlaps a model directory" not in err
    assert "Move the recorded path" not in err
    after = _tree_snapshot(home / "LLM")
    del after[manifest_rel]
    assert after == before
    assert manifest_path.is_file()
    assert str(config) not in manifest_path.read_text(encoding="utf-8")
    assert not config.exists()


def _tree_snapshot(root: Path) -> dict[str, bytes | None]:
    found: dict[str, bytes | None] = {"": None}
    for path in root.rglob("*"):
        rel = str(path.relative_to(root))
        if path.is_symlink() or not path.is_file():
            found[rel] = None
        else:
            found[rel] = path.read_bytes()
    return found


def test_configured_models_still_leaves_the_default_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    custom = tmp_path / "custom-models"
    custom.mkdir()
    env["A770B_MODELS"] = str(custom)
    path = _file_under_default_models(env)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "overlaps a model directory" not in err
    assert "uninstall will not remove files there. This path stays." in out
    assert path.read_text(encoding="utf-8") == "made\n"


def test_symlink_above_a_write_root_does_not_block_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    real = tmp_path / "real"
    (real / "data").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    env["A770B_DATA"] = str(link / "data")
    doc, path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not path.exists()


def test_symlinked_config_home_does_not_block_line_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    xdg = Path(env["XDG_CONFIG_HOME"])
    xdg.rmdir()
    dotfiles = tmp_path / "dotfiles"
    (dotfiles / "a770-builder").mkdir(parents=True)
    xdg.symlink_to(dotfiles, target_is_directory=True)
    path = xdg / "a770-builder" / "builder.env"
    path.write_text("KEEP=1\n" + "A770B_PROJECT='x'\n", encoding="utf-8")
    doc = _empty()
    doc["builder_env_keys"] = {str(path): ["A770B_PROJECT"]}
    doc["builder_env_lines"] = {str(path): ["A770B_PROJECT='x'"]}
    _save(env, doc)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert path.read_text(encoding="utf-8") == "KEEP=1\n"


def test_symlinked_config_directory_is_kept_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    xdg = Path(env["XDG_CONFIG_HOME"])
    real = tmp_path / "real-config"
    real.mkdir()
    config = xdg / "a770-builder"
    config.symlink_to(real, target_is_directory=True)
    recorded = config / "builder.env"
    recorded.write_text("A=1\n", encoding="utf-8")
    doc, safe = _file(env, "safe.txt", "safe\n")
    doc["files"].append(str(recorded))
    doc["file_hashes"][str(recorded)] = _sha(recorded)
    doc["directories"] = [str(config)]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "refusing" not in err
    assert not safe.exists()
    assert config.is_symlink()
    assert recorded.read_text(encoding="utf-8") == "A=1\n"
    assert f"{config} (not following a symlink)" in out
    assert f"{recorded} (not following a symlink)" in out
    saved = _load(env)
    assert str(config) in saved["directories"]
    assert str(recorded) in saved["files"]


def test_recorded_path_outside_write_roots_is_kept_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    doc, safe = _file(env, "safe.txt", "safe\n")
    outside = tmp_path / "elsewhere" / "notes.txt"
    outside.parent.mkdir()
    outside.write_text("mine\n", encoding="utf-8")
    doc["files"].append(str(outside))
    doc["file_hashes"][str(outside)] = _sha(outside)
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert outside.read_text(encoding="utf-8") == "mine\n"
    assert "outside the directories uninstall may remove" in out
    assert str(outside) in out
    assert not safe.exists()


def test_line_removal_requires_a_builder_env_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    notes = _data(env) / "notes.env"
    notes.write_text("KEEP=1\n" + "A770B_PROJECT='x'\n", encoding="utf-8")
    doc, safe = _file(env, "safe.txt", "safe\n")
    doc["builder_env_keys"] = {str(notes): ["A770B_PROJECT"]}
    doc["builder_env_lines"] = {str(notes): ["A770B_PROJECT='x'"]}
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert notes.read_text(encoding="utf-8") == "KEEP=1\n" + "A770B_PROJECT='x'\n"
    assert "not a builder env file" in out
    assert not safe.exists()


def test_builder_env_outside_the_config_directory_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    path = tmp_path / "builder.env"
    path.write_text("KEEP=1\n" + "A770B_PROJECT='x'\n", encoding="utf-8")
    doc, safe = _file(env, "safe.txt", "safe\n")
    doc["builder_env_keys"] = {str(path): ["A770B_PROJECT"]}
    doc["builder_env_lines"] = {str(path): ["A770B_PROJECT='x'"]}
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "A770B_PROJECT='x'" in path.read_text(encoding="utf-8")
    assert "outside the directories uninstall may remove" in out
    assert not safe.exists()


def test_mode_file_in_the_config_directory_loses_a_matching_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    path = _user_builder_env(env, "builder.inference.env")
    path.write_text("KEEP=1\n" + "A770B_PROJECT='x'\n", encoding="utf-8")
    doc = _empty()
    doc["builder_env_keys"] = {str(path): ["A770B_PROJECT"]}
    doc["builder_env_lines"] = {str(path): ["A770B_PROJECT='x'"]}
    _save(env, doc)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert path.read_text(encoding="utf-8") == "KEEP=1\n"


def test_project_config_mode_file_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    path = _project(env) / "config" / "builder.inference.env"
    path.parent.mkdir(parents=True)
    path.write_text("KEEP=1\n" + "A770B_PROJECT='x'\n", encoding="utf-8")
    doc, safe = _file(env, "safe.txt", "safe\n")
    doc["builder_env_keys"] = {str(path): ["A770B_PROJECT"]}
    doc["builder_env_lines"] = {str(path): ["A770B_PROJECT='x'"]}
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "A770B_PROJECT='x'" in path.read_text(encoding="utf-8")
    assert "outside the directories uninstall may remove" in out
    assert not safe.exists()


def test_compose_file_with_a_matching_hash_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    dest = _project(env) / "compose" / "vllm.env"
    dest.parent.mkdir(parents=True)
    dest.write_text("A=1\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(dest)]
    doc["file_hashes"] = {str(dest): _sha(dest)}
    _save(env, doc)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not dest.exists()


def test_opencode_inside_data_is_removed_with_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    dest = _data(env) / "opencode"
    dest.mkdir()
    (dest / "opencode").write_text("bin\n", encoding="utf-8")
    doc = _empty()
    doc["opencode_dir"] = str(dest)
    _save(env, doc)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not dest.exists()


def test_cache_outside_the_data_directory_is_kept_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    cache = tmp_path / "uv-cache"
    opencode = tmp_path / "opencode"
    cache.mkdir()
    opencode.mkdir()
    doc = _empty()
    doc["uv_cache_dir"] = str(cache)
    doc["opencode_dir"] = str(opencode)
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert cache.is_dir()
    assert opencode.is_dir()
    assert "outside the data directory" in out
    assert str(cache) in out
    assert str(opencode) in out
    assert "The record file stays" in out


def test_cache_with_a_kept_file_inside_is_not_wiped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    cache = _data(env) / "uv-cache"
    cache.mkdir()
    edited = cache / "made.txt"
    edited.write_text("old\n", encoding="utf-8")
    digest = _sha(edited)
    edited.write_text("user\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(edited)]
    doc["file_hashes"] = {str(edited): digest}
    doc["uv_cache_dir"] = str(cache)
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert edited.read_text(encoding="utf-8") == "user\n"
    assert cache.is_dir()
    assert "a kept file is inside" in out


def test_data_dir_holding_only_the_record_is_not_called_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    data = _data(env)
    kept = _user_builder_env(env)
    kept.write_text("setup\n", encoding="utf-8")
    digest = _sha(kept)
    kept.write_text("user\n", encoding="utf-8")
    (data / "setup.flock").write_text("lock\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(kept)]
    doc["file_hashes"] = {str(kept): digest}
    doc["directories"] = [str(data)]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert f"{data} (directory is not empty)" not in out
    assert "the record stays while something is kept" in out
    assert f"The record file stays at {data / 'setup-manifest.json'}" in out
    assert "You may delete these by hand" not in out
    assert f"{kept} (its contents are not what setup alone wrote)" in out
    assert kept.read_text(encoding="utf-8") == "user\n"
    assert (data / "setup-manifest.json").is_file()


def test_only_the_record_and_lock_do_not_fill_the_data_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    data = _data(env)
    (data / "setup.flock").write_text("lock\n", encoding="utf-8")
    doc = _empty()
    doc["directories"] = [str(data)]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "directory is not empty" not in out
    assert not (data / "setup-manifest.json").exists()
    assert not (data / "setup.flock").exists()
    assert not data.exists()


def test_when_setup_created_files_are_gone_user_files_are_not_called_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n")
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not path.exists()
    assert not (_data(env) / "setup-manifest.json").exists()
    closing = "Nothing setup created is left, except what the lines above name."
    assert "Nothing of yours is left." not in out
    assert closing in out
    assert out.index("engines are not removed") < out.index(closing)
    assert out.index("container images are not removed") < out.index(closing)


def test_removing_the_record_does_not_say_nothing_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    missing = _data(env) / "gone.txt"
    doc = _empty()
    doc["files"] = [str(missing)]
    doc["file_hashes"] = {str(missing): "a" * 64}
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "nothing to do" not in out
    assert "Nothing setup created is left, except what the lines above name." in out
    assert "directory is not empty" not in out
    assert not (_data(env) / "setup-manifest.json").exists()
    assert "Traceback" not in err


def _removed_paths(text: str) -> list[str]:
    return _block(text, "removed:")


def test_yes_omits_a_path_this_run_did_not_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path under removed was deleted by this run and is gone."""
    env = _env(tmp_path)
    doc, path = _file(env, "made.txt", "made\n")
    missing = _data(env) / "gone.txt"
    doc["files"].append(str(missing))
    doc["file_hashes"][str(missing)] = "ab" * 32
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    removed = _removed_paths(out)
    assert str(path) in removed
    assert str(missing) not in removed
    assert all(not Path(item).exists() for item in removed)
    manifest = _data(env) / "setup-manifest.json"
    assert not manifest.is_file()
    assert f"The record file stays at {manifest}" not in out


def test_fresh_home_removes_an_empty_config_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config home setup created, with nothing else in it, goes once it is empty."""
    env = _env(tmp_path)
    del env["XDG_CONFIG_HOME"]
    home = _home(env)
    config = home / ".config"
    assert not config.exists()
    own = config / "a770-builder"
    own.mkdir(parents=True)
    created = own / "builder.env"
    created.write_text("A=1\n", encoding="utf-8")
    doc = _empty()
    doc["files"] = [str(created)]
    doc["file_hashes"] = {str(created): _sha(created)}
    doc["directories"] = [str(config), str(own)]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not config.exists()
    assert str(config) in _removed_paths(out)
    assert f"  {config} (" not in out
    manifest = _data(env) / "setup-manifest.json"
    assert not manifest.is_file()
    assert f"The record file stays at {manifest}" not in out
    assert "Nothing setup created is left, except what the lines above name." in out


def test_recorded_home_itself_is_never_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """$HOME written into the manifest by hand is not removed."""
    env = _env(tmp_path)
    home = _home(env)
    assert home.is_dir()
    assert list(home.iterdir()) == []
    doc = _empty()
    doc["directories"] = [str(home)]
    _save(env, doc)
    code, _out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 2
    assert "home directory" in err
    assert home.is_dir()
    assert list(home.iterdir()) == []
    assert (_data(env) / "setup-manifest.json").is_file()


def test_tool_install_outside_data_is_not_reported_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The usual install lives under the data home and keeps the record while it exists."""
    env = _env(tmp_path)
    share = tmp_path / "share"
    env["XDG_DATA_HOME"] = str(share)
    root = share / "a770-builder"
    parent = root / "opencode"
    dest = parent / "1.19.6"
    dest.mkdir(parents=True)
    (dest / "opencode").write_text("bin\n", encoding="utf-8")
    data = _data(env)
    store = setup_apply.ManifestStore(data / "setup-manifest.json", None)
    store.record_dirs([str(data), str(share), str(root), str(parent)])
    store.record_opencode_dir(str(dest))
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert dest.is_dir()
    assert (dest / "opencode").read_text(encoding="utf-8") == "bin\n"
    assert data.is_dir()
    for item in _removed_paths(out):
        assert not Path(item).exists()
    assert str(data) not in _removed_paths(out)
    assert str(dest) not in _removed_paths(out)
    assert f"  {share} (" not in out
    manifest = data / "setup-manifest.json"
    assert manifest.is_file()
    assert f"The record file stays at {manifest}" in out
    saved = _load(env)
    assert str(share) not in saved["directories"]
    assert str(root) in saved["directories"]
    assert str(parent) in saved["directories"]
    assert saved.get("opencode_dir") == str(dest)

    for path in (dest, parent, root):
        if path.is_dir():
            for child in sorted(path.rglob("*"), reverse=True):
                if child.is_symlink() or not child.is_dir():
                    child.unlink()
                else:
                    child.rmdir()
            path.rmdir()
    code, again, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert not manifest.is_file()
    assert f"The record file stays at {manifest}" not in again
    for item in _removed_paths(again):
        assert not Path(item).exists()
    assert str(dest) not in _removed_paths(again)
    assert str(root) not in _removed_paths(again)


def test_absent_default_model_directory_lets_uninstall_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env(tmp_path)
    data = _home(env) / "LLM"
    data.mkdir()
    assert not (data / "tested").exists()
    env["A770B_DATA"] = str(data)
    doc, path = _file(env, "made.txt", "made\n")
    doc["directories"] = [str(data)]
    _save(env, doc)
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "overlaps a model directory" not in err
    assert "will not remove files there" not in out
    assert not path.exists()


def test_absent_backup_is_dropped_and_the_second_run_removes_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backup the user already deleted is not listed and does not keep the record."""
    env = _env(tmp_path)
    data = _data(env)
    env_file = _user_builder_env(env)
    env_file.write_text("KEEP=1\n" + "PROJECT_ROOT='x'\n", encoding="utf-8")
    backup = data / "builder.env.bak"
    backup.write_text("KEEP=1\n", encoding="utf-8")
    doc = _empty()
    doc["directories"] = [str(data)]
    doc["builder_env_keys"] = {str(env_file): ["PROJECT_ROOT"]}
    doc["builder_env_lines"] = {str(env_file): ["PROJECT_ROOT='x'"]}
    doc["backups"] = [{"path": str(backup), "of": str(env_file)}]
    _save(env, doc)

    code, first, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert env_file.read_text(encoding="utf-8") == "KEEP=1\n"
    assert backup.read_text(encoding="utf-8") == "KEEP=1\n"
    assert f"  {backup} (a backup is a copy from before setup changed that file)" in first
    assert (data / "setup-manifest.json").is_file()
    assert _load(env)["backups"][0]["path"] == str(backup)

    backup.unlink()
    code, plan, err = _call(env, [], monkeypatch)
    assert code == 2, err
    assert str(backup) not in plan
    assert "a backup is a copy from before setup changed that file" not in plan
    code, second, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert str(backup) not in second
    assert "a backup is a copy from before setup changed that file" not in second
    assert env_file.read_text(encoding="utf-8") == "KEEP=1\n"
    assert not backup.exists()
    assert not (data / "setup-manifest.json").exists()


def test_linked_parent_does_not_call_an_empty_folder_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file recorded by its real path still counts as inside the link-path directory."""
    env = _env(tmp_path)
    config_home = Path(env["XDG_CONFIG_HOME"])
    config_home.rmdir()
    real = tmp_path / "dotfiles"
    real.mkdir()
    config_home.symlink_to(real, target_is_directory=True)
    env_file = _user_builder_env(env)
    env_file.write_text("A=1\n", encoding="utf-8")
    folder = env_file.parent
    recorded = os.path.realpath(env_file)
    assert recorded != str(env_file)
    doc = _empty()
    doc["files"] = [recorded]
    doc["file_hashes"] = {recorded: _sha(env_file)}
    doc["directories"] = [str(folder)]
    _save(env, doc)

    code, plan, err = _call(env, [], monkeypatch)
    assert code == 2, err
    assert "directory is not empty" not in plan
    assert str(folder) in _block(plan, "would remove:")
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert "directory is not empty" not in out
    assert not Path(recorded).exists()
    assert not folder.exists()
    assert str(folder) in _block(out, "removed:")


def test_plan_does_not_remove_a_directory_a_kept_entry_fills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan must not name a directory ``--yes`` keeps because a recorded directory stays."""
    env = _env(tmp_path)
    data = _data(env)
    env_file = _user_builder_env(env)
    env_file.write_text("KEEP=1\n" + "PROJECT_ROOT='x'\n", encoding="utf-8")
    doc = _empty()
    doc["directories"] = [str(data), str(env_file.parent)]
    doc["builder_env_keys"] = {str(env_file): ["PROJECT_ROOT"]}
    doc["builder_env_lines"] = {str(env_file): ["PROJECT_ROOT='x'"]}
    _save(env, doc)

    code, plan, err = _call(env, [], monkeypatch)
    assert code == 2, err
    assert str(data) not in _block(plan, "would remove:")
    assert str(env_file.parent) not in _block(plan, "would remove:")
    code, out, err = _call(env, ["--yes"], monkeypatch)
    assert code == 0, err
    assert data.is_dir()
    assert (data / "setup-manifest.json").is_file()
    assert str(data) not in _block(out, "removed:")
    assert str(env_file.parent) not in _block(out, "removed:")
    assert env_file.read_text(encoding="utf-8") == "KEEP=1\n"
    assert str(data) in _load(env)["directories"]
    assert str(env_file.parent) in _load(env)["directories"]
