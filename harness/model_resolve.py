#!/usr/bin/env python3
"""Find a model under the working directories, then the storage directories.

`A770B_MODELS` and `A770B_MODEL_STORE` are colon-separated directory lists.
A colon that belongs to a path is not escaped: a path cannot contain `:`.
Empty segments are skipped. One working directory is that directory.

Search walks four levels below each directory, which is deep enough for a
Hugging Face `snapshots/<rev>/file` layout. Dot-prefixed names are skipped,
so a half-written download is not a model. The mount is the one configured
directory that holds the chosen file. A symlink below that directory must
stay inside it. A symlink among the directory's own parents is not an escape.
An absolute path is judged by its path as written, before any link is
followed. A file outside the configured directories is mounted as that file,
and each shard of a split GGUF is mounted as its own file. The parent
directory of such a file is not a mount.
"""

from __future__ import annotations

import argparse
import contextvars
import json
import os
import re
import sys
import tempfile
from pathlib import Path

SCAN_DEPTH = 4
SHARD_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$")
# One listing walks each configured directory once. locate and scan_configured
# reuse that walk while the token is set, and walk again when it is not, so a
# later command still sees a file added after the previous listing.
_LISTING_INDEX: contextvars.ContextVar = contextvars.ContextVar(
    "listing_index", default=None,
)
_NO_RELABEL = frozenset({"nfs", "nfs4", "cifs", "smb3", "9p"})
_STRATA_FIELDS = ("exe", "cwd", "tokenizer")


class ResolveError(Exception):
    """The model cannot be used. The message names the fix."""


class Found:
    """A candidate path and the configured directory it was found in."""

    def __init__(self, path: str, root: str | None, root_index: int, priority: int, rel: str):
        self.path = path
        self.root = root
        self.root_index = root_index
        self.priority = priority
        self.rel = rel

    def sort_key(self):
        return (self.root_index, self.priority, self.rel)


def split_dirs(value: str | None) -> list[str]:
    """Colon-separated directories, with empty segments left out."""
    if not value:
        return []
    return [part for part in value.split(":") if part]


def _inside(root_real: str, candidate: str) -> bool:
    root_real = os.path.abspath(root_real)
    candidate = os.path.abspath(candidate)
    if candidate == root_real:
        return True
    try:
        return os.path.commonpath([root_real, candidate]) == root_real
    except ValueError:
        return False


def _boundary(root: str) -> str:
    if os.path.exists(root):
        return os.path.realpath(root)
    return os.path.abspath(root)


def _under_root(root: str, path: str) -> bool:
    if os.path.exists(path):
        candidate = os.path.realpath(path)
    else:
        candidate = os.path.abspath(path)
    return _inside(_boundary(root), candidate)


def iter_roots(models: str | None, store: str | None):
    """Working directories, then storage directories, without repeating a real path."""
    seen: set[str] = set()
    index = 0
    pairs = [("working", part) for part in split_dirs(models)]
    pairs += [("store", part) for part in split_dirs(store)]
    for kind, raw in pairs:
        real = os.path.realpath(raw) if os.path.isdir(raw) else None
        if real is not None:
            if real in seen:
                continue
            seen.add(real)
        yield index, kind, raw, real
        index += 1


def path_place(path: str, models: str | None, store: str | None) -> str:
    """Where a real path sits: working, store, or outside every configured root."""
    real = os.path.realpath(path)
    for _index, kind, _raw, root_real in iter_roots(models, store):
        if not root_real:
            continue
        if real == root_real or real.startswith(root_real + os.sep):
            return kind
    return "outside"


def working_dirs_present(models: str | None) -> bool:
    """True only when every working directory exists. An empty list is absent."""
    parts = split_dirs(models)
    return bool(parts) and all(os.path.isdir(part) for part in parts)


def _is_model_dir_from_names(
    path: str, name: str, names: list[str], root_real: str | None = None,
) -> bool:
    if name.lower().endswith(".strata") or "config.json" in names:
        return True
    if any(item.endswith(".safetensors") for item in names):
        return True
    for item in names:
        if not item.lower().endswith(".strata"):
            continue
        marker = os.path.join(path, item)
        if (root_real is None or _inside(root_real, os.path.realpath(marker))) and os.path.isfile(marker):
            return True
    if "native_experts.txt" in names:
        marker = os.path.join(path, "native_experts.txt")
        if (root_real is None or _inside(root_real, os.path.realpath(marker))) and os.path.isfile(marker):
            return True
    if "pack" not in names:
        return False
    marker = os.path.join(path, "pack", "native_experts.txt")
    if root_real is not None and not _inside(root_real, os.path.realpath(marker)):
        return False
    return os.path.isfile(marker)


def _is_model_dir(path: str, root_real: str | None = None) -> bool:
    name = os.path.basename(path.rstrip(os.sep))
    if name.lower().endswith(".strata"):
        return True
    try:
        names = os.listdir(path)
    except OSError:
        return False
    return _is_model_dir_from_names(path, name, names, root_real)


