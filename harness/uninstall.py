#!/usr/bin/env python3
"""Remove only what setup recorded in ``$A770B_DATA/setup-manifest.json``.

Without ``--yes`` this prints what would be removed and what is kept, changes
nothing, and exits 2. With ``--yes`` it removes a recorded file only when the
recorded hash still matches and the path is inside a directory setup writes. A
recorded directory goes when it is empty after deeper paths in that run are
removed. A uv cache or OpenCode directory that
setup created goes with its contents when its real path is strictly inside the
data directory, and a symlink is not followed. Changed files, backups, engines,
and container images stay. The engine lock stays while an engine is recorded.
A docker that cannot be checked does not stop the run. There is no network access.
"""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any

import live_backend
import model_resolve
import setup_apply
import setup_plan
import strata_managed


class UninstallError(Exception):
    """A removal failed after an earlier removal was already recorded."""


class Entry:
    """One manifest item, classified as remove or keep."""

    def __init__(self, kind: str, path: str, action: str, reason: str, key: str = "", line: str = "") -> None:
        self.kind = kind
        self.path = path
        self.action = action
        self.reason = reason
        self.key = key
        self.line = line


def main(argv: list[str] | None = None, environ: dict[str, str] | None = None) -> int:
    """Run uninstall. ``environ`` replaces the process environment for this call."""
    if environ is None:
        return _guarded(argv)
    saved = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(environ)
        return _guarded(argv)
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _guarded(argv: list[str] | None) -> int:
    try:
        return _execute(sys.argv[1:] if argv is None else argv)
    except KeyboardInterrupt:
        print("⛔ interrupted", file=sys.stderr)
        return 130
    except UninstallError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 1


def _execute(argv: list[str]) -> int:
    yes, error = _parse_args(argv)
    if error:
        print(f"⛔ {error}", file=sys.stderr)
        return 2
    home = os.environ.get("HOME", "")
    if not home:
        print("⛔ HOME is required. Set HOME, then run uninstall again.", file=sys.stderr)
        return 2
    project = os.environ.get("A770B_PROJECT") or str(Path(__file__).resolve().parents[1])
    data_dir, data_error = _resolve_data_dir(project)
    if data_error:
        print(f"⛔ {data_error}", file=sys.stderr)
        return 2
    assert data_dir is not None
    manifest_path = data_dir / setup_apply.MANIFEST_NAME
    if not os.path.lexists(manifest_path):
        print("nothing setup recorded")
        return 0
    try:
        doc = setup_apply.read_manifest(manifest_path)
    except setup_apply.ManifestError as exc:
        print(f"⛔ {exc} Fix that file, then run uninstall again.", file=sys.stderr)
        return 2
    if doc is None:
        print("nothing setup recorded")
        return 0

    roots, root_error = _model_roots(project, str(data_dir))
    if root_error:
        print(f"⛔ {root_error}", file=sys.stderr)
        return 2
    hard = _hard_recorded_paths(doc, home, project)
    if hard:
        print(f"⛔ {hard}", file=sys.stderr)
        return 2
    write_roots = _write_roots(doc, str(data_dir), project)
    entries = _classify(
        doc,
        str(manifest_path),
        str(data_dir / setup_apply.FLOCK_NAME),
        str(data_dir),
        write_roots,
        roots,
    )
    unsafe = _removal_safety(entries, home, project, roots, write_roots)
    if unsafe:
        print(f"⛔ {unsafe}", file=sys.stderr)
        return 2
    busy, note = _busy(data_dir)
    if busy:
        print(f"⛔ {busy}", file=sys.stderr)
        return 2
    if not yes:
        sys.stdout.write(_render(entries, applied=False, manifest_path=str(manifest_path), note=note))
        return 2

    flock_path = data_dir / setup_apply.FLOCK_NAME
    lock_fd: int | None = None
    created_flock = False
    try:
        try:
            lock_fd, created_flock = setup_apply._acquire_setup_lock(flock_path)
        except OSError as exc:
            print(
                f"⛔ cannot acquire setup lock {flock_path}: {exc}. "
                "Fix that file, then run uninstall again.",
                file=sys.stderr,
            )
            return 2
        try:
            doc = setup_apply.read_manifest(manifest_path)
        except setup_apply.ManifestError as exc:
            print(f"⛔ {exc} Fix that file, then run uninstall again.", file=sys.stderr)
            return 2
        if doc is None:
            print("nothing setup recorded")
            return 0
        roots, root_error = _model_roots(project, str(data_dir))
        if root_error:
            print(f"⛔ {root_error}", file=sys.stderr)
            return 2
        hard = _hard_recorded_paths(doc, home, project)
        if hard:
            print(f"⛔ {hard}", file=sys.stderr)
            return 2
        write_roots = _write_roots(doc, str(data_dir), project)
        entries = _classify(
            doc, str(manifest_path), str(flock_path), str(data_dir), write_roots, roots,
        )
        unsafe = _removal_safety(entries, home, project, roots, write_roots)
        if unsafe:
            print(f"⛔ {unsafe}", file=sys.stderr)
            return 2
        busy, note = _busy(data_dir)
        if busy:
            print(f"⛔ {busy}", file=sys.stderr)
            return 2
        store = setup_apply.ManifestStore(manifest_path, doc)
        _apply(store, entries, manifest_path, flock_path, created_flock, write_roots, str(data_dir))
        _match_disk(entries, str(manifest_path), str(flock_path), write_roots)
        sys.stdout.write(_render(entries, applied=True, manifest_path=str(manifest_path), note=note))
        return 0
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        if created_flock and os.path.lexists(flock_path) and not flock_path.is_symlink():
            try:
                os.unlink(flock_path)
            except OSError:
                pass


def _parse_args(argv: list[str]) -> tuple[bool, str | None]:
    yes = False
    for arg in argv:
        if arg == "--yes":
            if yes:
                return False, "repeated --yes. Pass it once, then run uninstall again."
            yes = True
            continue
        return False, (
            f"unknown arg {arg}. Run uninstall with no arguments to see the plan, or pass --yes."
        )
    return yes, None


def _resolve_data_dir(project: str) -> tuple[Path | None, str | None]:
    user_path = Path(setup_plan._config_home()) / "a770-builder" / "builder.env"
    project_path = Path(project) / "config" / "builder.env"
    chain = setup_plan._load_builder_env_chain(project, user_path, project_path)
    mode_values = [vals for _path, _exists, vals in chain["per_mode_files"] if vals]
    raw = setup_plan._resolve_data_dir(chain["project_values"], chain["user_values"], mode_values)
    if not setup_plan._is_resolved_abs_path(raw):
        return None, (
            f"A770B_DATA must resolve to an absolute path without unexpanded variables (got {raw!r}). "
            "Set A770B_DATA to an absolute directory, then run uninstall again."
        )
    path = Path(raw)
    if os.path.lexists(path):
        if path.is_symlink() and not path.is_dir():
            return None, (
                f"A770B_DATA ({path}) is not a directory. "
                "Set A770B_DATA to a directory, then run uninstall again."
            )
        if not path.is_dir():
            return None, (
                f"A770B_DATA ({path}) exists and is not a directory. "
                "Set A770B_DATA to a directory, then run uninstall again."
            )
        path = setup_apply._canonical_data_dir(path)
    return path, None


def _models_default() -> str:
    """The models directory harness/env.sh uses when that variable is unset or empty."""
    home = os.environ.get("HOME", "")
    if not home:
        return ""
    return os.path.join(home, "LLM", "tested")


