#!/usr/bin/env python3
"""A symlink the model made, new or in place of a tracked path, stays out of the patch, and verify refuses one.

Every fixture is a temporary git repository; nothing touches a GPU, a container runtime or a live checkout.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCAL_BUILD = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
CAPTURE = ROOT / "harness" / "capture_task.sh"
ODD = "a name\nwith lines.py"
SECRET = "OUTSIDE-CONTENT-NEVER-READ"


def _env(tmp_path: Path) -> dict:
    data = tmp_path / "data"
    for sub in ("logs", "results"):
        (data / sub).mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("A770B_")}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), A770B_PROJECT=str(ROOT),
               A770B_DATA=str(data), A770B_REFUSE=str(tmp_path / "refused"), A770B_CARD="a770",
               A770B_CARD_MODE="display", A770B_DOCKER=str(tmp_path / "no-docker"))
    return env


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout


def _seat(tmp_path: Path) -> Path:
    seat = tmp_path / "seat"
    seat.mkdir()
    subprocess.run(["git", "init", "-q", str(seat)], check=True)
    for name in (ODD, "plain.py", "other.py", "pkg/mod.py", "pkg/deep er/leaf.py", "gone.py", "old/dead.py",
                 "top/mid/low.py"):
        path = seat / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")
    (seat / "kept-link").symlink_to("plain.py")
    (seat / "moved-link").symlink_to("plain.py")
    _git(seat, "add", "-A")
    _git(seat, "commit", "-qm", "init")
    return seat


def _link(path: Path, target) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
    path.symlink_to(target)


def _capture(tmp_path: Path, seat: Path, env: dict):
    log = tmp_path / "build.log"
    log.write_text("done\n", encoding="utf-8")
    r = subprocess.run(["bash", str(CAPTURE), "row", str(seat), str(log)], env=env, capture_output=True,
                       text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    results = Path(env["A770B_DATA"]) / "results"
    return (results / "row.patch").read_text(encoding="utf-8"), (results / "row.task.md").read_text(encoding="utf-8")


def test_a_tracked_path_turned_into_a_symlink_is_left_out_and_named(tmp_path):
    env = _env(tmp_path)
    seat = _seat(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mod.py").write_text(SECRET + "\n", encoding="utf-8")
    _link(seat / ODD, outside / "mod.py")
    _link(seat / "plain.py", outside / "mod.py")
    _link(seat / "moved-link", outside / "mod.py")
    _link(seat / "pkg", outside)
    (seat / "other.py").write_text("x = 2\n", encoding="utf-8")
    patch, report = _capture(tmp_path, seat, env)

    assert "120000" not in patch and str(outside) not in patch and SECRET not in patch + report
    assert "+x = 2" in patch
    section = report.split("## changed paths that are now symlinks", 1)[1].split("## diff", 1)[0]
    for name in ("plain.py", "moved-link"):
        assert f"- {name} — SYMLINK to " in section
    assert "$'a name\\nwith lines.py'" in section.replace("\\ ", " ")
    assert "\nwith lines.py" not in section, "a file name added a line to the report"
    assert "kept-link" not in section and "kept-link" not in patch
    assert "### pkg — SYMLINK to " in report
    clean = tmp_path / "clean"
    subprocess.run(["git", "clone", "-q", str(seat), str(clean)], check=True)
    _git(clean, "apply", str(Path(env["A770B_DATA"]) / "results" / "row.patch"))
    assert not (clean / "plain.py").is_symlink() and (clean / "other.py").read_text() == "x = 2\n"


def test_files_under_a_linked_directory_are_not_deletions_and_real_deletions_are(tmp_path):
    env = _env(tmp_path)
    seat = _seat(tmp_path)
    outside = tmp_path / "outside"
    (outside / "deep er").mkdir(parents=True)
    (outside / "mod.py").write_text(SECRET + "\n", encoding="utf-8")
    _link(seat / "pkg", outside)                       # the whole directory
    _link(seat / "top" / "mid", tmp_path / "nowhere")  # a directory further down, and a dangling link
    (seat / "gone.py").unlink()
    shutil.rmtree(seat / "old")
    patch, report = _capture(tmp_path, seat, env)

    deleted = [ln.split(" b/", 1)[1] for ln in patch.splitlines() if ln.startswith("diff --git ")]
    assert deleted == ["gone.py", "old/dead.py"], patch
    assert patch.count("deleted file mode") == 2 and SECRET not in patch + report
    section = report.split("## tracked paths now under a symlinked directory", 1)[1].split("## diff", 1)[0]
    for name in ("pkg/mod.py", "pkg/deep er/leaf.py", "top/mid/low.py"):
        assert f"- {name}\n" in section, section
    assert "gone.py" not in section and "old/dead.py" not in section
    diff = report.split("## diff (tracked", 1)[1].split("## new files", 1)[0]
    assert "pkg/" not in diff and "top/mid" not in diff and "gone.py" in diff
    clean = tmp_path / "clean"
    subprocess.run(["git", "clone", "-q", str(seat), str(clean)], check=True)
    _git(clean, "apply", str(Path(env["A770B_DATA"]) / "results" / "row.patch"))
    assert (clean / "pkg" / "mod.py").is_file() and (clean / "top" / "mid" / "low.py").is_file()
    assert not (clean / "gone.py").exists() and not (clean / "old").exists()
    # the reset put the directories back without writing through the links
    assert _git(seat, "status", "--porcelain") == "" and not (seat / "pkg").is_symlink()
    assert (outside / "mod.py").read_text() == SECRET + "\n"


def _patch_from(tmp_path: Path, seat: Path, change) -> Path:
    """A patch git itself writes for `change`, made in a copy of the seat."""
    copy = tmp_path / "copy"
    subprocess.run(["git", "clone", "-q", str(seat), str(copy)], check=True)
    change(copy)
    _git(copy, "add", "-A")
    patch = tmp_path / "hand.patch"
    patch.write_text(_git(copy, "diff", "--cached", "--binary", "-M"), encoding="utf-8")
    return patch


def _retarget_without_mode_lines(copy):
    _link(copy / "moved-link", "other.py")


LINKING = {
    "new": lambda c: (c / "new link").symlink_to("/etc/hostname"),
    "type change": lambda c: _link(c / "other.py", "/etc/hostname"),
    "retarget": _retarget_without_mode_lines,
    "rename": lambda c: (c / "kept-link").rename(c / "renamed-link"),
    "newline name": lambda c: _link(c / ODD, "/etc/hostname"),
}


def _verify(patch: Path, seat: Path, env: dict):
    return subprocess.run(["bash", str(LOCAL_BUILD), "verify", str(patch), str(seat), "--test", "true"], env=env,
                          capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("kind", sorted(LINKING))
def test_verify_refuses_a_patch_that_makes_or_moves_a_symlink(tmp_path, kind):
    env = _env(tmp_path)
    seat = _seat(tmp_path)
    r = _verify(_patch_from(tmp_path, seat, LINKING[kind]), seat, env)
    out = r.stdout + r.stderr
    assert r.returncode == 2 and "creates or retargets a symlink" in out, out
    assert _git(seat, "status", "--porcelain") == ""


def test_verify_refuses_a_retarget_whose_header_names_no_mode(tmp_path):
    env = _env(tmp_path)
    seat = _seat(tmp_path)
    patch = _patch_from(tmp_path, seat, _retarget_without_mode_lines)
    lines = [ln for ln in patch.read_text().splitlines(keepends=True) if not ln.startswith("index ")]
    patch.write_text("".join(lines), encoding="utf-8")
    assert "120000" not in patch.read_text()
    r = _verify(patch, seat, env)
    out = r.stdout + r.stderr
    assert r.returncode == 2 and "creates or retargets a symlink" in out, out


@pytest.mark.parametrize("change", [
    lambda c: (c / "other.py").write_text("x = 3\n"),
    lambda c: (c / "kept-link").unlink(),
], ids=["ordinary edit beside tracked symlinks", "a deleted symlink"])
def test_an_unchanged_or_deleted_symlink_is_not_refused(tmp_path, change):
    env = _env(tmp_path)
    seat = _seat(tmp_path)
    patch = _patch_from(tmp_path, seat, change)
    before = _git(seat, "count-objects", "-v")
    r = subprocess.run(["bash", "-c", '. "$A770B_PROJECT/harness/env.sh"; . "$A770B_PROJECT/harness/guard.sh"; '
                        'patch_symlinks "$1" "$2"', "_", str(seat), str(patch)],
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout == "", r.stdout + r.stderr
    assert _git(seat, "status", "--porcelain") == "" and _git(seat, "count-objects", "-v") == before