def _reject_control(value: str, label: str) -> None:
    if "\t" in value or "\n" in value or "\r" in value:
        raise ResolveError(f"{label} contains a tab or newline")


def _settings(models: str | None, store: str | None) -> tuple[str, str]:
    if models is None:
        models = os.environ.get("A770B_MODELS", "")
    if store is None:
        store = os.environ.get("A770B_MODEL_STORE", "")
    return models, store


def _digest_ok(piece: str) -> bool:
    return len(piece) == 64 and all(ch in "0123456789abcdef" for ch in piece)


def _sha256_fix() -> str:
    return (
        "A770B_MODEL_SHA256 must be colon-separated 64-character sha256 hex digests; "
        "unset it or correct it"
    )


def _expected(extra: list[str] | None, notes: list[str] | None = None) -> set[str]:
    """Digests from the environment and from `--sha256`.

    A bad `A770B_MODEL_SHA256` is ignored, with a note that names the fix, so one
    bad value does not fail every lookup. A bad `--sha256` is that one command
    and still fails.
    """
    env_parts = [piece.strip().lower() for piece in os.environ.get("A770B_MODEL_SHA256", "").split(":") if piece.strip()]
    if any(not _digest_ok(piece) for piece in env_parts):
        if notes is not None:
            notes.append(_sha256_fix() + ". This lookup ignores it.")
        env_parts = []
    cli = [piece.strip().lower() for piece in (extra or []) if piece.strip()]
    if any(not _digest_ok(piece) for piece in cli):
        raise ResolveError(_sha256_fix())
    return set(env_parts + cli)


def _cache_file() -> Path | None:
    """The hash cache, or None when the data directory is not there to write into."""
    data = os.environ.get("A770B_DATA") or ""
    if not data or not os.path.isdir(data):
        return None
    return Path(data) / "model-hashes.json"


def _file_shas(path: str) -> set[str]:
    from engine_evidence import model_weight_hashes

    rows = model_weight_hashes(Path(path), _cache_file())
    return {str(row["sha256"]) for row in rows}


def _rel_to(root: str, path: str) -> str:
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    return "" if rel == "." else rel


def _add_unique(found: list[Found], cand: Found, seen: set[str]) -> None:
    key = os.path.abspath(cand.path)
    if key in seen:
        return
    seen.add(key)
    found.append(cand)


def _search_root(root: str, root_index: int, name: str, found: list[Found], seen: set[str]) -> None:
    root_real = os.path.realpath(root)
    exact = os.path.join(root, name)
    if os.path.lexists(exact) and _under_root(root, exact):
        _add_unique(
            found,
            Found(exact, root, root_index, 0, _rel_to(root, exact) or name),
            seen,
        )
    if os.sep in name:
        return
    visited: set[str] = set()

    def walk(directory: str, depth: int) -> None:
        if depth > SCAN_DEPTH:
            return
        real = os.path.realpath(directory)
        if real in visited or not _inside(root_real, real):
            return
        visited.add(real)
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            link_outside = False
            if entry.is_symlink():
                link_outside = not _inside(root_real, os.path.realpath(entry.path))
            try:
                is_dir = entry.is_dir(follow_symlinks=True)
            except OSError:
                is_dir = False
            if entry.name == name and not link_outside:
                take = not is_dir or _is_model_dir(entry.path, root_real)
                if take:
                    _add_unique(
                        found,
                        Found(entry.path, root, root_index, 1, _rel_to(root, entry.path)),
                        seen,
                    )
            if link_outside or not is_dir:
                continue
            walk(entry.path, depth + 1)

    walk(root, 0)


def _choose(found: list[Found], expected: set[str], notes: list[str]) -> Found:
    ordered = sorted(found, key=lambda cand: cand.sort_key())
    if len(ordered) == 1:
        chosen = ordered[0]
        if expected:
            try:
                digest = _file_shas(chosen.path)
            except OSError as exc:
                notes.append(f"could not hash {chosen.path}: {exc}")
                digest = set()
            if digest and not digest & expected:
                notes.append(
                    f"model {chosen.path} does not match the expected sha256; "
                    "using it because it is the only copy"
                )
        return chosen
    if not expected:
        return ordered[0]
    matched: list[Found] = []
    for cand in ordered:
        try:
            digest = _file_shas(cand.path)
        except OSError as exc:
            notes.append(f"could not hash {cand.path}: {exc}")
            continue
        if digest & expected:
            matched.append(cand)
    if matched:
        return sorted(matched, key=lambda cand: cand.sort_key())[0]
    notes.append("no copy matched the expected sha256; using the first directory in the list")
    return ordered[0]