def _model_roots(project: str, data_dir: str) -> tuple[list[str], str | None]:
    """Absolute model directories from the environment, then builder.env.

    An unset or empty models variable still protects the env.sh default when
    that directory exists, and a configured directory is protected when it
    exists. A directory that is not there does not refuse or keep a path.
    An unset or empty download directory protects the first models directory
    when that directory exists, which is what a later fetch uses.
    A builder.env syntax error hides a model directory that is not also in the
    environment. Refuse rather than guess and delete inside it.
    """
    user_path = Path(setup_plan._config_home()) / "a770-builder" / "builder.env"
    project_path = Path(project) / "config" / "builder.env"
    chain = setup_plan._load_builder_env_chain(project, user_path, project_path)
    mode_values = [vals for _path, _exists, vals in chain["per_mode_files"] if vals]
    files = [chain["project_values"], chain["user_values"], *mode_values]
    names = ("A770B_MODELS", "A770B_MODEL_STORE", "A770B_DOWNLOAD_DIR")
    defaults = {
        "A770B_MODELS": _models_default(),
        "A770B_MODEL_STORE": "",
        "A770B_DOWNLOAD_DIR": "",
    }
    resolved: dict[str, str] = {}
    for name in names:
        in_env = name in os.environ
        in_file = any(name in vals for vals in files)
        if chain["env_errors"] and in_file and not in_env:
            return [], (
                f"builder.env could not be read, so {name} is not known. "
                "Fix that file, then run uninstall again."
            )
        raw = setup_plan._env_or_file(name, files, defaults[name]) or ""
        resolved[name] = raw
    download = resolved["A770B_DOWNLOAD_DIR"]
    if not download:
        models = model_resolve.split_dirs(resolved["A770B_MODELS"])
        download = models[0] if models else ""
    named = (
        ("A770B_MODELS", defaults["A770B_MODELS"]),
        ("A770B_MODELS", resolved["A770B_MODELS"]),
        ("A770B_MODEL_STORE", resolved["A770B_MODEL_STORE"]),
        ("A770B_DOWNLOAD_DIR", download),
    )
    roots: list[str] = []
    seen: set[str] = set()
    for name, raw in named:
        for part in model_resolve.split_dirs(raw):
            expanded = setup_plan._expand_env_vars(part, data_dir)
            if not setup_plan._is_resolved_abs_path(expanded):
                return [], (
                    f"{name} is not an absolute path ({part}). "
                    "Set it to an absolute directory, then run uninstall again."
                )
            real = os.path.realpath(expanded)
            # A directory that is not there cannot hold weights, so it neither
            # refuses a removal nor keeps one.
            if not os.path.isdir(real):
                continue
            if real not in seen:
                seen.add(real)
                roots.append(real)
    return roots, None


def _write_roots(doc: dict[str, Any], data_dir: str, project: str) -> list[str]:
    """Directories setup writes. Removals and symlink checks stay inside these."""
    roots = [
        data_dir,
        str(Path(setup_plan._config_home()) / "a770-builder"),
        str(Path(project) / "compose"),
    ]
    # The cache directories are places setup writes, even when they sit outside
    # the data directory. The directory itself is removed only when it is
    # strictly inside the data directory; a recorded file inside it may still go.
    for key in ("opencode_dir", "uv_cache_dir"):
        value = doc.get(key)
        if isinstance(value, str) and value and value not in roots:
            roots.append(value)
    return roots


def _realpath(path: str) -> str | None:
    if not setup_plan._is_resolved_abs_path(path):
        return None
    try:
        return os.path.realpath(path)
    except OSError:
        return None


def _inside(path: str, root: str, *, strict: bool) -> bool:
    """True when the real path of ``path`` is inside the real path of ``root``."""
    real = _realpath(path)
    base = _realpath(root)
    if real is None or base is None or real == "/":
        return False
    if real == base:
        return not strict
    try:
        return os.path.commonpath([real, base]) == base
    except ValueError:
        return False


def _strictly_inside(path: str, root: str) -> bool:
    return _inside(path, root, strict=True)


def _inside_any(path: str, roots: list[str]) -> bool:
    return any(_inside(path, root, strict=False) for root in roots)


def _lex_inside(path: str, root: str) -> bool:
    text = os.path.normpath(path)
    base = os.path.normpath(root)
    if text == base:
        return True
    return text.startswith(base.rstrip(os.sep) + os.sep)


def _builder_env_filename(path: str) -> bool:
    """True for builder.env or builder.<mode>.env. The mode is one path segment."""
    name = os.path.basename(os.path.normpath(path))
    if name == "builder.env":
        return True
    prefix = "builder."
    suffix = ".env"
    if not (name.startswith(prefix) and name.endswith(suffix)):
        return False
    middle = name[len(prefix):-len(suffix)]
    return bool(middle) and middle not in (".", "..") and os.sep not in middle


def _symlink_below(path: str, roots: list[str]) -> str | None:
    """A symlink at or below a write root, above the final component.

    A symlink above those roots (a linked config directory, or /home on some
    distributions) is not setup's. The final component is not checked: unlink
    does not follow it. A parent swapped for a symlink after setup is caught
    here, so a removal cannot leave the recorded tree.
    """
    current = Path(path).parent
    for _seen in range(256):
        text = os.path.normpath(str(current))
        if not any(_lex_inside(text, root) for root in roots):
            return None
        try:
            if current.is_symlink():
                return str(current)
        except OSError:
            return str(current)
        parent = current.parent
        if parent == current:
            return None
        current = parent
    return None


def _recorded_paths(doc: dict[str, Any]) -> list[str]:
    paths = list(doc["files"]) + list(doc["directories"])
    paths.extend(item["path"] for item in doc["links"])
    paths.extend(doc["builder_env_keys"])
    for key in ("opencode_dir", "uv_cache_dir"):
        value = doc.get(key)
        if isinstance(value, str) and value:
            paths.append(value)
    return paths


def _hard_recorded_paths(doc: dict[str, Any], home: str, project: str) -> str | None:
    """Refuse paths that are not absolute or that are home, root, or the project.

    Setup only records absolute paths. A relative one cannot be checked against
    the model directories, so the run stops before it reads or removes anything.
    """
    for path in _recorded_paths(doc):
        refusal = _identity_refusal(path, home, project)
        if refusal:
            return refusal
    return None


def _at_or_above_home(path: str) -> bool:
    """True when ``path`` is ``$HOME`` or a directory that contains ``$HOME``.

    Those directories are never removed, including when a hand-edited manifest
    names them. ``os.rmdir`` of ``$HOME`` would delete an empty home.
    """
    home = os.environ.get("HOME", "")
    if not home:
        return False
    real = _realpath(path)
    base = _realpath(home)
    if real is None or base is None:
        return os.path.normpath(path) == os.path.normpath(home)
    if real == base:
        return True
    try:
        return os.path.commonpath([real, base]) == real
    except ValueError:
        return False


def _identity_refusal(path: str, home: str, project: str) -> str | None:
    if not setup_plan._is_resolved_abs_path(path):
        return (
            f"refusing {path}: not an absolute path. "
            "Give that path as an absolute path in the manifest, then run uninstall again."
        )
    try:
        real = os.path.realpath(path)
    except OSError as exc:
        return (
            f"refusing {path}: cannot resolve ({exc}). "
            "Fix that path, then run uninstall again."
        )
    if real == os.path.realpath(home):
        return (
            f"refusing {path}: it is the home directory. "
            "Remove that path from the manifest, then run uninstall again."
        )
    if real == "/":
        return (
            f"refusing {path}: it is the root directory. "
            "Remove that path from the manifest, then run uninstall again."
        )
    if project and real == os.path.realpath(project):
        return (
            f"refusing {path}: it is the project directory. "
            "Remove that path from the manifest, then run uninstall again."
        )
    return None


def _removal_safety(
    entries: list[Entry],
    home: str,
    project: str,
    model_roots: list[str],
    write_roots: list[str],
) -> str | None:
    seen: set[str] = set()
    for entry in entries:
        if entry.action != "remove" or entry.path in seen:
            continue
        seen.add(entry.path)
        refusal = _identity_refusal(entry.path, home, project)
        if refusal:
            return refusal
        ancestor = _symlink_below(entry.path, write_roots)
        if ancestor:
            return (
                f"refusing {entry.path}: not following a symlink at {ancestor}. "
                "Replace that symlink with a real directory, then run uninstall again."
            )
        real = os.path.realpath(entry.path)
        for root in model_roots:
            if setup_apply._paths_overlap(real, root):
                return (
                    f"refusing {entry.path}: it overlaps a model directory ({root}). "
                    "Move the recorded path out of the model directory, then run uninstall again."
                )
    return None


def _classify(
    doc: dict[str, Any],
    manifest_path: str,
    flock_path: str,
    data_dir: str,
    write_roots: list[str],
    model_roots: list[str],
) -> list[Entry]:
    entries: list[Entry] = []
    hashes = doc.get("file_hashes") if isinstance(doc.get("file_hashes"), dict) else {}
    line_map = doc.get("builder_env_lines") if isinstance(doc.get("builder_env_lines"), dict) else {}

    keep_engine_record = bool(doc["engines"])
    for path in doc["files"]:
        entries.append(_classify_file(
            path, hashes.get(path), write_roots, keep_engine_record=keep_engine_record,
        ))

    for path, keys in doc["builder_env_keys"].items():
        if path in doc["files"]:
            continue
        stored = line_map.get(path) if isinstance(line_map, dict) else None
        entries.extend(_classify_lines(path, keys, stored, write_roots))

    for item in doc["links"]:
        entries.append(_classify_link(item["path"], item["target"], write_roots))

    _confine(entries, write_roots)
    file_remove = {_norm(entry.path) for entry in entries if entry.kind == "file" and entry.action == "remove"}
    link_remove = {_norm(entry.path) for entry in entries if entry.kind == "link" and entry.action == "remove"}
    entries.extend(
        _classify_dirs(
            doc, file_remove, link_remove, manifest_path, flock_path, entries, data_dir, write_roots,
        )
    )
    _confine(entries, write_roots)

    for item in doc["backups"]:
        path = item["path"]
        # Gone already, same as a recorded file that is gone: drop it, do not list it.
        if not os.path.lexists(path):
            entries.append(Entry("backup", path, "drop", ""))
            continue
        entries.append(Entry(
            "backup",
            path,
            "keep",
            "a backup is a copy from before setup changed that file",
        ))
    if doc["engines"]:
        for item in doc["engines"]:
            entries.append(Entry("engine", f"{item['recipe']}={item['build_id']}", "keep", "engines are not removed"))
    else:
        entries.append(Entry("engine", "engines", "keep", "engines are not removed"))
    entries.append(Entry("image", "container images", "keep", "images are not removed"))
    _forget_shared_parents(entries, write_roots)
    _hold_data_inside_model(entries, data_dir, model_roots)
    _spare_model_directories(entries, model_roots, write_roots)
    _keep_symlinked_config(entries, write_roots)
    _note_dirs_the_record_fills(entries, manifest_path, flock_path, write_roots)
    return entries


def _confine(entries: list[Entry], roots: list[str]) -> None:
    """A manifest path outside setup's directories is kept and named.

    A recorded shared parent is not confined here. It is removed later, and only
    with ``os.rmdir``, once the other removals have left it empty.
    """
    for entry in entries:
        if entry.action != "remove" or entry.kind in ("engine", "image", "backup"):
            continue
        if entry.kind == "lines" and not _builder_env_filename(entry.path):
            entry.action = "keep"
            entry.reason = "not a builder env file"
            continue
        if _symlink_below(entry.path, roots):
            continue
        if entry.kind == "dir" and _shared_parent(entry.path, roots):
            continue
        if not _inside_any(entry.path, roots):
            entry.action = "keep"
            entry.reason = "outside the directories uninstall may remove"


def _is_engine_sidecar(path: str) -> bool:
    """True for engines.lock.json and every sidecar setup records beside it."""
    return os.path.basename(os.path.normpath(path)).startswith("engines.lock.")


def _classify_file(
    path: str,
    digest: str | None,
    write_roots: list[str],
    *,
    keep_engine_record: bool,
) -> Entry:
    # The lock stays while it still names an engine. engine list reads this file.
    if keep_engine_record and _is_engine_sidecar(path):
        return Entry("file", path, "keep", "engines are not removed")
    # A symlink below a write root is not opened. A recorded hash makes this a
    # removal, so the safety check refuses the whole run before anything is unlinked.
    if _symlink_below(path, write_roots):
        if digest is None:
            return Entry("file", path, "keep", "not following a symlink")
        return Entry("file", path, "remove", "")
    if not os.path.lexists(path):
        return Entry("file", path, "remove", "already absent")
    if Path(path).is_symlink():
        return Entry("file", path, "keep", "not following a symlink")
    # No stored hash, or bytes that are not that hash: one reason either way.
    if digest is None or setup_apply.file_sha256(path) != digest:
        return Entry("file", path, "keep", "its contents are not what setup alone wrote")
    return Entry("file", path, "remove", "")


def _classify_lines(path: str, keys: list[str], stored: Any, write_roots: list[str]) -> list[Entry]:
    if not isinstance(stored, list) or len(stored) != len(keys):
        return [Entry("lines", path, "keep", "appended line was not recorded", key=key) for key in keys]
    if _symlink_below(path, write_roots):
        return [
            Entry("lines", path, "remove", "", key=key, line=line)
            for key, line in zip(keys, stored)
        ]
    if os.path.lexists(path) and Path(path).is_symlink():
        return [Entry("lines", path, "keep", "not following a symlink", key=key) for key in keys]
    if not os.path.lexists(path):
        return [
            Entry("lines", path, "remove", "already absent", key=key, line=line)
            for key, line in zip(keys, stored)
        ]
    try:
        text = _read_nofollow(path)
    except OSError:
        return [Entry("lines", path, "keep", "not following a symlink", key=key) for key in keys]
    present = text.splitlines()
    found: list[Entry] = []
    for key, line in zip(keys, stored):
        if line in present:
            found.append(Entry("lines", path, "remove", "", key=key, line=line))
            present.remove(line)
        else:
            found.append(Entry("lines", path, "keep", "line no longer matches what setup wrote", key=key))
    return found


def _classify_link(path: str, target: str, write_roots: list[str]) -> Entry:
    if _symlink_below(path, write_roots):
        return Entry("link", path, "remove", "")
    if not os.path.lexists(path):
        return Entry("link", path, "remove", "already absent")
    if not Path(path).is_symlink():
        return Entry("link", path, "keep", "symlink target differs")
    try:
        current = os.readlink(path)
    except OSError:
        return Entry("link", path, "keep", "symlink target differs")
    if current != target:
        return Entry("link", path, "keep", "symlink target differs")
    return Entry("link", path, "remove", "")