def _strata_note(path: str) -> str:
    if not path.endswith(".strata.json") or not os.path.isfile(path):
        return ""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return f"strata config {path} could not be read as JSON"
    if not isinstance(doc, dict):
        return f"strata config {path} is not a JSON object"
    bad = []
    for key in _STRATA_FIELDS:
        if key not in doc:
            continue
        value = doc[key]
        if not isinstance(value, str) or not os.path.isabs(value):
            bad.append(key)
    if not bad:
        return ""
    return f"strata config {path} has a non-absolute {', '.join(bad)}"


def _lexically_inside(root: str, path: str) -> bool:
    """True when `path` is `root` or a path under it, without following links."""
    try:
        rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    except ValueError:
        return False
    return rel == "." or (rel != ".." and not rel.startswith(".." + os.sep))


def _finish(chosen: Found, notes: list[str]) -> Found:
    note = _strata_note(chosen.path)
    if note:
        notes.append(note)
    return chosen


def _fallback(models: str, store: str, name: str) -> Found:
    """A missing name stays joined to the first configured directory."""
    parts = split_dirs(models) or split_dirs(store)
    first = parts[0] if parts else ""
    fallback = os.path.join(first, name) if first else name
    if first and not _lexically_inside(first, fallback):
        raise ResolveError(
            f"{fallback} leaves {first}. "
            "Keep the model inside that directory, or set "
            "A770B_<PROFILE>_MODEL to an absolute path."
        )
    return Found(fallback, first or None, 0, 0, name)


class _ListingIndex:
    """Names and model paths from one walk of the directories a listing was given."""

    def __init__(self, models: str, store: str):
        self.models = models
        self.store = store
        self.by_root: dict[str, list[tuple[str, str, str]]] = {}
        self.scan_paths: list[str] = []

    def add_name(self, root_real: str, path: str, rel: str) -> None:
        self.by_root.setdefault(root_real, []).append((os.path.basename(path), path, rel))

    def hits(self, root_real: str, name: str, raw: str, root_index: int) -> list[Found]:
        found: list[Found] = []
        seen: set[str] = set()
        for base, path, rel in self.by_root.get(root_real, []):
            if base != name:
                continue
            _add_unique(found, Found(path, raw, root_index, 1, rel), seen)
        return found


def _index_active(models: str, store: str) -> _ListingIndex | None:
    index = _LISTING_INDEX.get()
    if index is None or index.models != models or index.store != store:
        return None
    return index


def _walk_for_index(root: str, index: _ListingIndex) -> None:
    """Record name hits and the scan_tree paths in one walk.

    A model directory is a scan hit and is not scanned inside, matching
    scan_tree. The name index still descends into it, because a profile can
    name a file that sits inside that directory.
    """
    root_real = os.path.realpath(root)
    visited: set[str] = set()

    def walk(directory: str, depth: int, under_model: bool) -> None:
        if depth > SCAN_DEPTH:
            return
        real = os.path.realpath(directory)
        if real in visited or not _inside(root_real, real):
            return
        visited.add(real)
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_symlink() and not _inside(root_real, os.path.realpath(entry.path)):
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=True)
            except OSError:
                continue
            if is_dir:
                try:
                    names = os.listdir(entry.path)
                except OSError:
                    continue
                model_dir = _is_model_dir_from_names(entry.path, entry.name, names, root_real)
                if model_dir and not under_model:
                    index.scan_paths.append(entry.path)
                if model_dir:
                    # A plain directory is not a name hit. A model directory is.
                    index.add_name(root_real, entry.path, _rel_to(root, entry.path))
                if model_dir:
                    walk(entry.path, depth + 1, True)
                else:
                    walk(entry.path, depth + 1, under_model)
                continue
            if not entry.is_file(follow_symlinks=True):
                continue
            index.add_name(root_real, entry.path, _rel_to(root, entry.path))
            if under_model:
                continue
            if not (entry.name.endswith(".strata.json") or entry.name.endswith(".gguf")):
                continue
            match = SHARD_RE.search(entry.name)
            if not match or int(match.group(1)) == 1:
                index.scan_paths.append(entry.path)

    walk(root, 0, False)


def push_listing_index(models: str | None, store: str | None):
    """Walk once. locate and scan_configured reuse it until pop_listing_index."""
    models, store = _settings(models, store)
    index = _ListingIndex(models, store)
    seen: set[str] = set()
    for _index, _kind, raw, real in iter_roots(models, store):
        if real is None or real in seen:
            continue
        seen.add(real)
        index.by_root.setdefault(real, [])
        _walk_for_index(raw, index)
    return _LISTING_INDEX.set(index)


def pop_listing_index(token) -> None:
    _LISTING_INDEX.reset(token)