def _classify_dirs(
    doc: dict[str, Any],
    file_remove: set[str],
    link_remove: set[str],
    manifest_path: str,
    flock_path: str,
    earlier: list[Entry],
    data_dir: str,
    write_roots: list[str],
) -> list[Entry]:
    cache_kinds: dict[str, str] = {}
    for key, kind in (("uv_cache_dir", "uv"), ("opencode_dir", "opencode")):
        value = doc.get(key)
        if isinstance(value, str) and value:
            cache_kinds[value] = kind
    labeled: list[tuple[str, str]] = [
        (path, cache_kinds.get(path, "dir")) for path in doc["directories"]
    ]
    for path, kind in cache_kinds.items():
        if all(item != path for item, _kind in labeled):
            labeled.append((path, kind))
    # Deepest first, so a parent is judged after the child this run will remove.
    labeled.sort(key=lambda item: len(Path(item[0]).parts), reverse=True)
    ignore = set(file_remove) | set(link_remove)
    own = {_norm(manifest_path), _norm(flock_path)}
    # The record and the lock are setup's. Ignore them when the record itself
    # will go, so a directory that holds only those two can go with them.
    if _manifest_would_go(earlier, doc, data_dir):
        ignore.update(own)
    elif _norm(flock_path) in file_remove:
        ignore.add(_norm(flock_path))
    recorded = {_norm(path) for path, _kind in labeled}
    removable: set[str] = set()
    entries: list[Entry] = []
    for path, kind in labeled:
        norm = _norm(path)
        if kind in ("uv", "opencode"):
            entries.append(_classify_cache(path, kind, data_dir, write_roots, earlier))
            if entries[-1].action == "remove":
                removable.add(norm)
            continue
        if _symlink_below(path, write_roots):
            entries.append(Entry(kind, path, "remove", ""))
            continue
        if os.path.lexists(path) and Path(path).is_symlink():
            entries.append(Entry(kind, path, "keep", "not following a symlink"))
            continue
        if not os.path.lexists(path):
            entries.append(Entry(kind, path, "remove", "already absent"))
            removable.add(norm)
            continue
        if not Path(path).is_dir():
            entries.append(Entry(kind, path, "keep", "directory is not empty"))
            continue
        if _dir_can_go(path, ignore, recorded, removable, write_roots):
            entries.append(Entry(kind, path, "remove", ""))
            removable.add(norm)
            continue
        entries.append(Entry(
            kind, path, "keep", _dir_keep_reason(path, ignore, removable, own, write_roots),
        ))
    _recheck_emptiness(entries, ignore, recorded, removable, own, write_roots)
    return entries


def _dir_keep_reason(
    path: str,
    ignore: set[str],
    removable: set[str],
    own: set[str],
    write_roots: list[str],
) -> str:
    """Why a directory stays, ignoring children this same run removes."""
    children = _list_children(path, write_roots) or []
    gone = _hold_keys(removable) | _hold_keys(ignore)
    own_keys = _hold_keys(own)
    left = [child for child in children if not _held_in(child, gone)]
    if children and all(_held_in(child, own_keys) for child in left):
        return "the record stays while something is kept"
    return "directory is not empty"


def _recheck_emptiness(
    entries: list[Entry],
    ignore: set[str],
    recorded: set[str],
    removable: set[str],
    own: set[str],
    write_roots: list[str],
) -> None:
    """A parent kept as full can go once a deeper recorded path is marked for removal."""
    changed = True
    while changed:
        changed = False
        for entry in entries:
            if entry.kind != "dir" or entry.action != "keep" or entry.reason != "directory is not empty":
                continue
            if not os.path.lexists(entry.path) or Path(entry.path).is_symlink() or not Path(entry.path).is_dir():
                continue
            if _dir_can_go(entry.path, ignore, recorded, removable, write_roots):
                entry.action = "remove"
                entry.reason = ""
                removable.add(_norm(entry.path))
                changed = True
                continue
            reason = _dir_keep_reason(entry.path, ignore, removable, own, write_roots)
            if entry.reason != reason:
                entry.reason = reason
                changed = True


def _classify_cache(
    path: str,
    kind: str,
    data_dir: str,
    write_roots: list[str],
    earlier: list[Entry],
) -> Entry:
    """A cache setup created is removed with its contents only inside the data directory."""
    if _symlink_below(path, write_roots):
        return Entry(kind, path, "remove", "")
    if os.path.lexists(path) and Path(path).is_symlink():
        return Entry(kind, path, "keep", "not following a symlink")
    if not os.path.lexists(path):
        return Entry(kind, path, "remove", "already absent")
    if _holds_kept(path, earlier):
        return Entry(kind, path, "keep", "a kept file is inside")
    if _strictly_inside(path, data_dir):
        return Entry(kind, path, "remove", "")
    if _inside(path, data_dir, strict=False):
        return Entry(kind, path, "keep", "not strictly inside the data directory")
    return Entry(kind, path, "keep", "outside the data directory")


def _holds_kept(path: str, earlier: list[Entry]) -> bool:
    for entry in earlier:
        if entry.action != "keep" or entry.kind not in ("file", "lines", "link"):
            continue
        # Lexical, so a kept symlink whose target is elsewhere still counts as inside.
        # Real path as well, so a path that resolves inside the cache counts too.
        if _norm(entry.path) == _norm(path) or _lex_inside(entry.path, path):
            return True
        if _strictly_inside(entry.path, path):
            return True
    return False


def _manifest_would_go(earlier: list[Entry], doc: dict[str, Any], data_dir: str) -> bool:
    """True when every non-directory record is something this run would drop."""
    # A backup that is already gone is dropped. It does not keep the record.
    if _backup_present(doc) or doc["engines"]:
        return False
    for entry in earlier:
        if entry.action == "keep" and entry.kind in ("file", "link", "lines"):
            return False
    # A tool directory outside the data directory is kept, so the record stays.
    for key in ("opencode_dir", "uv_cache_dir"):
        path = doc.get(key)
        if isinstance(path, str) and path and os.path.lexists(path) and not _strictly_inside(path, data_dir):
            return False
    return True


def _dir_can_go(
    path: str,
    ignore: set[str],
    recorded: set[str],
    removable: set[str],
    write_roots: list[str],
    staying: set[str] | None = None,
) -> bool:
    """True when every child is slated for removal or is a recorded dir that can go."""
    children = _list_children(path, write_roots)
    if children is None:
        return False
    ignore_keys = _hold_keys(ignore)
    recorded_keys = _hold_keys(recorded)
    staying_keys = _hold_keys(staying or set())
    pending: list[str] = []
    for child in children:
        if _held_in(child, ignore_keys) or _held_in(child, _hold_keys(removable)):
            continue
        if _held_in(child, staying_keys):
            return False
        pending.append(child)
    for child in pending:
        if not _held_in(child, recorded_keys):
            return False
        if Path(child).is_symlink() or not Path(child).is_dir():
            return False
        if not _dir_can_go(child, ignore, recorded, removable, write_roots, staying):
            return False
        removable.add(child)
    return True


def _list_children(path: str, write_roots: list[str]) -> list[str] | None:
    if _symlink_below(path, write_roots):
        return None
    try:
        names = os.listdir(path)
    except OSError:
        return None
    return [_norm(os.path.join(path, name)) for name in names]


def _tool_folder() -> str:
    """The data-home folder setup owns, distinct from a shared parent around it."""
    return os.path.join(setup_plan._data_home(), "a770-builder")


def _shared_parent(path: str, write_roots: list[str]) -> bool:
    """True for a directory setup created outside the folders it owns.

    Owned folders are the write roots and anything under the tool folder.
    A parent such as the config home is not owned.
    """
    if _inside_any(path, write_roots) or _lex_inside(path, _tool_folder()):
        return False
    return True


def _forget_shared_parents(entries: list[Entry], write_roots: list[str]) -> None:
    """A shared parent that is still full leaves the record before any removal.

    One that will be empty after the other removals stays marked for removal.
    The removal pass deletes it only when it is empty, and otherwise forgets it.
    It is not listed and does not keep the record.
    """
    for entry in entries:
        if entry.kind != "dir" or entry.action != "keep" or entry.reason != "directory is not empty":
            continue
        if not _shared_parent(entry.path, write_roots):
            continue
        entry.action = "drop"


def _path_inside(path: str, root: str) -> bool:
    """True when ``path`` is ``root`` or a path inside it."""
    real = os.path.realpath(path)
    base = os.path.realpath(root)
    if real == base:
        return True
    try:
        return os.path.commonpath([real, base]) == base
    except ValueError:
        return False


def _hold_data_inside_model(entries: list[Entry], data_dir: str, model_roots: list[str]) -> None:
    """A data directory inside a model directory is left in place, with its paths named."""
    if not any(_path_inside(data_dir, root) for root in model_roots):
        return
    for entry in entries:
        if entry.action != "remove" or entry.reason == "already absent":
            continue
        if entry.kind in ("engine", "image"):
            continue
        if any(_path_inside(entry.path, root) for root in model_roots):
            entry.action = "keep"
            entry.reason = "uninstall will not remove files there. This path stays."


def _model_directory_relation(path: str, model_roots: list[str]) -> str | None:
    """``exact``, ``inside``, or ``ancestor`` when ``path`` meets a model directory."""
    real = _realpath(path)
    if real is None:
        return None
    found: str | None = None
    for root in model_roots:
        base = _realpath(root)
        if base is None:
            continue
        if real == base:
            return "exact"
        if _strictly_contains(real, base):
            found = "inside"
        elif found != "inside" and _strictly_contains(base, real):
            found = "ancestor"
    return found


def _strictly_contains(path: str, root: str) -> bool:
    """True when real path ``path`` is strictly inside real path ``root``."""
    if path == root or path == "/":
        return False
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _model_directory_reason(relation: str) -> str:
    if relation == "exact":
        return "it is a model directory"
    if relation == "ancestor":
        return "a model directory is inside"
    return "uninstall will not remove files there. This path stays."


def _spare_model_directories(
    entries: list[Entry],
    model_roots: list[str],
    write_roots: list[str],
) -> None:
    """A model directory, a directory inside one, or an ancestor of one is not removed.

    That does not refuse the run, and it does not tell anyone to move the path.
    An ancestor that is only a shared parent is forgotten. Any other such
    directory is kept and named.
    """
    if not model_roots:
        return
    for entry in entries:
        if entry.kind not in ("dir", "uv", "opencode") or entry.action == "drop":
            continue
        if entry.action not in ("remove", "keep"):
            continue
        relation = _model_directory_relation(entry.path, model_roots)
        if relation is None:
            continue
        if entry.reason == "already absent":
            entry.action = "drop"
            continue
        if relation == "ancestor" and _shared_parent(entry.path, write_roots):
            entry.action = "drop"
            entry.reason = ""
            continue
        if entry.action == "keep" and entry.reason:
            continue
        entry.action = "keep"
        entry.reason = _model_directory_reason(relation)


def _kept_entry_holds_the_record(entries: list[Entry]) -> bool:
    """True when some recorded directory or entry stays, so the record stays too.

    A recorded path that is no longer on disk does not stay. It must not keep
    the record or make a parent look full.
    """
    for entry in entries:
        if entry.action != "keep":
            continue
        if entry.kind == "image":
            continue
        if entry.kind == "engine" and entry.path == "engines":
            continue
        if entry.reason == "the record stays while something is kept":
            continue
        if entry.kind in ("dir", "uv", "opencode", "file", "link", "lines", "backup") and not os.path.lexists(entry.path):
            continue
        return True
    return False


def _note_dirs_the_record_fills(
    entries: list[Entry],
    manifest_path: str,
    flock_path: str,
    write_roots: list[str],
) -> None:
    """A directory the record still fills is kept, including the data directory.

    The plan and ``--yes`` both use this classification. Ignoring the manifest
    is only valid when this run drops the record. A recorded directory or entry
    that stays keeps the record, so a directory that still holds it must not be
    described as going.
    """
    if not _kept_entry_holds_the_record(entries):
        return
    ignore = {
        _norm(entry.path)
        for entry in entries
        if entry.action == "remove" and entry.kind in ("file", "link")
    }
    recorded = {
        _norm(entry.path)
        for entry in entries
        if entry.kind in ("dir", "uv", "opencode")
    }
    own = {_norm(manifest_path), _norm(flock_path)}
    removable = {
        _norm(entry.path)
        for entry in entries
        if entry.action == "remove"
        and entry.kind in ("dir", "uv", "opencode")
        and entry.reason != "already absent"
    }
    staying = {
        _norm(entry.path)
        for entry in entries
        if entry.action == "keep"
        and entry.kind in ("dir", "uv", "opencode")
        and os.path.lexists(entry.path)
    }
    ordered = [
        entry for entry in entries
        if entry.kind == "dir" and entry.action == "remove" and entry.reason != "already absent"
    ]
    ordered.sort(key=lambda entry: len(Path(entry.path).parts), reverse=True)
    for entry in ordered:
        if entry.action != "remove":
            continue
        others = set(removable)
        others.discard(_norm(entry.path))
        if _dir_can_go(entry.path, ignore, recorded, set(others), write_roots, staying):
            continue
        entry.action = "keep"
        entry.reason = _dir_keep_reason(entry.path, ignore, others, own, write_roots)
        removable.discard(_norm(entry.path))
        staying.add(_norm(entry.path))


def _keep_symlinked_config(entries: list[Entry], write_roots: list[str]) -> None:
    """A config directory that is now a symlink is kept and named. The run continues."""
    config = os.path.normpath(str(Path(setup_plan._config_home()) / "a770-builder"))
    if not Path(config).is_symlink():
        return
    for entry in entries:
        if entry.action != "remove" or entry.reason == "already absent":
            continue
        ancestor = _symlink_below(entry.path, write_roots)
        if ancestor and os.path.normpath(ancestor) == config:
            entry.action = "keep"
            entry.reason = "not following a symlink"