def _first_contained(models: str, store: str, name: str, notes: list[str]) -> Found | None:
    """The first directory that holds `name`, without reading a later directory.

    An exact `directory/name` is enough. A later directory, including a network
    store, is not opened after that hit. With no exact path, the walk stops at
    the first directory that contains a copy. A symlink that leaves its own
    directory is not a hit, so a later copy in another configured directory can
    be used.
    """
    seen: set[str] = set()
    index = 0
    pairs = [("working", part) for part in split_dirs(models)]
    pairs += [("store", part) for part in split_dirs(store)]
    for _kind, raw in pairs:
        if not os.path.isdir(raw):
            index += 1
            continue
        real = os.path.realpath(raw)
        if real in seen:
            index += 1
            continue
        seen.add(real)
        exact = os.path.join(raw, name)
        if os.path.lexists(exact) and _under_root(raw, exact):
            rel = _rel_to(raw, exact) or name
            return _finish(Found(exact, raw, index, 0, rel), notes)
        if os.sep not in name:
            cached = _index_active(models, store)
            if cached is not None:
                # The exact path was already missed. The index is that one walk,
                # so a nested copy is taken from it and this root is not walked again.
                hits = cached.hits(real, name, raw, index)
                if hits:
                    return _finish(_choose(hits, set(), notes), notes)
            else:
                found: list[Found] = []
                _search_root(raw, index, name, found, set())
                if found:
                    return _finish(_choose(found, set(), notes), notes)
        index += 1
    return None


def locate(
    name: str,
    models: str | None = None,
    store: str | None = None,
    expected: set[str] | None = None,
    notes: list[str] | None = None,
) -> Found:
    """The path serve should open. A missing name stays joined to the first directory."""
    _reject_control(name, "model name")
    if not name:
        raise ResolveError("model name is empty")
    notes = notes if notes is not None else []
    models, store = _settings(models, store)
    if os.path.isabs(name):
        return Found(name, None, -1, 0, os.path.basename(name))
    expected = expected or set()
    if not expected:
        chosen = _first_contained(models, store, name, notes)
        if chosen is not None:
            return chosen
        return _fallback(models, store, name)
    found: list[Found] = []
    seen: set[str] = set()
    roots = list(iter_roots(models, store))
    for index, _kind, raw, real in roots:
        if real is None:
            continue
        _search_root(raw, index, name, found, seen)
    if found:
        return _finish(_choose(found, expected, notes), notes)
    return _fallback(models, store, name)


def resolve_name(
    name: str,
    models: str | None = None,
    store: str | None = None,
    expected: set[str] | None = None,
) -> str:
    """Path lookup. A symlink that leaves its directory is returned, not refused.

    The refusal belongs to the container mount. Doctor, report and Strata read
    the path as the user.
    """
    notes: list[str] = []
    if expected is None:
        expected = _expected(None, notes)
    found = locate(name, models, store, expected, notes)
    for note in notes:
        print(note, file=sys.stderr)
    # An escaping symlink is refused when a container would mount it. Host
    # lookups (doctor, report, Strata) read as the user and do not refuse.
    return found.path


def _escape_message(link: str, root: str, *, named_absolute: bool) -> str:
    """Say how to name a file whose symlink leaves the mounted directory.

    A relative name can be replaced with an absolute path. The caller who
    already passed an absolute path is told to use the link target.
    """
    if named_absolute:
        try:
            target = os.path.realpath(link)
        except OSError:
            target = ""
        if target:
            return (
                f"symlink {link} points outside {root}. "
                f"Use the link target {target}."
            )
        return f"symlink {link} points outside {root}. Use the link target."
    return (
        f"symlink {link} points outside {root}. "
        "Keep the target inside that directory, or set "
        "A770B_<PROFILE>_MODEL to an absolute path."
    )


def _escape_under(directory: str, root_real: str, visited: set[str]) -> str | None:
    real = os.path.realpath(directory)
    if real in visited or not _inside(root_real, real):
        return directory if not _inside(root_real, real) else None
    visited.add(real)
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return None
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            target = os.path.realpath(entry.path)
            if not _inside(root_real, target):
                return entry.path
        try:
            is_dir = entry.is_dir(follow_symlinks=True)
        except OSError:
            continue
        if is_dir:
            bad = _escape_under(entry.path, root_real, visited)
            if bad:
                return bad
    return None


def _escape_link(path: str, root: str) -> str | None:
    """The first symlink strictly below `root` whose target leaves that root.

    Parents of the configured directory are not checked. On an ostree host
    `/home` is a symlink, and the models directory may itself sit under a link.
    Those links do not widen what the container mounts.
    """
    if not os.path.lexists(path):
        return None
    root_real = _boundary(root)
    if not _lexically_inside(root, path):
        candidate = os.path.realpath(path) if os.path.exists(path) else os.path.abspath(path)
        if not _inside(root_real, candidate):
            return path
        return None
    current = os.path.abspath(root)
    rel = os.path.relpath(os.path.abspath(path), current)
    if rel not in (".", ""):
        for part in rel.split(os.sep):
            if part in ("", "."):
                continue
            current = os.path.join(current, part)
            if not os.path.lexists(current):
                return None
            if os.path.islink(current) and not _inside(root_real, os.path.realpath(current)):
                return current
    if os.path.isdir(path):
        return _escape_under(path, root_real, set())
    return None


def _unescape_mount(text: str) -> str:
    def octet(match: re.Match[str]) -> str:
        return chr(int(match.group(1), 8))

    return re.sub(r"\\([0-7]{3})", octet, text)


def _iter_mounts(mountinfo_text: str):
    for line in mountinfo_text.splitlines():
        if " - " not in line:
            continue
        left, right = line.split(" - ", 1)
        fields = left.split()
        if len(fields) < 5:
            continue
        kind = right.split()[0] if right.split() else ""
        yield _unescape_mount(fields[4]), kind


def _covers(parent: str, child: str) -> bool:
    if child == parent:
        return True
    base = parent.rstrip(os.sep)
    if not base:
        return child.startswith(os.sep)
    return child.startswith(base + os.sep)


def _mount_path(path: str) -> str:
    if os.path.exists(path):
        return os.path.realpath(path)
    return os.path.abspath(path)


def _no_relabel_fs(kind: str) -> bool:
    return kind in _NO_RELABEL or kind == "fuse" or kind.startswith("fuse.")


def _mountinfo_text(explicit: str | None) -> str | None:
    """The mount table passed by the caller, or `/proc/self/mountinfo`.

    Nothing is read from the environment. A leaked path there must not decide
    whether Docker relabels a mount.
    """
    if explicit is not None:
        return explicit
    try:
        return Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except OSError:
        return None


def fstype_of(path: str, mountinfo_text: str) -> str:
    """Filesystem type of the longest mount point that contains `path`."""
    real = _mount_path(path)
    best = ""
    best_type = ""
    for mount_point, kind in _iter_mounts(mountinfo_text):
        if _covers(mount_point, real) and len(mount_point) >= len(best):
            best = mount_point
            best_type = kind
    return best_type


def volume_opts(path: str, mountinfo_text: str | None = None) -> str:
    """`ro,z` so SELinux can read the mount, or `ro` when a filesystem cannot relabel.

    `ro` is used when `path` is on nfs, nfs4, cifs, smb3, 9p or fuse, and when
    any of those is mounted inside `path`. Relabelling the parent would reach
    that nested mount.
    """
    text = _mountinfo_text(mountinfo_text)
    if text is None:
        return "ro,z"
    real = _mount_path(path)
    for mount_point, kind in _iter_mounts(text):
        if not _no_relabel_fs(kind):
            continue
        if _covers(mount_point, real) or _covers(real, mount_point):
            return "ro"
    return "ro,z"


def _lexical_holding(path: str, models: str, store: str) -> str | None:
    """The configured directory that contains `path` as written.

    Links are not followed. An escaping symlink under a configured directory
    stays that directory's mount, and the escape check then refuses it.
    """
    for _index, _kind, raw, real in iter_roots(models, store):
        if real is None:
            continue
        if _lexically_inside(raw, path):
            return raw
    return None


def _home_relation(directory: str) -> str:
    """`home` when `directory` is $HOME, `ancestor` when $HOME is inside it."""
    home = os.environ.get("HOME", "")
    if not home:
        return ""
    home_abs = os.path.abspath(home)
    dir_abs = os.path.abspath(directory)
    if dir_abs == home_abs:
        return "home"
    if _lexically_inside(dir_abs, home_abs):
        return "ancestor"
    if os.path.exists(home) and os.path.exists(directory):
        home_real = os.path.realpath(home)
        dir_real = os.path.realpath(directory)
        if dir_real == home_real:
            return "home"
        if _inside(dir_real, home_real):
            return "ancestor"
    return ""


def _nested_mount_point(path: str, text: str | None) -> str | None:
    """A mount point strictly inside `path`, or None."""
    if not text:
        return None
    real = _mount_path(path)
    found = ""
    for mount_point, _kind in _iter_mounts(text):
        if mount_point == real or mount_point == os.sep:
            continue
        if _covers(real, mount_point) and len(mount_point) > len(found):
            found = mount_point
    return found or None


def _explicit_dir_volume(path: str, mountinfo_text: str | None) -> tuple[str, str]:
    """Volume options for a directory the user named, and the note that says so.

    `$HOME`, a directory that contains `$HOME`, and a directory with another
    filesystem mounted inside it are not relabelled.
    """
    shown = os.path.abspath(path)
    kind = _home_relation(shown)
    if kind == "home":
        return "ro", f"mounted {shown} without z, because this directory is the home directory."
    if kind == "ancestor":
        return "ro", (
            f"mounted {shown} without z, because this directory contains the home directory."
        )
    nested = _nested_mount_point(shown, _mountinfo_text(mountinfo_text))
    if nested:
        return "ro", f"mounted {shown} without z, because {nested} is mounted inside it."
    opts = volume_opts(shown, mountinfo_text)
    if opts == "ro":
        return "ro", f"mounted {shown} without z, because this filesystem cannot relabel."
    return opts, f"mounted {shown}."