def _apply(
    store: setup_apply.ManifestStore,
    entries: list[Entry],
    manifest_path: Path,
    flock_path: Path,
    created_flock: bool,
    write_roots: list[str],
    data_dir: str,
) -> None:
    doc = store.doc
    if _forget_recorded(store, entries):
        if store.path.is_file():
            store.flush()
    _apply_lines(store, entries, write_roots)
    for entry in entries:
        if entry.kind == "link" and entry.action == "remove":
            _unlink_if_present(entry, write_roots)
            doc["links"] = [item for item in doc["links"] if item.get("path") != entry.path]
            store.flush()
    for entry in entries:
        if entry.kind == "file" and entry.action == "remove" and _norm(entry.path) != _norm(str(flock_path)):
            _unlink_if_present(entry, write_roots)
            _drop_file(doc, entry.path)
            store.flush()
    _rmdir_pass(store, entries, write_roots, data_dir)
    flock_entry = next(
        (entry for entry in entries if entry.kind == "file" and _norm(entry.path) == _norm(str(flock_path))),
        None,
    )
    if flock_entry is not None and flock_entry.action == "remove":
        _unlink_if_present(flock_entry, write_roots)
        _drop_file(doc, flock_entry.path)
        if manifest_path.is_file():
            store.flush()
    elif created_flock and flock_path.is_file() and not flock_path.is_symlink():
        os.unlink(flock_path)
    _rmdir_pass(store, entries, write_roots, data_dir)
    removable_dirs = {
        _norm(entry.path)
        for entry in entries
        if entry.action == "remove" and entry.kind in ("dir", "uv", "opencode")
    }
    if _document_can_drop(doc, str(manifest_path), str(flock_path), write_roots, removable_dirs):
        # The lock is setup's own file. It must not keep the record or the data directory.
        if flock_path.is_file() and not flock_path.is_symlink():
            os.unlink(flock_path)
        if manifest_path.is_file() and not manifest_path.is_symlink():
            os.unlink(manifest_path)
        for entry in sorted(
            (item for item in entries if item.kind in ("dir", "uv", "opencode") and item.action == "remove"),
            key=lambda item: len(Path(item.path).parts),
            reverse=True,
        ):
            _rmdir_if_empty(entry.path, write_roots)


def _forget_recorded(store: setup_apply.ManifestStore, entries: list[Entry]) -> bool:
    dropped = False
    for entry in entries:
        if entry.kind == "backup" and entry.action in ("remove", "drop"):
            _drop_backup(store.doc, entry.path)
            dropped = True
            continue
        if entry.action != "drop":
            continue
        _drop_dir(store.doc, entry.path)
        dropped = True
    return dropped


def _apply_lines(store: setup_apply.ManifestStore, entries: list[Entry], write_roots: list[str]) -> None:
    by_path: dict[str, list[Entry]] = {}
    for entry in entries:
        if entry.kind == "lines" and entry.action == "remove":
            by_path.setdefault(entry.path, []).append(entry)
    for path, group in by_path.items():
        if group[0].reason != "already absent":
            _rewrite_without_lines(path, [entry.line for entry in group], write_roots)
        _drop_keys(store.doc, path, [entry.key for entry in group])
        store.flush()


def _rewrite_without_lines(path: str, lines: list[str], write_roots: list[str]) -> None:
    _refuse_escape(path, write_roots)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise UninstallError(
            f"could not update {path} ({exc}). Fix that file, then run uninstall again."
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UninstallError(
                f"refusing {path}: not a regular file. Fix that file, then run uninstall again."
            )
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        mode = stat.S_IMODE(st.st_mode)
    finally:
        os.close(fd)
    text = b"".join(chunks).decode("utf-8", errors="surrogateescape")
    raw_lines = text.splitlines(keepends=True)
    for line in lines:
        for index, raw in enumerate(raw_lines):
            if raw.rstrip("\r\n") == line:
                del raw_lines[index]
                break
    try:
        setup_apply._atomic_write_mode(Path(path), "".join(raw_lines).encode("utf-8"), mode)
    except OSError as exc:
        raise UninstallError(
            f"could not update {path} ({exc}). Fix that file, then run uninstall again."
        ) from exc


def _refuse_escape(path: str, write_roots: list[str], *, follow_leaf: bool = True) -> None:
    """Refuse a symlink that would take a removal outside the recorded tree.

    Parents are always checked. The final component is checked only when the
    caller would follow it. Unlinking a recorded link removes that symlink and
    does not follow it, so the leaf is allowed.
    """
    ancestor = _symlink_below(path, write_roots)
    if ancestor or (follow_leaf and Path(path).is_symlink()):
        where = f" at {ancestor}" if ancestor else ""
        raise UninstallError(
            f"refusing {path}: not following a symlink{where}. "
            "Replace that symlink with a real directory, then run uninstall again."
        )
    if not _inside_any(path, write_roots):
        raise UninstallError(
            f"refusing {path}: outside the directories uninstall may remove. "
            "Remove that path from the manifest, then run uninstall again."
        )


def _unlink_if_present(entry: Entry, write_roots: list[str]) -> None:
    if entry.reason == "already absent" or not os.path.lexists(entry.path):
        return
    if entry.kind == "file" and Path(entry.path).is_symlink():
        raise UninstallError(
            f"refusing {entry.path}: not following a symlink. "
            "Replace that symlink with a real directory, then run uninstall again."
        )
    _refuse_escape(entry.path, write_roots, follow_leaf=(entry.kind != "link"))
    try:
        os.unlink(entry.path)
    except OSError as exc:
        raise UninstallError(
            f"could not remove {entry.path} ({exc}). Fix that path, then run uninstall again."
        ) from exc


def _remove_or_forget_parent(store: setup_apply.ManifestStore, entry: Entry) -> None:
    """Remove a shared parent when the other removals left it empty.

    A parent that still holds something is forgotten. It is not listed and it
    does not keep the record. A symlink is not followed. Removal is ``os.rmdir``
    only. ``$HOME`` and anything above it is left in place.
    """
    path = entry.path
    if _at_or_above_home(path):
        return
    if Path(path).is_symlink() or not Path(path).is_dir():
        entry.action = "drop"
    else:
        try:
            os.rmdir(path)
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR):
                raise UninstallError(
                    f"could not remove {path} ({exc}). Fix that path, then run uninstall again."
                ) from exc
            entry.action = "drop"
    _drop_dir(store.doc, path)
    if store.path.is_file():
        store.flush()


def _rmdir_pass(
    store: setup_apply.ManifestStore,
    entries: list[Entry],
    write_roots: list[str],
    data_dir: str,
) -> None:
    pending = [
        entry for entry in entries
        if entry.kind in ("dir", "uv", "opencode") and entry.action == "remove"
    ]
    pending.sort(key=lambda entry: len(Path(entry.path).parts), reverse=True)
    # Owned directories first. A shared parent is removed only after those, so
    # os.rmdir sees it empty. It is never removed recursively, and never when
    # it is $HOME or a directory above $HOME.
    progress = True
    while progress:
        progress = False
        for entry in pending:
            if _shared_parent(entry.path, write_roots):
                continue
            if entry.path not in store.doc["directories"] and store.doc.get("uv_cache_dir") != entry.path and store.doc.get("opencode_dir") != entry.path:
                continue
            if not os.path.lexists(entry.path):
                _drop_dir(store.doc, entry.path)
                if store.path.is_file():
                    store.flush()
                progress = True
                continue
            if _at_or_above_home(entry.path):
                continue
            if entry.kind in ("uv", "opencode"):
                if not _strictly_inside(entry.path, data_dir):
                    raise UninstallError(
                        f"refusing {entry.path}: outside the data directory. "
                        "Leave that directory in place, then run uninstall again."
                    )
                _refuse_escape(entry.path, write_roots)
                _clear_tree(entry.path)
                _drop_dir(store.doc, entry.path)
                if store.path.is_file():
                    store.flush()
                progress = True
                continue
            _refuse_escape(entry.path, write_roots)
            try:
                os.rmdir(entry.path)
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    continue
                if exc.errno == errno.ENOTDIR:
                    raise UninstallError(
                        f"refusing {entry.path}: not following a symlink. "
                        "Replace that symlink with a real directory, then run uninstall again."
                    ) from exc
                raise UninstallError(
                    f"could not remove {entry.path} ({exc}). Fix that path, then run uninstall again."
                ) from exc
            _drop_dir(store.doc, entry.path)
            if store.path.is_file():
                store.flush()
            progress = True
    for entry in pending:
        if not _shared_parent(entry.path, write_roots):
            continue
        if entry.path not in store.doc["directories"] and store.doc.get("uv_cache_dir") != entry.path and store.doc.get("opencode_dir") != entry.path:
            continue
        if not os.path.lexists(entry.path):
            _drop_dir(store.doc, entry.path)
            if store.path.is_file():
                store.flush()
            continue
        if _at_or_above_home(entry.path):
            continue
        _remove_or_forget_parent(store, entry)


def _clear_tree(path: str) -> None:
    """Remove a real directory and what it contains. Never follow a symlink."""
    if Path(path).is_symlink() or not Path(path).is_dir():
        raise UninstallError(
            f"refusing {path}: not following a symlink. "
            "Replace that symlink with a real directory, then run uninstall again."
        )
    _clear_children(path)
    if Path(path).is_symlink():
        raise UninstallError(
            f"refusing {path}: not following a symlink. "
            "Replace that symlink with a real directory, then run uninstall again."
        )
    try:
        os.rmdir(path)
    except OSError as exc:
        raise UninstallError(
            f"could not remove {path} ({exc}). Fix that path, then run uninstall again."
        ) from exc


def _clear_children(path: str) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UninstallError(
                f"refusing {path}: not following a symlink ({exc}). "
                "Replace that symlink with a real directory, then run uninstall again."
            ) from exc
        if exc.errno in (errno.EACCES, errno.EPERM):
            step = "Fix the permissions, then run uninstall again."
        else:
            step = "Fix that path, then run uninstall again."
        raise UninstallError(f"could not clear {path} ({exc}). {step}") from exc
    try:
        names = os.listdir(fd)
        for name in names:
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError as exc:
                raise UninstallError(
                    f"could not remove {os.path.join(path, name)} ({exc}). "
                    "Fix that path, then run uninstall again."
                ) from exc
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                child = os.path.join(path, name)
                _clear_children(child)
                try:
                    os.rmdir(name, dir_fd=fd)
                except OSError as exc:
                    raise UninstallError(
                        f"could not remove {child} ({exc}). Fix that path, then run uninstall again."
                    ) from exc
            else:
                try:
                    os.unlink(name, dir_fd=fd)
                except OSError as exc:
                    raise UninstallError(
                        f"could not remove {os.path.join(path, name)} ({exc}). "
                        "Fix that path, then run uninstall again."
                    ) from exc
    finally:
        os.close(fd)


def _rmdir_if_empty(path: str, write_roots: list[str]) -> None:
    if not os.path.lexists(path) or Path(path).is_symlink() or _symlink_below(path, write_roots):
        return
    if _at_or_above_home(path):
        return
    if not _inside_any(path, write_roots):
        return
    try:
        os.rmdir(path)
    except OSError:
        return


def _document_can_drop(
    doc: dict[str, Any],
    manifest_path: str,
    flock_path: str,
    write_roots: list[str],
    removable_dirs: set[str],
) -> bool:
    if doc["files"] or doc["links"] or doc["backups"] or doc["engines"] or doc["builder_env_keys"]:
        return False
    if doc.get("opencode_dir") or doc.get("uv_cache_dir"):
        return False
    hashes = doc.get("file_hashes")
    if isinstance(hashes, dict) and hashes:
        return False
    lines = doc.get("builder_env_lines")
    if isinstance(lines, dict) and lines:
        return False
    for path in doc["directories"]:
        # A created directory we are not removing must stay recorded.
        if os.path.lexists(path) and _norm(path) not in removable_dirs:
            return False
    return all(
        _only_manifest_or_recorded(path, doc["directories"], manifest_path, flock_path, write_roots)
        for path in doc["directories"]
    )


def _only_manifest_or_recorded(
    path: str,
    recorded: list[str],
    manifest_path: str,
    flock_path: str,
    write_roots: list[str],
) -> bool:
    if not os.path.lexists(path):
        return True
    if Path(path).is_symlink() or not Path(path).is_dir():
        return False
    recorded_keys = _hold_keys({_norm(item) for item in recorded})
    own_keys = _hold_keys({_norm(manifest_path), _norm(flock_path)})
    children = _list_children(path, write_roots)
    if children is None:
        return False
    for child in children:
        if _held_in(child, own_keys):
            continue
        if _held_in(child, recorded_keys) and _only_manifest_or_recorded(
            child, recorded, manifest_path, flock_path, write_roots,
        ):
            continue
        return False
    return True


def _backup_present(doc: dict[str, Any]) -> bool:
    return any(os.path.lexists(item["path"]) for item in doc["backups"])


def _drop_backup(doc: dict[str, Any], path: str) -> None:
    doc["backups"] = [item for item in doc["backups"] if item.get("path") != path]


def _held_key(path: str) -> str:
    """Real path of the parent, plus the final name.

    A directory recorded through a symlinked parent uses the link path. A file is
    recorded by its real path. Emptiness compares those as one place. The final
    component is not followed, so a symlink child stays that symlink.
    """
    name = os.path.basename(path)
    parent = os.path.dirname(path)
    if not name or not parent:
        return _norm(path)
    try:
        return os.path.normpath(os.path.join(os.path.realpath(parent), name))
    except OSError:
        return _norm(path)


def _hold_keys(paths: set[str]) -> set[str]:
    keys: set[str] = set()
    for path in paths:
        keys.add(_norm(path))
        keys.add(_held_key(path))
    return keys


def _held_in(path: str, keys: set[str]) -> bool:
    return _norm(path) in keys or _held_key(path) in keys


def _drop_file(doc: dict[str, Any], path: str) -> None:
    doc["files"] = [item for item in doc["files"] if item != path]
    hashes = doc.get("file_hashes")
    if isinstance(hashes, dict):
        hashes.pop(path, None)
    keys = doc["builder_env_keys"]
    if path in keys:
        _drop_keys(doc, path, list(keys[path]))


def _drop_dir(doc: dict[str, Any], path: str) -> None:
    doc["directories"] = [item for item in doc["directories"] if item != path]
    if doc.get("uv_cache_dir") == path:
        doc["uv_cache_dir"] = None
    if doc.get("opencode_dir") == path:
        doc["opencode_dir"] = None


def _drop_keys(doc: dict[str, Any], path: str, keys: list[str]) -> None:
    current = list(doc["builder_env_keys"].get(path, []))
    bag = doc.get("builder_env_lines")
    stored = bag.get(path) if isinstance(bag, dict) else None
    aligned = isinstance(stored, list) and len(stored) == len(current)
    drop = set(keys)
    new_keys: list[str] = []
    new_lines: list[str] = []
    for index, key in enumerate(current):
        if key in drop:
            continue
        new_keys.append(key)
        if aligned:
            new_lines.append(stored[index])
    if new_keys:
        doc["builder_env_keys"][path] = new_keys
        if aligned and isinstance(bag, dict):
            bag[path] = new_lines
    else:
        doc["builder_env_keys"].pop(path, None)
        if isinstance(bag, dict):
            bag.pop(path, None)
            if not bag:
                doc.pop("builder_env_lines", None)


def _read_nofollow(path: str) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="surrogateescape")
    finally:
        os.close(fd)


def _norm(path: str) -> str:
    return os.path.normpath(path)


def _reason_directory_remains(
    path: str,
    manifest_path: str,
    flock_path: str,
    write_roots: list[str],
) -> str:
    """Why a directory is still on disk after this run."""
    children = _list_children(path, write_roots) or []
    own_keys = _hold_keys({_norm(manifest_path), _norm(flock_path)})
    left = [child for child in children if not _held_in(child, own_keys)]
    if children and not left:
        return "the record stays while something is kept"
    return "directory is not empty"