def _shard_set(primary: str) -> list[str]:
    """The split-GGUF files beside `primary`, or just `primary`."""
    base = os.path.basename(primary)
    match = SHARD_RE.search(base)
    names = [primary]
    if match:
        total = int(match.group(2))
        prefix = base[: match.start()]
        directory = os.path.dirname(primary)
        names = [
            os.path.join(directory, f"{prefix}-{number:05d}-of-{total:05d}.gguf")
            for number in range(1, total + 1)
        ]
    chosen: list[str] = []
    for item in names:
        if item == primary or (os.path.lexists(item) and not os.path.isdir(item)):
            chosen.append(item)
    if primary not in chosen:
        chosen.insert(0, primary)
    return chosen


def _file_binds(path: str, mountinfo_text: str | None) -> list[dict[str, str]]:
    """One read-only bind per file. The parent directory is not a bind."""
    primary = os.path.abspath(path)
    rows: list[dict[str, str]] = []
    for item in _shard_set(primary):
        volume = volume_opts(item, mountinfo_text)
        _reject_control(item, "model file")
        rows.append(
            {
                "source": item,
                "target": "/models/" + os.path.basename(item),
                "volume": volume,
            }
        )
    return rows


def _files_note(rows: list[dict[str, str]]) -> str:
    parts = []
    for row in rows:
        mark = "with z" if row["volume"].endswith("z") else "without z"
        parts.append(f"{row['source']} ({mark})")
    return f"mounted {', '.join(parts)}. The parent directory is not mounted."


def _refuse_override_directory(path: Path) -> None:
    """A directory at the override path is not a file compose can read.

    Replacing it would raise from the interpreter. The message names the
    directory and the next command instead.
    """
    if path.is_dir() and not path.is_symlink():
        raise ResolveError(
            f"{path} is a directory, so the shard override cannot be written. "
            "Remove that directory and run the serve or bench command again."
        )


def write_bind_override(dest: str, encoded: list[str]) -> None:
    """Write the compose override that bind-mounts shard files, or remove it.

    The envelope already bind-mounts the first file. Each remaining value is
    `source`, `target`, `volume` separated by the record separator.
    """
    path = Path(dest)
    _refuse_override_directory(path)
    if path.is_symlink():
        path.unlink()
    volumes: list[dict] = []
    for item in encoded:
        parts = item.split("\x1e")
        if len(parts) != 3:
            raise ResolveError("a shard bind is missing its container path")
        source, target, volume = parts
        _reject_control(source, "shard")
        _reject_control(target, "shard")
        if not source or not target.startswith("/models/"):
            raise ResolveError("a shard bind is not a file under /models")
        entry: dict = {
            "type": "bind",
            "source": source,
            "target": target,
            "read_only": True,
        }
        if volume.endswith("z"):
            entry["bind"] = {"selinux": "z"}
        volumes.append(entry)
    if not volumes:
        if path.exists():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"services": {"llama": {"volumes": volumes}}}
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _container_rel(mount: str, resolved: str) -> str:
    rel = _rel_to(mount, resolved)
    if not rel or rel.startswith(".." + os.sep) or rel == "..":
        return os.path.basename(resolved.rstrip(os.sep))
    return rel


def _llama_container(name: str, resolved: str, mount: str) -> str:
    if not os.path.isabs(name) and os.sep in name:
        return "/models/" + os.path.basename(name.rstrip(os.sep))
    return "/models/" + _container_rel(mount, resolved)


def _sglang_binding(resolved: str, holding: str | None, mount: str) -> dict[str, str]:
    """Bind the model itself, widening only to cover a symlink that stays in `holding`."""
    if not os.path.exists(resolved):
        base = os.path.basename(resolved.rstrip(os.sep)) or "model"
        return {"mount": resolved, "container": "/models/" + base, "at": ""}
    root_real = _boundary(holding or mount)
    # Keep a symlink's own path. realpath() would follow it into blobs and the
    # snapshot directory would no longer be inside the mount.
    place = os.path.abspath(resolved)
    if os.path.isdir(resolved) and not os.path.islink(resolved):
        bound = os.path.realpath(resolved)
        place = bound
    else:
        parent = os.path.dirname(place)
        bound = os.path.realpath(parent) if os.path.exists(parent) else parent
    outside: list[str] = []
    if os.path.isdir(resolved):
        _targets_outside_model(resolved, root_real, bound, outside, set())
    elif os.path.islink(resolved):
        target = os.path.realpath(resolved)
        if _inside(root_real, target) and not _inside(bound, target):
            outside.append(target)
    if not outside:
        base = os.path.basename(resolved.rstrip(os.sep))
        return {"mount": resolved, "container": "/models/" + base, "at": ""}
    ancestor = os.path.commonpath([place, *outside])
    if not _inside(root_real, os.path.realpath(ancestor) if os.path.exists(ancestor) else ancestor):
        ancestor = root_real
    rel_mount = os.path.relpath(os.path.realpath(ancestor) if os.path.exists(ancestor) else ancestor, root_real)
    widened = holding if rel_mount in (".", "") else os.path.join(holding or mount, rel_mount)
    rel_model = os.path.relpath(place, ancestor if os.path.isabs(ancestor) else os.path.abspath(ancestor))
    if rel_model == ".":
        container = "/models"
    else:
        container = "/models/" + rel_model
    # The spec replaces the whole `target:options` text, so :ro stays on the mount
    # and the default in the envelope can keep its model-name target.
    return {"mount": widened, "container": container, "at": "/models:ro"}