def _match_disk(
    entries: list[Entry],
    manifest_path: str,
    flock_path: str,
    write_roots: list[str],
) -> None:
    """Make a ``--yes`` report describe what this run left, not what it planned.

    A path stays under removed only when this run removed it and it is gone.
    A directory that is still there is kept with the reason it stayed, unless
    it is a shared parent, which is forgotten instead of listed.
    """
    for entry in entries:
        if entry.action != "remove":
            continue
        if entry.reason == "already absent":
            entry.action = "drop"
            continue
        if entry.kind not in ("dir", "uv", "opencode"):
            continue
        if not os.path.lexists(entry.path):
            continue
        if _shared_parent(entry.path, write_roots):
            entry.action = "drop"
            continue
        entry.action = "keep"
        entry.reason = _reason_directory_remains(entry.path, manifest_path, flock_path, write_roots)


def _render(entries: list[Entry], *, applied: bool, manifest_path: str, note: str = "") -> str:
    verb = "removed" if applied else "would remove"
    # A --yes run has already removed what it is going to remove. It is not a plan.
    title = "uninstalled" if applied else "uninstall plan"
    lines = [title, f"{verb}:"]
    removals = [entry for entry in entries if entry.action == "remove"]
    if not removals:
        lines.append("  (none)")
    for entry in removals:
        label = _label(entry)
        if entry.reason == "already absent":
            lines.append(f"  {label} (already absent)")
        else:
            lines.append(f"  {label}")
    lines.append("kept:")
    keeps = [entry for entry in entries if entry.action == "keep"]
    if not keeps:
        lines.append("  (none)")
    for entry in keeps:
        lines.append(f"  {_kept_line(entry)}")
    lines.extend(_closing(entries, manifest_path, applied=applied))
    if not applied:
        lines.append("nothing was removed")
    if note:
        lines.append(note)
    return "\n".join(lines) + "\n"


def _record_stays(entries: list[Entry]) -> bool:
    for entry in entries:
        if entry.action != "keep":
            continue
        if entry.kind == "image":
            continue
        if entry.kind == "engine" and entry.path == "engines":
            continue
        if entry.reason == "the record stays while something is kept":
            continue
        return True
    return False


def _closing(entries: list[Entry], manifest_path: str, *, applied: bool) -> list[str]:
    """What remains, and why the record stays. The kept list above already says why.

    After ``--yes``, the sentence follows the record file on disk.
    """
    stays = _record_stays(entries)
    changes = any(entry.action in ("remove", "drop") for entry in entries)
    exists = os.path.lexists(manifest_path)
    if applied:
        if exists:
            if stays or changes:
                return [f"The record file stays at {manifest_path} while anything is kept."]
            return ["nothing to do"]
        if changes:
            return ["Nothing setup created is left, except what the lines above name."]
        return ["nothing to do"]
    if stays:
        return [f"The record file stays at {manifest_path} while anything is kept."]
    if changes:
        return ["Nothing setup created is left, except what the lines above name."]
    return ["nothing to do"]


def _kept_line(entry: Entry) -> str:
    """One plain line. Do not repeat the same words in the label and the reason."""
    if entry.kind == "engine" and entry.path == "engines":
        return "engines are not removed"
    if entry.kind == "image":
        return "container images are not removed"
    return f"{_label(entry)} ({entry.reason})"


def _label(entry: Entry) -> str:
    if entry.kind == "lines":
        return f"{entry.path} key {entry.key}"
    return entry.path


def _busy(data_dir: Path) -> tuple[str | None, str]:
    """A refusal, and a note when containers could not be checked."""
    live = _live_server(data_dir)
    if live:
        return live, ""
    llama = _guard_alive("llama_pid_alive", data_dir / "logs" / "llamacpp-a770.pid", server=True)
    if llama:
        return llama, ""
    strata = _strata_busy(data_dir / "logs" / "strata-instance.json")
    if strata:
        return strata, ""
    docker, note = _docker_busy()
    if docker:
        return docker, ""
    run_lock = _run_lock_busy(data_dir / "logs" / "local-build.lock")
    if run_lock:
        return run_lock, note
    return _guard_alive("run_pid_alive", data_dir / "logs" / "run.pid", server=False), note


def _live_server(data_dir: Path) -> str | None:
    try:
        record = live_backend.peek(data_dir / "logs" / "live-backend.json", data_dir / "logs" / "llamacpp-a770.pid")
    except Exception as exc:
        return (
            f"could not read the live server record ({exc}). "
            "Fix that file, then run uninstall again."
        )
    if record:
        return "a server of this seat is running. Stop it with local-build.sh stop, then run uninstall again."
    return None


def _strata_busy(path: Path) -> str | None:
    try:
        state = strata_managed.read_state(path)
        if state is not None and strata_managed.occupied(state):
            return "a server of this seat is running. Stop it with local-build.sh stop, then run uninstall again."
    except Exception as exc:
        return (
            f"could not read the strata record ({exc}). "
            "Fix that file, then run uninstall again."
        )
    return None


def _docker_busy() -> tuple[str | None, str]:
    """Refuse only when docker answers and lists a container of this seat.

    A missing program, an empty docker command, or a docker that cannot be
    reached is a note. A host that only runs Strata has no docker.
    """
    unchecked = "containers could not be checked"
    docker = os.environ.get("A770B_DOCKER", "")
    compose = os.environ.get("A770B_COMPOSE_PROJECT", "")
    if not docker or not compose:
        return None, unchecked
    try:
        result = subprocess.run(
            [docker, "ps", "-q", "--filter", f"label=com.docker.compose.project={compose}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, unchecked
    if result.returncode != 0:
        return None, unchecked
    if result.stdout.strip():
        return (
            "a container of this seat is running. "
            "Stop it with local-build.sh stop, then run uninstall again.",
            "",
        )
    return None, ""


def _run_lock_busy(path: Path) -> str | None:
    if not os.path.lexists(path):
        return None
    if path.is_symlink():
        return (
            "a run holds the lock. "
            "Wait until it finishes, or run local-build.sh stop-run, then run uninstall again."
        )
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        return f"could not read the run lock ({exc}). Fix that file, then run uninstall again."
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return (
                "a run holds the lock. "
                "Wait until it finishes, or run local-build.sh stop-run, then run uninstall again."
            )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return (
                    "a run holds the lock. "
                    "Wait until it finishes, or run local-build.sh stop-run, then run uninstall again."
                )
            return f"could not read the run lock ({exc}). Fix that file, then run uninstall again."
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    return None


def _guard_alive(func: str, pidfile: Path, *, server: bool) -> str | None:
    if not os.path.lexists(pidfile):
        return None
    guard = Path(__file__).resolve().parent / "guard.sh"
    script = '. "$1"\n"$2" "$3"\n'
    try:
        result = subprocess.run(
            ["bash", "-c", script, "guard-helper", str(guard), func, str(pidfile)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"could not ask {func} ({exc}). Fix that check, then run uninstall again."
    if result.returncode == 0:
        if server:
            return (
                "a server of this seat is running. "
                "Stop it with local-build.sh stop, then run uninstall again."
            )
        return (
            "a run holds the lock. "
            "Wait until it finishes, or run local-build.sh stop-run, then run uninstall again."
        )
    if result.returncode == 1:
        return None
    return (
        f"could not ask {func} (exit {result.returncode}). "
        "Fix that check, then run uninstall again."
    )


if __name__ == "__main__":
    sys.exit(main())