def _targets_outside_model(
    directory: str, root_real: str, model_bound: str, outside: list[str], visited: set[str]
) -> None:
    real = os.path.realpath(directory)
    if real in visited or not _inside(root_real, real):
        return
    visited.add(real)
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if not entry.is_symlink():
            try:
                if entry.is_dir(follow_symlinks=False):
                    _targets_outside_model(entry.path, root_real, model_bound, outside, visited)
            except OSError:
                continue
            continue
        target = os.path.realpath(entry.path)
        if _inside(root_real, target) and not _inside(model_bound, target):
            outside.append(target)
        if _inside(root_real, target):
            try:
                if entry.is_dir(follow_symlinks=True):
                    _targets_outside_model(entry.path, root_real, model_bound, outside, visited)
            except OSError:
                continue


def _root_mount_message() -> str:
    return (
        "the container mount would be the filesystem root. "
        "Put the file in a dedicated directory and set "
        "A770B_<PROFILE>_MODEL to a path inside that directory."
    )


def resolve_mount(
    name: str,
    engine: str = "",
    models: str | None = None,
    store: str | None = None,
    mountinfo_text: str | None = None,
    sha256: list[str] | None = None,
) -> dict[str, str | list[str]]:
    """Mount, volume options and the path the container opens for this model."""
    _reject_control(name, "model name")
    if not name:
        raise ResolveError("model name is empty")
    notes: list[str] = []
    models, store = _settings(models, store)
    expected = _expected(sha256, notes)
    explicit_outside = False
    file_bind = False
    binds: list[dict[str, str]] = []
    if os.path.isabs(name):
        resolved = name
        holding = _lexical_holding(resolved, models, store)
        if holding is not None:
            # The path as written is under a configured directory. Keep that
            # directory, including when the path is a symlink resolve_name
            # returned. realpath() would follow the link and miss the directory.
            mount = holding
            if os.path.isdir(mount):
                link = _escape_link(resolved, holding)
                if link:
                    raise ResolveError(
                        _escape_message(link, holding, named_absolute=True)
                    )
            if not _under_root(holding, resolved) and os.path.lexists(resolved):
                raise ResolveError(
                    _escape_message(resolved, holding, named_absolute=True)
                )
        else:
            explicit_outside = True
            resolved_abs = os.path.abspath(resolved)
            if os.path.isdir(resolved):
                mount = resolved_abs
            else:
                file_bind = True
                mount = resolved_abs
        note = _strata_note(resolved)
        if note:
            notes.append(note)
    else:
        found = locate(name, models, store, expected, notes)
        resolved = found.path
        if not found.root:
            raise ResolveError(
                "A770B_MODELS is empty. Set it to the directory that holds the model."
            )
        mount = found.root
        if os.path.isdir(mount):
            link = _escape_link(resolved, mount)
            if link:
                raise ResolveError(
                    _escape_message(link, mount, named_absolute=False)
                )
        if not _under_root(mount, resolved) and os.path.lexists(resolved):
            raise ResolveError(
                _escape_message(resolved, mount, named_absolute=False)
            )
    mount_target = "/models"
    bound: dict[str, str] = {}
    if file_bind:
        rows = _file_binds(resolved, mountinfo_text)
        mount = rows[0]["source"]
        volume = rows[0]["volume"]
        container = rows[0]["target"]
        mount_target = container
        binds = rows[1:]
        notes.append(_files_note(rows))
    else:
        if os.path.abspath(mount) == os.sep:
            raise ResolveError(_root_mount_message())
        if explicit_outside and engine == "sglang":
            base = os.path.basename(str(mount).rstrip(os.sep)) or "model"
            container = "/models/" + base
        elif engine == "sglang":
            bound = _sglang_binding(resolved, _lexical_holding(resolved, models, store), mount)
            mount = str(bound["mount"])
            container = str(bound["container"])
        elif engine == "vllm":
            container = "/models/" + _container_rel(mount, resolved)
        else:
            container = _llama_container(name, resolved, mount)
        if os.path.abspath(mount) == os.sep:
            raise ResolveError(_root_mount_message())
        if explicit_outside:
            volume, dir_note = _explicit_dir_volume(str(mount), mountinfo_text)
            notes.append(dir_note)
        else:
            volume = volume_opts(mount, mountinfo_text)
    for note in list(notes):
        _reject_control(note, "resolve note")
    result: dict[str, str | list[str] | list[dict[str, str]]] = {
        "resolved": resolved,
        "mount": mount,
        "volume": volume,
        "container": container,
        "mount_target": mount_target,
        "notes": notes,
    }
    if binds:
        result["binds"] = binds
    if engine == "sglang":
        result["sglang_dir"] = mount
        result["sglang_name"] = os.path.basename(str(mount).rstrip(os.sep)) or "model"
        if file_bind or explicit_outside:
            result["sglang_at"] = f"{container}:{volume}"
        elif bound.get("at"):
            result["sglang_at"] = str(bound["at"])
    for key, value in result.items():
        if isinstance(value, str):
            _reject_control(value, key)
    return result


def scan_tree(root: str) -> list[str]:
    """Model files and model directories under one directory. A split GGUF counts once.

    A directory symlink whose target leaves this directory is not walked, so a
    weight outside the configured directory is not reported as present.
    """
    found: list[str] = []
    visited: set[str] = set()
    if not root or not os.path.isdir(root):
        return found
    root_real = os.path.realpath(root)

    def walk(directory: str, depth: int) -> None:
        real = os.path.realpath(directory)
        if real in visited or depth > SCAN_DEPTH or not _inside(root_real, real):
            return
        visited.add(real)
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_symlink() and not _inside(root_real, os.path.realpath(entry.path)):
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=True)
            except OSError:
                continue
            if is_dir:
                try:
                    names = os.listdir(entry.path)
                except OSError:
                    continue
                if _is_model_dir_from_names(entry.path, entry.name, names, root_real):
                    found.append(entry.path)
                else:
                    walk(entry.path, depth + 1)
            elif entry.is_file(follow_symlinks=True) and (
                entry.name.endswith(".strata.json") or entry.name.endswith(".gguf")
            ):
                match = SHARD_RE.search(entry.name)
                if not match or int(match.group(1)) == 1:
                    found.append(entry.path)

    walk(root, 0)
    return found


def scan_configured(models: str | None = None, store: str | None = None) -> list[str]:
    """Scan every existing working directory, then every existing storage directory."""
    models, store = _settings(models, store)
    cached = _index_active(models, store)
    if cached is not None:
        return list(cached.scan_paths)
    found: list[str] = []
    seen: set[str] = set()
    for _index, _kind, raw, real in iter_roots(models, store):
        if real is None:
            continue
        for path in scan_tree(raw):
            key = os.path.realpath(path)
            if key in seen:
                continue
            seen.add(key)
            found.append(path)
    return found


def _emit(rows: list[tuple[str, str]]) -> None:
    for key, value in rows:
        _reject_control(value, key)
        sys.stdout.write(f"{key}\t{value}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="model_resolve")
    sub = parser.add_subparsers(dest="cmd", required=True)
    path = sub.add_parser("path")
    path.add_argument("--name", required=True)
    path.add_argument("--sha256", action="append", default=[])
    mounted = sub.add_parser("resolve")
    mounted.add_argument("--name", required=True)
    mounted.add_argument("--engine", default="")
    mounted.add_argument("--sha256", action="append", default=[])
    extra = sub.add_parser("binds")
    extra.add_argument("--out", required=True)
    extra.add_argument("encoded", nargs="*")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "binds":
            write_bind_override(args.out, list(args.encoded))
            return 0
        if args.cmd == "path":
            digest_notes: list[str] = []
            print(resolve_name(args.name, expected=_expected(args.sha256, digest_notes)))
            for note in digest_notes:
                print(note, file=sys.stderr)
            return 0
        spec = resolve_mount(args.name, args.engine, sha256=args.sha256)
    except ResolveError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    notes = spec.pop("notes")
    binds = spec.pop("binds", [])
    rows = [
        ("resolved", str(spec["resolved"])),
        ("mount", str(spec["mount"])),
        ("volume", str(spec["volume"])),
        ("container", str(spec["container"])),
        ("mount_target", str(spec["mount_target"])),
    ]
    for bind in binds:
        rows.append(
            ("bind", "\x1e".join((bind["source"], bind["target"], bind["volume"])))
        )
    for key in ("sglang_dir", "sglang_name", "sglang_at"):
        if key in spec:
            rows.append((key, str(spec[key])))
    for note in notes:
        rows.append(("note", str(note)))
    try:
        _emit(rows)
    except ResolveError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


# One definition, in profiles.py. `profiles env` must not import this module:
# a scratch copy of the registry tools does not include it.
from profiles import profile_env_name as profile_env_name  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
