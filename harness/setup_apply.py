#!/usr/bin/env python3
"""Apply the setup plan safely without overwriting existing configuration.

Preflight runs read-only and refuses with exit 2 before any write or flock
creation. Every newly created resource—including `setup.flock` when created by
setup—updates `$A770B_DATA/setup-manifest.json` atomically, including a sha256
for each file setup writes. A later `uninstall` removes a recorded file only
when that hash still matches, and removes a recorded directory only when it
is empty, including a parent emptied because this run removed what it held.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any

import cards
import engine_build
import engine_state
import model_resolve
import setup_plan

MANIFEST_SCHEMA = 1
MANIFEST_NAME = "setup-manifest.json"
FLOCK_NAME = "setup.flock"
# Absent on manifests written before hashes existed. An unknown other key still fails.
_OPTIONAL_MANIFEST_KEYS = frozenset({"file_hashes", "builder_env_lines"})

_BACKEND_COMPOSE_ENV: dict[str, tuple[str, str, str] | None] = {
    "vulkan": ("compose/a770-vulkan.env", "compose/a770-vulkan.env.example", "A770B_LLAMA_IMAGE"),
    "sycl": ("compose/a770-sycl.env", "compose/a770-sycl.env.example", "A770B_LLAMA_IMAGE"),
    "vllm": ("compose/vllm.env", "compose/vllm.env.example", "A770B_VLLM_IMAGE"),
    "sglang": ("compose/b70-sglang.env", "compose/b70-sglang.env.example", "A770B_SGLANG_IMAGE"),
    "strata": None,
}

_ENV_ASSIGN_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_BY_PATH_NODE_RES = {
    "card": re.compile(
        r"^pci-[0-9a-fA-F]{4,}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]-card$"
    ),
    "render": re.compile(
        r"^pci-[0-9a-fA-F]{4,}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]-render$"
    ),
}
_DRM_NODE_RES = {
    "card": re.compile(r"^card\d+$"),
    "render": re.compile(r"^renderD\d+$"),
}


class ManifestError(Exception):
    """Raised when an existing setup-manifest.json cannot be parsed or validated."""


class ApplyStepError(Exception):
    """Raised when a mutating step fails after changes began."""

    def __init__(self, step_name: str, detail: str) -> None:
        self.step_name = step_name
        super().__init__(detail)


def _empty_manifest() -> dict[str, Any]:
    return {
        "schema": MANIFEST_SCHEMA,
        "files": [],
        "directories": [],
        "links": [],
        "backups": [],
        "builder_env_keys": {},
        "engines": [],
        "opencode_dir": None,
        "uv_cache_dir": None,
    }


def _validate_manifest_doc(doc: Any, path: Path) -> None:
    if not isinstance(doc, dict):
        raise ManifestError(f"{path}: manifest must be a JSON object")
    expected_keys = set(_empty_manifest())
    extra = set(doc) - expected_keys - _OPTIONAL_MANIFEST_KEYS
    if extra:
        raise ManifestError(f"{path}: unknown manifest key {sorted(extra)[0]!r}")
    missing = expected_keys - set(doc)
    if missing:
        raise ManifestError(f"{path}: missing manifest key {sorted(missing)[0]!r}")
    schema = doc.get("schema")
    if isinstance(schema, bool) or schema != MANIFEST_SCHEMA:
        raise ManifestError(f"{path}: schema must be {MANIFEST_SCHEMA}")
    for list_key in ("files", "directories"):
        val = doc.get(list_key)
        if not isinstance(val, list) or any(not isinstance(x, str) or not x for x in val):
            raise ManifestError(f"{path}: {list_key} must be a list of non-empty strings")
    for obj_key, f1, f2 in (
        ("links", "path", "target"),
        ("backups", "path", "of"),
        ("engines", "recipe", "build_id"),
    ):
        val = doc.get(obj_key)
        if not isinstance(val, list):
            raise ManifestError(f"{path}: {obj_key} must be a list")
        for item in val:
            if (
                not isinstance(item, dict)
                or set(item) != {f1, f2}
                or not isinstance(item.get(f1), str)
                or not item[f1]
                or not isinstance(item.get(f2), str)
                or not item[f2]
            ):
                raise ManifestError(f"{path}: {obj_key} entries must have non-empty {f1} and {f2}")
    bek = doc.get("builder_env_keys")
    if not isinstance(bek, dict):
        raise ManifestError(f"{path}: builder_env_keys must be an object")
    for k, v in bek.items():
        if (
            not isinstance(k, str)
            or not k
            or not isinstance(v, list)
            or any(not isinstance(item, str) or not item for item in v)
        ):
            raise ManifestError(f"{path}: builder_env_keys[{k!r}] must be a list of strings")
    for opt_key in ("opencode_dir", "uv_cache_dir"):
        val = doc.get(opt_key)
        if val is not None and (not isinstance(val, str) or not val):
            raise ManifestError(f"{path}: {opt_key} must be null or a non-empty string")
    _validate_optional_string_map(doc, path, "file_hashes", _is_sha256_hex)
    _validate_optional_string_map(doc, path, "builder_env_lines", None)


def _is_sha256_hex(value: str) -> bool:
    return len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _validate_optional_string_map(doc: dict, path: Path, key: str, item_ok) -> None:
    """Check an optional path → list-or-hash map. A missing key is valid."""
    if key not in doc:
        return
    val = doc[key]
    if not isinstance(val, dict):
        raise ManifestError(f"{path}: {key} must be an object")
    for map_key, map_val in val.items():
        if not isinstance(map_key, str) or not map_key:
            raise ManifestError(f"{path}: {key} keys must be non-empty strings")
        if key == "file_hashes":
            if not isinstance(map_val, str) or item_ok is None or not item_ok(map_val):
                raise ManifestError(f"{path}: {key}[{map_key!r}] must be a lowercase sha256")
            continue
        if (
            not isinstance(map_val, list)
            or any(not isinstance(item, str) or not item for item in map_val)
        ):
            raise ManifestError(f"{path}: {key}[{map_key!r}] must be a list of non-empty strings")


def _file_key(path: str) -> str:
    """One path for one file. A symlinked parent must not split the record."""
    return os.path.realpath(path)


def file_sha256(path: str) -> str | None:
    """sha256 of a regular file. A symlink or unreadable path returns None.

    O_NOFOLLOW refuses to hash a file by walking out through a symlink.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None
    finally:
        os.close(fd)


def read_manifest(path: Path) -> dict[str, Any] | None:
    """Read and validate setup-manifest.json without following symlinks."""
    if not os.path.lexists(path):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        detail = "refusing symlink manifest" if exc.errno == errno.ELOOP else str(exc)
        raise ManifestError(
            f"{path} cannot be read ({detail}). Fix or remove {path} before running setup --apply --yes."
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ManifestError(
                f"{path} is not a regular file. Remove or replace it before running setup --apply --yes."
            )
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
    except OSError as exc:
        raise ManifestError(
            f"{path} cannot be read ({exc}). Fix or remove {path} before running setup --apply --yes."
        ) from exc
    finally:
        os.close(fd)
    try:
        doc = engine_state._strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, engine_state._DuplicateKeyError) as exc:
        raise ManifestError(
            f"{path} cannot be parsed ({exc}). Fix or remove {path} before running setup --apply --yes."
        ) from exc
    _validate_manifest_doc(doc, path)
    return doc


class ManifestStore:
    """In-memory manifest that merges with prior runs and flushes atomically on every change.

    Recorded directories (including shared parents such as ~/.config when created
    by setup) are removed by a later uninstall only if empty.
    """

    def __init__(self, path: Path, existing: dict[str, Any] | None) -> None:
        self.path = path
        self.doc = copy.deepcopy(existing) if existing is not None else _empty_manifest()
        self.this_run: list[str] = []

    def _flush(self) -> None:
        engine_state._atomic_write_json(self.path, self.doc)

    def flush(self) -> None:
        """Write the current document. Uninstall calls this after each removal."""
        self._flush()

    def record_dirs(self, dirs: list[str]) -> None:
        added = False
        for d in dirs:
            if d not in self.doc["directories"]:
                self.doc["directories"].append(d)
                self.this_run.append(f"created directory {d}")
                added = True
        if added:
            self._flush()

    def record_file(self, path: str) -> None:
        path = _file_key(path)
        new = path not in self.doc["files"]
        if new:
            self.doc["files"].append(path)
            self.this_run.append(f"created file {path}")
        changed = self._store_hash(path)
        if new or changed:
            self._flush()

    def note_written(self, path: str, before: str | None = None) -> None:
        """Refresh the sha256 only when the bytes before this rewrite still match.

        ``before`` is the sha256 of the file immediately before setup rewrote it.
        A path setup did not record is left alone. A file with no recorded hash
        never gains one here. A mismatch drops the hash, so uninstall keeps the
        file. An unchanged hash does not rewrite the manifest.
        """
        path = _file_key(path)
        if path not in self.doc["files"]:
            return
        hashes = self.doc.get("file_hashes")
        if not isinstance(hashes, dict):
            return
        recorded = hashes.get(path)
        if not isinstance(recorded, str) or not recorded:
            return
        if before != recorded:
            self._drop_hash(path)
            return
        digest = file_sha256(path)
        if digest is None or digest == recorded:
            if digest is None:
                self._drop_hash(path)
            return
        hashes[path] = digest
        self._flush()

    def _drop_hash(self, path: str) -> None:
        hashes = self.doc.get("file_hashes")
        if not isinstance(hashes, dict) or path not in hashes:
            return
        hashes.pop(path, None)
        self._flush()

    def _store_hash(self, path: str) -> bool:
        digest = file_sha256(path)
        if digest is None:
            return False
        hashes = self.doc.get("file_hashes")
        if not isinstance(hashes, dict):
            hashes = {}
            self.doc["file_hashes"] = hashes
        if hashes.get(path) == digest:
            return False
        hashes[path] = digest
        return True

    def record_link(self, path: str, target: str) -> None:
        entry = {"path": path, "target": target}
        if entry not in self.doc["links"]:
            self.doc["links"].append(entry)
            self.this_run.append(f"created link {path} -> {target}")
            self._flush()

    def record_backup(self, bak_path: str, of_path: str) -> None:
        entry = {"path": bak_path, "of": of_path}
        if entry not in self.doc["backups"]:
            self.doc["backups"].append(entry)
            self.this_run.append(f"created backup {bak_path}")
            self._flush()

    def record_builder_env_keys(
        self,
        file_path: str,
        keys: list[str],
        lines: list[str] | None = None,
    ) -> None:
        """Record keys appended to a builder.env that existed before setup.

        `lines` are the exact assignment lines, without a trailing newline.
        They are stored only when the stored list stays aligned with the keys.
        An older manifest that already has keys and no lines is left that way,
        so uninstall keeps those lines instead of guessing their bytes.
        """
        if not keys:
            return
        file_path = _file_key(file_path)
        cur = self.doc["builder_env_keys"].setdefault(file_path, [])
        added_at: list[int] = []
        for index, key in enumerate(keys):
            if key not in cur:
                cur.append(key)
                added_at.append(index)
        if not added_at:
            return
        added = [keys[index] for index in added_at]
        self.this_run.append(f"added keys {', '.join(added)} to {file_path}")
        prior_count = len(cur) - len(added_at)
        aligned = (
            lines is not None
            and len(lines) == len(keys)
            and all(isinstance(lines[index], str) and lines[index] for index in added_at)
        )
        if aligned:
            bag = self.doc.get("builder_env_lines")
            fresh = [lines[index] for index in added_at]
            if bag is None:
                if prior_count == 0:
                    self.doc["builder_env_lines"] = {file_path: fresh}
            elif isinstance(bag, dict):
                stored = bag.get(file_path)
                if stored is None and prior_count == 0:
                    bag[file_path] = fresh
                elif isinstance(stored, list) and len(stored) == prior_count:
                    stored.extend(fresh)
        self._flush()

    def record_engine(self, recipe: str, build_id: str) -> None:
        entry = {"recipe": recipe, "build_id": build_id}
        if entry not in self.doc["engines"]:
            self.doc["engines"].append(entry)
            self.this_run.append(f"built engine {recipe} ({build_id})")
            self._flush()

    def record_opencode_dir(self, path: str) -> None:
        if self.doc["opencode_dir"] is None:
            self.doc["opencode_dir"] = path
            self.this_run.append(f"installed OpenCode in {path}")
            self._flush()

    def record_uv_cache_dir(self, path: str) -> None:
        if self.doc["uv_cache_dir"] is None:
            self.doc["uv_cache_dir"] = path
            self.this_run.append(f"created uv cache in {path}")
            self._flush()


def _is_regular_or_link_to_regular(path: Path) -> tuple[bool, str]:
    """True when path does not exist yet or resolves to a readable regular file."""
    if not os.path.lexists(path):
        return True, ""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False, f"{path} is a dangling symlink. Remove or repair it before running setup --apply --yes."
    except OSError as exc:
        return False, f"{path} cannot be inspected ({exc}). Fix permissions before running setup --apply --yes."
    if not stat.S_ISREG(st.st_mode):
        return False, f"{path} is not a regular file. Move or remove it before running setup --apply --yes."
    if not os.access(path, os.R_OK):
        return False, f"{path} is not readable. Check file permissions before running setup --apply --yes."
    return True, ""


def _paths_overlap(path_a: str, path_b: str) -> bool:
    """True when canonical resolved absolute paths are equal, or either contains the other."""
    if not (setup_plan._is_resolved_abs_path(path_a) and setup_plan._is_resolved_abs_path(path_b)):
        return False
    ra = os.path.realpath(path_a)
    rb = os.path.realpath(path_b)
    if ra == rb or ra == "/" or rb == "/":
        return True
    try:
        common = os.path.commonpath([ra, rb])
    except ValueError:
        return False
    return common == ra or common == rb


def _resolved_overlap_path(raw: str, data_dir: str) -> str | None:
    """Expand raw with data_dir; return it only when resolved and absolute."""
    if not raw:
        return None
    expanded = setup_plan._expand_env_vars(raw, data_dir)
    return expanded if setup_plan._is_resolved_abs_path(expanded) else None


def _missing_dirs(target: Path) -> list[Path]:
    """Missing directories from shallowest to deepest needed to create target."""
    chain: list[Path] = []
    cur = target
    while True:
        if os.path.lexists(cur):
            break
        chain.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    chain.reverse()
    return chain


def _mkdir_track(target: Path) -> list[str]:
    """Create missing directories top-down and return the newly created paths."""
    created: list[str] = []
    for part in _missing_dirs(target):
        try:
            part.mkdir(exist_ok=False)
        except FileExistsError:
            if part.is_symlink() or not part.is_dir():
                raise
            continue
        created.append(str(part))
    return created


def _atomic_write_mode(path: Path, payload: bytes, mode: int) -> None:
    """Atomically write payload to path (which must not be a symlink) preserving mode."""
    if path.parent.is_symlink():
        raise OSError(f"refusing symlink parent directory {path.parent}")
    if path.is_symlink():
        raise OSError(f"refusing symlink target {path}")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.tmp.",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            os.chmod(tmp_path, mode)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if path.is_symlink():
            raise OSError(f"refusing symlink target {path}")
        os.replace(tmp_path, path)
        tmp_path = None
        engine_state._fsync_dir(path.parent)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _create_unique_backup(target: Path, orig_bytes: bytes, mode: int) -> Path:
    """Create a unique sibling backup with O_CREAT|O_EXCL so earlier backups stay intact."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    counter = 0
    while True:
        suffix = f".bak.{stamp}" if counter == 0 else f".bak.{stamp}.{counter}"
        candidate = target.parent / f"{target.name}{suffix}"
        try:
            fd = os.open(str(candidate), flags, mode)
        except FileExistsError:
            counter += 1
            continue
        try:
            view = memoryview(orig_bytes)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(candidate, mode)
        engine_state._fsync_dir(target.parent)
        return candidate


def _canonical_data_dir(path: Path) -> Path:
    """Resolve a symlinked data directory to its target directory without dereferencing plain directories."""
    if path.is_symlink() and path.is_dir():
        return Path(os.path.realpath(path))
    return path


def _recipe_needs_git(name: str, rec: dict[str, Any], data_dir: Path) -> bool:
    if rec.get("build_mode") in ("dockerfile", "host_checkout"):
        return True
    try:
        bplan = engine_build._resolve_build_plan(name, rec, build_arg=None, data_dir=data_dir)
    except (engine_build.EngineBuildError, engine_state.EngineStateError, KeyError):
        return False
    return bplan.action.startswith("source build") or bplan.action.startswith("resolve HEAD")


def _tool_fix_hint(tool: str, plan: dict[str, Any]) -> str:
    pkg_lines = [
        line
        for line in plan.get("package_commands", [])
        if line != "These commands are printed, never executed."
    ]
    if tool in ("uv", "uvx"):
        return f"install uv >= {setup_plan.uv_min_text()} (see docs/src/prerequisites.md)"
    if pkg_lines:
        return "; ".join(pkg_lines)
    return f"install {tool} (see docs/src/prerequisites.md)"


def _effective_val(
    name: str,
    project_values: dict[str, str],
    user_values: dict[str, str],
    per_mode_dicts: list[dict[str, str]] | None = None,
) -> str:
    """Resolve effective value across env, per-mode files, user file, project file."""
    return setup_plan._env_or_file(name, [project_values, user_values, *(per_mode_dicts or [])], "") or ""


_edit_target_for = setup_plan._edit_target_for


def _is_by_path_drm_node(value: str, kind: str) -> bool:
    """True when value is an absolute .../by-path/pci-<bdf>-<kind> path."""
    if not value or not os.path.isabs(value):
        return False
    p = Path(value)
    pattern = _BY_PATH_NODE_RES.get(kind)
    return pattern is not None and p.parent.name == "by-path" and pattern.fullmatch(p.name) is not None


def _is_drm_device_node(value: str, kind: str) -> bool:
    """True when value is an absolute .../card<N> or .../renderD<N> path."""
    if not value or not os.path.isabs(value):
        return False
    p = Path(value)
    pattern = _DRM_NODE_RES.get(kind)
    return pattern is not None and p.parent != Path("/") and pattern.fullmatch(p.name) is not None


def _resolve_drm_device_node(link: Path | None, kind: str) -> str | None:
    """Resolve a by-path DRM symlink to an existing .../card<N> or .../renderD<N> path."""
    if link is None:
        return None
    resolved = os.path.realpath(str(link))
    if not os.path.exists(resolved) or not _is_drm_device_node(resolved, kind):
        return None
    return resolved


def _compose_env_card_mismatches(
    dest: Path,
    backend: str,
    eff_card: str,
    card_link: Path | None,
    render_link: Path | None,
) -> list[tuple[str, str, str]]:
    """Return (var, current, expected) for kept compose env card lines differing from eff_card."""
    if not eff_card:
        return []
    checks: list[tuple[str, str | None, str, bool]] = [
        ("A770B_DRM_CARD", str(card_link) if card_link is not None else None, "card", True),
        ("A770B_DRM_RENDER", str(render_link) if render_link is not None else None, "render", True),
    ]
    if backend == "sglang":
        checks.extend(
            [
                ("A770B_SGLANG_CARD_NODE", _resolve_drm_device_node(card_link, "card"), "card", False),
                ("A770B_SGLANG_RENDER_NODE", _resolve_drm_device_node(render_link, "render"), "render", False),
            ]
        )
    mismatches: list[tuple[str, str, str]] = []
    for var, expected, kind, is_by_path in checks:
        if expected is None:
            continue
        current = engine_state.read_compose_env_var(dest, var).strip()
        matches_shape = (
            _is_by_path_drm_node(current, kind)
            if is_by_path
            else _is_drm_device_node(current, kind)
        )
        if matches_shape and os.path.normpath(current) != os.path.normpath(expected):
            mismatches.append((var, current, expected))
    return mismatches


def compose_env_targets(
    engines: list[str],
    recipes: dict[str, dict[str, Any]],
) -> list[tuple[str, str, str, str]]:
    """Return deduplicated (env_rel, ex_rel, image_var, backend) for chosen engines."""
    targets: list[tuple[str, str, str, str]] = []
    seen_env: set[str] = set()
    for name in engines:
        rec = recipes.get(name) or {}
        backend = rec.get("backend") or ""
        mapping = _BACKEND_COMPOSE_ENV.get(backend)
        if mapping is None:
            continue
        env_rel, ex_rel, image_var = mapping
        if env_rel not in seen_env:
            seen_env.add(env_rel)
            targets.append((env_rel, ex_rel, image_var, backend))
    return targets


def _vllm_env_needs_by_path_update(
    project: str,
    compose_targets: list[str],
    managed_files: set[str],
) -> bool:
    """True when compose/vllm.env is chosen, setup-managed, and has an empty A770B_BY_PATH_DIR."""
    vllm_env = Path(project) / "compose" / "vllm.env"
    if (
        "compose/vllm.env" not in compose_targets
        or not os.path.lexists(vllm_env)
        or str(vllm_env) not in managed_files
    ):
        return False
    if vllm_env.is_file():
        _vex, _vks, vvals = setup_plan._read_env_keys(vllm_env)
        if (vvals.get("A770B_BY_PATH_DIR") or "").strip():
            return False
    return True


def plan_compose_actions(
    engines_preselected: bool,
    engines: list[str],
    recipes: dict[str, dict[str, Any]],
    project: str,
    data_dir: str | Path,
) -> dict[str, Any]:
    """Compute which compose env files and vLLM by-path work apply would do."""
    if not engines_preselected:
        return {
            "needed": False,
            "to_create": [],
            "existing": [],
            "needs_by_path": False,
        }
    targets = compose_env_targets(engines, recipes)
    if not targets:
        return {
            "needed": False,
            "to_create": [],
            "existing": [],
            "needs_by_path": False,
        }
    target_rels = [env_rel for env_rel, *_ in targets]
    to_create = [rel for rel in target_rels if not os.path.lexists(Path(project) / rel)]
    existing = [rel for rel in target_rels if os.path.lexists(Path(project) / rel)]
    has_vllm = any(backend == "vllm" for *_, backend in targets)
    managed_files: set[str] = set()
    if data_dir and has_vllm and "compose/vllm.env" in existing:
        try:
            manifest = read_manifest(_canonical_data_dir(Path(data_dir)) / MANIFEST_NAME)
        except (ManifestError, OSError):
            manifest = None
        managed_files = set((manifest or {}).get("files") or [])
    needs_by_path = has_vllm and (
        "compose/vllm.env" in to_create
        or _vllm_env_needs_by_path_update(project, target_rels, managed_files)
    )
    return {
        "needed": True,
        "to_create": to_create,
        "existing": existing,
        "needs_by_path": needs_by_path,
    }


def _quote_compose_env_value(value: str) -> str | None:
    """Quote a value for Docker Compose .env, or return None if Compose cannot represent it."""
    if not value or any(ch in value for ch in ("\n", "\r", "\0", ":")):
        return None
    if not any(ch in value for ch in (" ", "\t", "'", '"', "$", "`", "#", "\\")):
        return value
    if "'" not in value:
        return f"'{value}'"
    if not any(ch in value for ch in ('"', "$", "\\", "`")):
        return f'"{value}"'
    return None


def _check_writable_target_dir(
    path: Path,
    label: str,
    *,
    reject_symlink_leaf: bool = True,
) -> str | None:
    """Return a refusal message when `path` (or its existing ancestor) is not a writable directory."""
    if os.path.lexists(path):
        if reject_symlink_leaf and path.is_symlink():
            return f"{label} ({path}) is a symlink, which is refused."
        if not path.is_dir():
            return f"{label} ({path}) exists and is not a directory."
        if not os.access(path, os.W_OK | os.X_OK):
            return f"{label} ({path}) is not writable. Fix permissions before running setup --apply --yes."
        return None
    cur = path.parent
    while cur != cur.parent and not os.path.lexists(cur):
        cur = cur.parent
    if os.path.lexists(cur):
        if not cur.is_dir():
            return f"{label} parent ({cur}) exists and is not a directory."
        if not os.access(cur, os.W_OK | os.X_OK):
            return f"{label} parent ({cur}) is not writable. Fix permissions before running setup --apply --yes."
    return None


def _run_preflight(
    parsed: dict[str, Any],
    plan: dict[str, Any],
    *,
    project: str,
    user_path: Path,
    project_path: Path,
    user_exists: bool,
    project_exists: bool,
    user_values: dict[str, str],
    project_values: dict[str, str],
    per_mode_files: list[tuple[Path, bool, dict[str, str]]],
    data_dir: str,
) -> tuple[bool, list[str]]:
    """Run every refusal check before creating any file, directory, or flock."""
    errors: list[str] = []
    per_mode_dicts = [vals for _p, _ex, vals in per_mode_files if vals]
    existing_manifest: dict[str, Any] | None = None

    if plan["host"]["root"]:
        errors.append("running as root is refused. Re-run setup --apply --yes as your normal user account.")

    real_data_path: Path | None = None
    if not setup_plan._is_resolved_abs_path(data_dir):
        errors.append(
            f"A770B_DATA must resolve to an absolute path without unexpanded variables (got {data_dir!r}). Set A770B_DATA to an absolute directory."
        )
    else:
        data_path = Path(data_dir)
        if os.path.lexists(data_path):
            if data_path.is_symlink() and not data_path.is_dir():
                if os.path.exists(data_path):
                    errors.append(
                        f"A770B_DATA ({data_path}) is a symlink to a non-directory. Point A770B_DATA at a directory."
                    )
                else:
                    errors.append(
                        f"A770B_DATA ({data_path}) is a dangling symlink. Point A770B_DATA at an existing directory."
                    )
            elif not data_path.is_dir():
                errors.append(f"A770B_DATA ({data_path}) exists and is not a directory. Remove it or set A770B_DATA elsewhere.")
            else:
                real_data_path = _canonical_data_dir(data_path)
                if not os.access(real_data_path, os.W_OK | os.X_OK):
                    errors.append(f"A770B_DATA ({data_path}) is not writable. Fix permissions before running setup --apply --yes.")
                flock_path = real_data_path / FLOCK_NAME
                if os.path.lexists(flock_path):
                    lstat = os.lstat(flock_path)
                    if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISREG(lstat.st_mode):
                        errors.append(f"{flock_path} is not a regular file. Remove it before running setup --apply --yes.")
                    elif not os.access(flock_path, os.R_OK | os.W_OK):
                        errors.append(f"{flock_path} is not readable/writable. Fix permissions before running setup --apply --yes.")
                try:
                    existing_manifest = read_manifest(real_data_path / MANIFEST_NAME)
                except ManifestError as exc:
                    errors.append(str(exc))
        else:
            real_data_path = data_path
            err = _check_writable_target_dir(data_path, "A770B_DATA", reject_symlink_leaf=False)
            if err:
                errors.append(err)

    env_paths_to_check = [user_path, project_path] + [p for p, _ex, _v in per_mode_files]
    for env_path in env_paths_to_check:
        ok, msg = _is_regular_or_link_to_regular(env_path)
        if not ok:
            errors.append(msg)
    if os.path.lexists(user_path.parent) and not user_path.parent.is_dir():
        errors.append(f"{user_path.parent} exists and is not a directory. Fix or move it before running setup --apply --yes.")
    errors.extend(plan["config"].get("env_errors") or [])

    env_plan = setup_plan.plan_builder_env_changes(
        parsed,
        plan["card"],
        project=project,
        user_path=user_path,
        project_path=project_path,
        user_exists=user_exists,
        project_exists=project_exists,
        user_values=user_values,
        project_values=project_values,
        per_mode_files=per_mode_files,
    )
    if env_plan["added_pairs"]:
        if os.path.lexists(user_path):
            target = Path(os.path.realpath(user_path))
            if os.path.isfile(target) and (not os.access(target, os.W_OK) or not os.access(target.parent, os.W_OK | os.X_OK)):
                errors.append(
                    f"{target} (or its directory {target.parent}) is not writable. Fix permissions before running setup --apply --yes."
                )
        else:
            err = _check_writable_target_dir(user_path.parent, str(user_path.parent), reject_symlink_leaf=True)
            if err:
                errors.append(err)

    # Refuse when A770B_SEAT (from --seat-repo, file, or default) overlaps A770B_REFUSE.
    expanded_data = data_dir if setup_plan._is_resolved_abs_path(data_dir) else ""
    seat_candidates: list[str] = []
    raw_seats: list[str] = []
    if plan["config"]["seat_repo"]["path"]:
        raw_seats.append(plan["config"]["seat_repo"]["path"])
    for vals in (project_values, user_values, *per_mode_dicts):
        val = vals.get("A770B_SEAT")
        if val:
            raw_seats.append(val)
    for raw_seat in raw_seats:
        resolved_seat = _resolved_overlap_path(raw_seat, expanded_data)
        if resolved_seat and resolved_seat not in seat_candidates:
            seat_candidates.append(resolved_seat)

    refuse_candidates: list[str] = []
    raw_refuses = [row["path"] for row in plan["config"]["refuse"]]
    for vals in (project_values, user_values, *per_mode_dicts):
        raw_ref = vals.get("A770B_REFUSE")
        if raw_ref:
            expanded_ref = setup_plan._expand_env_vars(raw_ref, expanded_data)
            raw_refuses.extend(model_resolve.split_dirs(expanded_ref))
    for raw_ref in raw_refuses:
        resolved_ref = _resolved_overlap_path(raw_ref, expanded_data)
        if resolved_ref and resolved_ref not in refuse_candidates:
            refuse_candidates.append(resolved_ref)

    overlap_reported = False
    for seat_p in seat_candidates:
        for ref_p in refuse_candidates:
            if _paths_overlap(seat_p, ref_p):
                errors.append(
                    f"A770B_SEAT ({os.path.realpath(seat_p)}) overlaps A770B_REFUSE ({os.path.realpath(ref_p)}). "
                    "Pass a standalone --seat-repo outside A770B_REFUSE or update A770B_REFUSE."
                )
                overlap_reported = True
                break
        if overlap_reported:
            break

    tools = plan["tools"]
    if not (tools.get("python3") or {}).get("present"):
        errors.append(f"missing tool: python3. Fix: {_tool_fix_hint('python3', plan)}")

    uv_row = tools.get("uv") or {}
    if not uv_row.get("present") or uv_row.get("meets_minimum") is False:
        errors.append(
            f"uv >= {setup_plan.uv_min_text()} is required for the sandbox cache. Fix: {_tool_fix_hint('uv', plan)}"
        )
    elif shutil.which("uvx") is not None:
        ok, uvx_ver = setup_plan._version_line(("uvx", "--version"))
        parsed_uvx = setup_plan._UV_RE.search(uvx_ver or "") if ok else None
        got_uvx = tuple(int(part) for part in parsed_uvx.groups()) if parsed_uvx else None
        if got_uvx is None or got_uvx < setup_plan.UV_MIN:
            errors.append(
                f"uvx >= {setup_plan.uv_min_text()} is required by harness/env.sh (found {uvx_ver or 'unknown'}). "
                f"Fix: {_tool_fix_hint('uvx', plan)}"
            )

    opencode_selected = plan["opencode"]["state"].startswith("OpenCode 1 is already selected")
    if not opencode_selected and plan["opencode"].get("pin") is not None:
        if not (tools.get("curl") or {}).get("present"):
            errors.append(f"missing tool: curl (needed to install OpenCode). Fix: {_tool_fix_hint('curl', plan)}")
        err = _check_writable_target_dir(
            Path(plan["opencode"]["pin"]["destination"]),
            "OpenCode directory",
            reject_symlink_leaf=True,
        )
        if err:
            errors.append(err)

    if real_data_path is not None:
        uv_cache_dir = setup_plan._resolve_uv_cache_dir(
            str(real_data_path), project_values, user_values, per_mode_dicts
        )
        if setup_plan._is_resolved_abs_path(uv_cache_dir):
            err = _check_writable_target_dir(
                Path(uv_cache_dir),
                "uv cache directory",
                reject_symlink_leaf=False,
            )
            if err:
                errors.append(err)

    if parsed["engines_preselected"]:
        if plan["config"]["catalog_error"]:
            errors.append(f"engine catalog error: {plan['config']['catalog_error']}")
        else:
            recipes, _err = setup_plan._catalog_recipes()
            if real_data_path is not None:
                try:
                    engine_state.read_lock(real_data_path, recipes=recipes)
                except engine_state.EngineStateError as exc:
                    errors.append(f"engines.lock.json error: {exc}")
            need_docker = False
            need_git = False
            compose_targets = [
                env_rel for env_rel, *_ in compose_env_targets(parsed["engines"], recipes)
            ]
            for name in parsed["engines"]:
                rec = recipes.get(name)
                if not rec or is_byo_recipe(name, rec):
                    continue
                if rec.get("build_mode") != "host_checkout" and rec.get("image_var") is not None:
                    need_docker = True
                if _recipe_needs_git(name, rec, real_data_path if real_data_path is not None else Path(".")):
                    need_git = True
            if compose_targets:
                compose_dir = Path(project) / "compose"
                managed_files = set((existing_manifest or {}).get("files") or [])
                needs_compose_write = any(
                    not os.path.lexists(Path(project) / rel) for rel in compose_targets
                )
                vllm_env = Path(project) / "compose" / "vllm.env"
                needs_vllm_update = _vllm_env_needs_by_path_update(
                    project, compose_targets, managed_files
                )
                if needs_compose_write or needs_vllm_update:
                    err = _check_writable_target_dir(compose_dir, "compose directory", reject_symlink_leaf=True)
                    if err:
                        errors.append(err)
                if needs_vllm_update:
                    if vllm_env.is_symlink():
                        errors.append(f"{vllm_env} is a symlink, which is refused.")
                    elif not vllm_env.is_file() or not os.access(vllm_env, os.W_OK):
                        errors.append(f"{vllm_env} is not writable. Fix permissions before running setup --apply --yes.")
                if (
                    "compose/vllm.env" in compose_targets
                    and real_data_path is not None
                    and (not os.path.lexists(vllm_env) or needs_vllm_update)
                ):
                    by_path_candidate = str(real_data_path / "dri-by-path")
                    if _quote_compose_env_value(by_path_candidate) is None:
                        errors.append(
                            f"A770B_DATA ({real_data_path}) cannot be safely quoted as A770B_BY_PATH_DIR in compose/vllm.env. "
                            "Set A770B_DATA to a path without ':', newlines, or mixed quotes/'$'."
                        )
            if need_docker:
                for dtool in ("docker", "docker compose", "docker buildx"):
                    if not (tools.get(dtool) or {}).get("present"):
                        errors.append(f"missing tool: {dtool} (needed for chosen container engines). Fix: {_tool_fix_hint(dtool, plan)}")
            if need_git and not (tools.get("git") or {}).get("present"):
                errors.append(f"missing tool: git (needed to clone chosen engine sources). Fix: {_tool_fix_hint('git', plan)}")

    mode_values = [vals for _p, _ex, vals in per_mode_files if vals]
    role_sentence = cards.named_card_refusal(
        project,
        setup_plan._env_or_file("A770B_CARD", [project_values, user_values, *mode_values], "") or "",
        setup_plan._env_or_file("A770B_CARD_ROLE", [project_values, user_values, *mode_values], "") or "",
        cards_file=os.environ.get("A770B_CARDS_FILE") or None,
        config_home=setup_plan._config_home(),
    )
    if role_sentence:
        errors.append(role_sentence)

    return (len(errors) == 0), errors


def _step_builder_env(
    parsed: dict[str, Any],
    plan: dict[str, Any],
    *,
    project: str,
    user_path: Path,
    project_path: Path,
    user_exists: bool,
    project_exists: bool,
    user_values: dict[str, str],
    project_values: dict[str, str],
    per_mode_files: list[tuple[Path, bool, dict[str, str]]],
    manifest: ManifestStore,
    remaining: list[str],
) -> tuple[dict[str, Any], dict[str, str], list[dict[str, str]]]:
    """Step 1: create or append to per-user builder.env without touching existing bytes."""
    env_plan = setup_plan.plan_builder_env_changes(
        parsed,
        plan["card"],
        project=project,
        user_path=user_path,
        project_path=project_path,
        user_exists=user_exists,
        project_exists=project_exists,
        user_values=user_values,
        project_values=project_values,
        per_mode_files=per_mode_files,
    )
    added_pairs: list[tuple[str, str]] = env_plan["added_pairs"]
    kept_notes: list[str] = [
        f"kept existing {key} in {src_path}" for key, src_path in env_plan["kept_flags"]
    ]
    for key, blocker_path in env_plan["blocked_empty"]:
        kept_notes.append(
            f"cannot set {key} in {user_path} ({blocker_path} sets it empty; edit {blocker_path})"
        )
    if env_plan["skipped_default_download_env"]:
        kept_notes.append(
            "skipped default A770B_DOWNLOAD_DIR (A770B_MODELS is set in the environment)"
        )

    if added_pairs:
        lines_bytes = "".join(
            f"{k}={engine_state._sh_single_quote(v)}\n" for k, v in added_pairs
        ).encode("utf-8")
        if not user_exists:
            created_dirs = _mkdir_track(user_path.parent)
            if created_dirs:
                manifest.record_dirs(created_dirs)
            header = b"# a770-builder per-user configuration\n"
            _atomic_write_mode(user_path, header + lines_bytes, 0o600)
            manifest.record_file(str(user_path))
            status = "done"
            detail = f"created {user_path} with keys: {', '.join(k for k, _ in added_pairs)}"
        else:
            target = Path(os.path.realpath(user_path))
            st = target.stat()
            orig_mode = stat.S_IMODE(st.st_mode)
            prior = file_sha256(str(target))
            orig_bytes = target.read_bytes()
            bak = _create_unique_backup(target, orig_bytes, orig_mode)
            manifest.record_backup(str(bak), str(target))
            sep = b"" if (not orig_bytes or orig_bytes.endswith(b"\n")) else b"\n"
            _atomic_write_mode(target, orig_bytes + sep + lines_bytes, orig_mode)
            added_keys = [k for k, _ in added_pairs]
            added_lines = [
                f"{k}={engine_state._sh_single_quote(v)}" for k, v in added_pairs
            ]
            if str(target) not in manifest.doc["files"]:
                manifest.record_builder_env_keys(str(target), added_keys, added_lines)
            else:
                manifest.note_written(str(target), prior)
            status = "done"
            detail = (
                f"updated {user_path} (backup {bak.name}) adding keys: {', '.join(added_keys)}"
            )
        if kept_notes:
            detail += "; " + "; ".join(kept_notes)
    else:
        status = "kept"
        if kept_notes:
            detail = f"{user_path} unchanged ({'; '.join(kept_notes)})"
        else:
            detail = f"{user_path} unchanged (no new keys to add)"

    # Reload effective values for remaining checks and later steps.
    chain = setup_plan._load_builder_env_chain(project, user_path, project_path)
    updated_user = chain["user_values"]
    updated_mode_files = chain["per_mode_files"]
    per_mode_dicts = [vals for _p, _ex, vals in updated_mode_files if vals]

    for key, blocker_path in env_plan["blocked_empty"]:
        if key not in ("A770B_REFUSE", "A770B_CARD", "A770B_VRAM_CAP_GIB"):
            remaining.append(f"set {key} in {blocker_path} ({blocker_path} currently sets it empty)")

    if not _effective_val("A770B_VRAM_CAP_GIB", project_values, updated_user, per_mode_dicts):
        cap_target = _edit_target_for("A770B_VRAM_CAP_GIB", user_path, updated_mode_files)
        remaining.append(
            f"measure VRAM on the card with 'nvtop -s' (see config/builder.env.example) and set A770B_VRAM_CAP_GIB in {cap_target}"
        )
    if not _effective_val("A770B_REFUSE", project_values, updated_user, per_mode_dicts):
        refuse_target = _edit_target_for("A770B_REFUSE", user_path, updated_mode_files)
        remaining.append(
            f"set A770B_REFUSE in {refuse_target} to colon-separated live checkouts the seat must never touch"
        )
    if not _effective_val("A770B_CARD", project_values, updated_user, per_mode_dicts):
        card_target = _edit_target_for("A770B_CARD", user_path, updated_mode_files)
        if env_plan["card_role_note"]:
            remaining.append(env_plan["card_role_note"])
        elif plan["card"].get("next"):
            remaining.append(plan["card"]["next"])
        else:
            remaining.append(f"set A770B_CARD in {card_target} (see config/cards.json)")
    if not _effective_val("A770B_SWITCH", project_values, updated_user, per_mode_dicts):
        switch_target = _edit_target_for("A770B_SWITCH", user_path, updated_mode_files)
        remaining.append(
            "A770B_SWITCH is not set, so a different loaded model is replaced without asking; "
            f"a new user can add A770B_SWITCH=ask to {switch_target}"
        )

    eff_data_raw = setup_plan._resolve_data_dir(project_values, updated_user, per_mode_dicts)
    eff_data = eff_data_raw if setup_plan._is_resolved_abs_path(eff_data_raw) else ""
    eff_seat_raw = _effective_val("A770B_SEAT", project_values, updated_user, per_mode_dicts) or plan["config"]["seat_repo"]["path"]
    eff_seat = setup_plan._expand_env_vars(eff_seat_raw, eff_data) if eff_seat_raw else ""
    if eff_seat and setup_plan._is_resolved_abs_path(eff_seat) and not os.path.exists(eff_seat):
        remaining.append(f"create a standalone clone for the seat: git clone <target-repo-url> {eff_seat}")

    return {"step": 1, "name": "builder.env", "status": status, "detail": detail}, updated_user, per_mode_dicts


def _resolve_card_drm(
    plan: dict[str, Any],
    eff_card: str,
) -> tuple[str | None, Path | None, Path | None, str | None, str | None, list[str]]:
    """Determine (bdf, card_by_path, render_by_path, render_gid, video_gid, missing_reasons)."""
    missing: list[str] = []
    card_info = plan["card"]
    matches = card_info.get("matches") or []
    chosen = None
    if eff_card:
        matching = [m for m in matches if m.get("id") == eff_card]
        if len(matching) == 1:
            chosen = matching[0]
    elif len(matches) == 1 and not card_info.get("gap"):
        chosen = matches[0]

    bdf = chosen.get("bdf") if chosen else None
    dri_root = Path(os.environ.get("SETUP_PLAN_DRI") or "/dev/dri")
    by_path_dir = dri_root / "by-path"
    card_link: Path | None = None
    render_link: Path | None = None

    if not bdf:
        missing.append("discrete Arc card PCI address")
    else:
        cand_card = by_path_dir / f"pci-{bdf}-card"
        cand_render = by_path_dir / f"pci-{bdf}-render"
        if os.path.exists(cand_card):
            card_link = cand_card
        else:
            missing.append(f"DRM card node {cand_card}")
        if os.path.exists(cand_render):
            render_link = cand_render
        else:
            missing.append(f"DRM render node {cand_render}")

    groups = card_info.get("groups") or {}
    render_gid = groups.get("render")
    video_gid = groups.get("video")
    if not render_gid or not str(render_gid).isdigit():
        render_gid = None
        missing.append("render group id")
    if not video_gid or not str(video_gid).isdigit():
        video_gid = None
        missing.append("video group id")

    return bdf, card_link, render_link, render_gid, video_gid, missing


def _render_compose_env(
    example_text: str,
    image_var: str,
    replacements: dict[str, str],
) -> str:
    """Comment out A770B_*_IMAGE and substitute host DRM/GID/node values."""
    seen: set[str] = set()
    out_lines: list[str] = []
    for raw_line in example_text.splitlines():
        if re.match(r"^\s*#\s*105 and 39 are this workstation's", raw_line):
            continue
        m = _ENV_ASSIGN_RE.match(raw_line)
        if m:
            key = m.group(1)
            if key == image_var:
                out_lines.append(f"# {raw_line}")
                seen.add(key)
                continue
            if key in replacements:
                out_lines.append(f"{key}={replacements[key]}")
                seen.add(key)
                continue
        out_lines.append(raw_line)
    missing_keys = (set(replacements) | {image_var}) - seen
    if missing_keys:
        raise ValueError(f"example file missing keys: {', '.join(sorted(missing_keys))}")
    return "\n".join(out_lines) + "\n"


def _step_compose_envs(
    parsed: dict[str, Any],
    plan: dict[str, Any],
    *,
    project: str,
    user_values: dict[str, str],
    project_values: dict[str, str],
    per_mode_dicts: list[dict[str, str]],
    manifest: ManifestStore,
    remaining: list[str],
) -> tuple[dict[str, Any], bool, dict[str, Any]]:
    """Step 2: write compose/*.env files for chosen container engines."""
    if not parsed["engines_preselected"]:
        return {
            "step": 2,
            "name": "compose env",
            "status": "skipped",
            "detail": "none written (no engines named by --engines)",
        }, False, {}

    recipes, _err = setup_plan._catalog_recipes()
    targets = compose_env_targets(parsed["engines"], recipes)

    if not targets:
        return {
            "step": 2,
            "name": "compose env",
            "status": "skipped",
            "detail": "none needed (chosen engines use no compose env file)",
        }, False, {}

    eff_card = _effective_val("A770B_CARD", project_values, user_values, per_mode_dicts)
    bdf, card_link, render_link, render_gid, video_gid, host_missing = _resolve_card_drm(plan, eff_card)
    drm_ctx = {
        "bdf": bdf,
        "card_link": card_link,
        "render_link": render_link,
        "render_gid": render_gid,
        "video_gid": video_gid,
    }

    written: list[str] = []
    kept: list[str] = []
    deferred: list[str] = []
    newly_written_vllm = False

    for env_rel, ex_rel, image_var, backend in targets:
        dest = Path(project) / env_rel
        example = Path(project) / ex_rel
        if os.path.lexists(dest):
            mismatches = _compose_env_card_mismatches(
                dest, backend, eff_card, card_link, render_link
            )
            if mismatches:
                diff_text = "; ".join(
                    f"{var} currently {current}, expected {expected}"
                    for var, current, expected in mismatches
                )
                kept.append(f"{env_rel} (configured card {eff_card}: {diff_text})")
                remaining.append(
                    f"update {dest} for configured card {eff_card}: {diff_text}"
                )
            else:
                kept.append(env_rel)
            continue
        if host_missing or not example.is_file():
            why = ", ".join(host_missing) if host_missing else f"missing {ex_rel}"
            deferred.append(f"{env_rel} ({why})")
            remaining.append(f"create {dest} from {example} after resolving host values ({why})")
            continue
        replacements = {
            "A770B_DRM_CARD": str(card_link),
            "A770B_DRM_RENDER": str(render_link),
            "A770B_RENDER_GID": str(render_gid),
            "A770B_VIDEO_GID": str(video_gid),
        }
        if backend == "sglang":
            card_node = os.path.realpath(str(card_link))
            render_node = os.path.realpath(str(render_link))
            if not (os.path.exists(card_node) and os.path.exists(render_node)):
                why = "resolved DRM device nodes do not exist"
                deferred.append(f"{env_rel} ({why})")
                remaining.append(f"create {dest} from {example} after resolving host values ({why})")
                continue
            replacements["A770B_SGLANG_CARD_NODE"] = card_node
            replacements["A770B_SGLANG_RENDER_NODE"] = render_node

        try:
            rendered = _render_compose_env(
                example.read_text(encoding="utf-8"),
                image_var,
                replacements,
            )
        except (OSError, ValueError) as exc:
            deferred.append(f"{env_rel} ({exc})")
            remaining.append(f"create {dest} from {example} ({exc})")
            continue

        _atomic_write_mode(dest, rendered.encode("utf-8"), 0o644)
        manifest.record_file(str(dest))
        written.append(env_rel)
        if env_rel == "compose/vllm.env":
            newly_written_vllm = True

    parts: list[str] = []
    if written:
        parts.append("wrote " + ", ".join(written))
    if kept:
        parts.append("kept existing " + ", ".join(kept))
    if deferred:
        parts.append("deferred " + ", ".join(deferred))
    status = "done" if written else ("kept" if kept and not deferred else "skipped")
    return {"step": 2, "name": "compose env", "status": status, "detail": "; ".join(parts)}, newly_written_vllm, drm_ctx


def _update_vllm_by_path_line(
    vllm_env: Path,
    by_path_dir: Path,
    *,
    manifest: ManifestStore | None = None,
    take_backup: bool = True,
) -> Path | None:
    """Set A770B_BY_PATH_DIR in a setup-managed compose/vllm.env, preserving mode."""
    value_str = _quote_compose_env_value(str(by_path_dir))
    if value_str is None:
        raise ApplyStepError(
            "vllm by-path",
            f"A770B_BY_PATH_DIR path {by_path_dir} cannot be safely quoted in {vllm_env}",
        )
    orig_mode = stat.S_IMODE(vllm_env.stat().st_mode)
    prior = file_sha256(str(vllm_env))
    orig_bytes = vllm_env.read_bytes()
    text = orig_bytes.decode("utf-8")
    out: list[str] = []
    replaced = False
    for raw in text.splitlines():
        m = _ENV_ASSIGN_RE.match(raw)
        if m and m.group(1) == "A770B_BY_PATH_DIR":
            out.append(f"A770B_BY_PATH_DIR={value_str}")
            replaced = True
        else:
            out.append(raw)
    if not replaced:
        out.append(f"A770B_BY_PATH_DIR={value_str}")
    bak: Path | None = None
    if take_backup:
        bak = _create_unique_backup(vllm_env, orig_bytes, orig_mode)
        if manifest is not None:
            manifest.record_backup(str(bak), str(vllm_env))
    _atomic_write_mode(vllm_env, ("\n".join(out) + "\n").encode("utf-8"), orig_mode)
    if manifest is not None and str(vllm_env) in manifest.doc["files"]:
        manifest.note_written(str(vllm_env), prior)
    return bak


def _step_vllm_by_path(
    parsed: dict[str, Any],
    *,
    project: str,
    data_dir: Path,
    newly_written_vllm: bool,
    drm_ctx: dict[str, Any],
    manifest: ManifestStore,
    remaining: list[str],
) -> dict[str, Any]:
    """Step 3: create filtered by-path directory for setup-managed vllm.env."""
    recipes, _err = setup_plan._catalog_recipes()
    has_vllm = parsed["engines_preselected"] and any(
        backend == "vllm" for *_, backend in compose_env_targets(parsed["engines"], recipes)
    )
    if not has_vllm:
        return {
            "step": 3,
            "name": "vllm by-path",
            "status": "skipped",
            "detail": "no vLLM engine chosen",
        }

    vllm_env = Path(project) / "compose" / "vllm.env"
    if not os.path.lexists(vllm_env):
        return {
            "step": 3,
            "name": "vllm by-path",
            "status": "skipped",
            "detail": "compose/vllm.env was not written",
        }

    _vex, _vks, vllm_vals = setup_plan._read_env_keys(vllm_env)
    existing_by_path = (vllm_vals.get("A770B_BY_PATH_DIR") or "").strip()
    if existing_by_path:
        return {
            "step": 3,
            "name": "vllm by-path",
            "status": "kept",
            "detail": f"kept existing A770B_BY_PATH_DIR in {vllm_env}",
        }

    managed_vllm = newly_written_vllm or (str(vllm_env) in manifest.doc["files"])
    if not managed_vllm:
        remaining.append(
            f"set A770B_BY_PATH_DIR in {vllm_env} to a filtered directory holding only the builder card's two DRM symlinks"
        )
        return {
            "step": 3,
            "name": "vllm by-path",
            "status": "skipped",
            "detail": "pre-existing compose/vllm.env left untouched (A770B_BY_PATH_DIR is empty)",
        }

    bdf = drm_ctx.get("bdf")
    card_link = drm_ctx.get("card_link")
    render_link = drm_ctx.get("render_link")
    if not bdf or not card_link or not render_link:
        remaining.append(
            f"set A770B_BY_PATH_DIR in {vllm_env} to a filtered directory holding only the builder card's two DRM symlinks (host DRM nodes unavailable)"
        )
        return {
            "step": 3,
            "name": "vllm by-path",
            "status": "skipped",
            "detail": "host DRM nodes unavailable",
        }

    by_path_dir = data_dir / "dri-by-path"
    # compose/vllm.yaml maps the builder card onto /dev/dri/card0 and /dev/dri/renderD128 inside the container.
    card_target = "../card0"
    render_target = "../renderD128"
    want_links = {
        f"pci-{bdf}-card": card_target,
        f"pci-{bdf}-render": render_target,
    }

    if os.path.lexists(by_path_dir):
        if by_path_dir.is_symlink() or not by_path_dir.is_dir():
            remaining.append(
                f"set A770B_BY_PATH_DIR in {vllm_env} to a filtered directory holding only {bdf}'s two DRM symlinks ({by_path_dir} is not a directory)"
            )
            return {
                "step": 3,
                "name": "vllm by-path",
                "status": "skipped",
                "detail": f"refused {by_path_dir} (not a plain directory)",
            }
        if os.path.realpath(by_path_dir) == os.path.realpath(Path(os.environ.get("SETUP_PLAN_DRI") or "/dev/dri") / "by-path"):
            remaining.append(
                f"set A770B_BY_PATH_DIR in {vllm_env} to a filtered directory (never /dev/dri/by-path)"
            )
            return {
                "step": 3,
                "name": "vllm by-path",
                "status": "skipped",
                "detail": f"refused {by_path_dir} (resolves to host by-path)",
            }
        existing_entries = sorted(os.listdir(by_path_dir))
        foreign = [name for name in existing_entries if name not in want_links]
        if foreign:
            remaining.append(
                f"set A770B_BY_PATH_DIR in {vllm_env} to a clean filtered directory ({by_path_dir} contains other entries: {', '.join(foreign)})"
            )
            return {
                "step": 3,
                "name": "vllm by-path",
                "status": "skipped",
                "detail": f"left {by_path_dir} untouched (contains other entries: {', '.join(foreign)})",
            }
        for name in existing_entries:
            link_path = by_path_dir / name
            if not link_path.is_symlink() or os.readlink(link_path) != want_links[name]:
                remaining.append(
                    f"set A770B_BY_PATH_DIR in {vllm_env} to a filtered directory ({link_path} does not match {want_links[name]})"
                )
                return {
                    "step": 3,
                    "name": "vllm by-path",
                    "status": "skipped",
                    "detail": f"left {by_path_dir} untouched (existing entry {name} differs)",
                }
    else:
        created_dirs = _mkdir_track(by_path_dir)
        if created_dirs:
            manifest.record_dirs(created_dirs)

    for name, target in want_links.items():
        link_path = by_path_dir / name
        if not os.path.lexists(link_path):
            os.symlink(target, link_path)
            manifest.record_link(str(link_path), target)

    bak = _update_vllm_by_path_line(
        vllm_env,
        by_path_dir,
        manifest=manifest,
        take_backup=not newly_written_vllm,
    )
    bak_note = f" (backup {bak.name})" if bak is not None else ""
    return {
        "step": 3,
        "name": "vllm by-path",
        "status": "done",
        "detail": f"configured {by_path_dir} with {bdf} links in {vllm_env}{bak_note}",
    }


def _engine_already_recorded(lock_doc: dict[str, Any] | None, recipe: str, rec: dict[str, Any]) -> str | None:
    """Return active build_id when a tested or latest build is already in engines.lock.json."""
    if not lock_doc:
        return None
    rec_entry = (lock_doc.get("recipes") or {}).get(recipe) or {}
    active = rec_entry.get("active_build")
    builds = rec_entry.get("builds") or {}
    if not isinstance(active, str) or active not in builds:
        return None
    meta = builds[active]
    if not isinstance(meta, dict):
        return None
    channel = meta.get("channel")
    if channel not in ("tested", "latest"):
        return None
    if rec.get("default_channel") == "tested" and rec.get("default_tested") and channel == "tested":
        if active != rec["default_tested"]:
            return None
    return active


def is_byo_recipe(name: str, rec: dict[str, Any]) -> bool:
    return (
        name not in engine_build.SUPPORTED_BUILD_RECIPES
        or rec.get("default_channel") == "byo"
        or rec.get("build_mode") == "bring_your_own"
    )


def classify_engine_recipe(
    name: str,
    rec: dict[str, Any],
    lock_doc: dict[str, Any] | None,
) -> tuple[str, str | None]:
    """Return ('byo', None), ('keep', build_id), or ('build', None) for one chosen recipe."""
    if is_byo_recipe(name, rec):
        return "byo", None
    existing_build = _engine_already_recorded(lock_doc, name, rec)
    if existing_build is not None:
        return "keep", existing_build
    return "build", None


def plan_engine_actions(
    engines_preselected: bool,
    engines: list[str],
    recipes: dict[str, dict[str, Any]],
    data_dir: str | Path,
) -> dict[str, Any]:
    """Classify chosen engines using the same rules as _step_engines."""
    if not engines_preselected:
        return {"to_build": [], "kept": [], "byo": [], "lock_error": None}
    lock_doc: dict[str, Any] | None = None
    lock_error: str | None = None
    if data_dir:
        try:
            lock_doc = engine_state.read_lock(_canonical_data_dir(Path(data_dir)), recipes=recipes)
        except (engine_state.EngineStateError, OSError) as exc:
            lock_error = str(exc)
    to_build: list[str] = []
    kept: list[str] = []
    byo: list[str] = []
    for name in engines:
        rec = recipes.get(name) or {}
        action, build_id = classify_engine_recipe(name, rec, lock_doc)
        if action == "byo":
            byo.append(name)
        elif action == "keep" and build_id is not None:
            kept.append(f"{name}={build_id}")
        else:
            to_build.append(name)
    return {"to_build": to_build, "kept": kept, "byo": byo, "lock_error": lock_error}


def _local_build_script(project: str) -> str:
    return str(Path(project) / "skills" / "local-build" / "scripts" / "local-build.sh")


def _run_child(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: str,
    json_mode: bool,
) -> subprocess.CompletedProcess[str]:
    if json_mode:
        return subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sys.stderr,
            stderr=sys.stderr,
            text=True,
            check=False,
        )
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        check=False,
    )


def _step_engines(
    parsed: dict[str, Any],
    *,
    project: str,
    data_dir: Path,
    manifest: ManifestStore,
    remaining: list[str],
) -> dict[str, Any]:
    """Step 4: build/pull chosen engine recipes via `local-build.sh engine build <recipe> --yes`."""
    if not parsed["engines_preselected"]:
        return {
            "step": 4,
            "name": "engines",
            "status": "skipped",
            "detail": "none chosen (no --engines flag)",
        }

    recipes, _err = setup_plan._catalog_recipes()
    script = _local_build_script(project)
    child_env = dict(os.environ)
    child_env["A770B_PROJECT"] = project
    child_env["A770B_DATA"] = str(data_dir)
    child_env["A770B_DEFER_DATA_DIRS"] = "1"
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"

    built: list[str] = []
    kept: list[str] = []
    byo: list[str] = []

    for name in parsed["engines"]:
        rec = recipes.get(name) or {}
        if is_byo_recipe(name, rec):
            byo.append(name)
            var = rec.get("image_var") or "A770B_*_IMAGE"
            remaining.append(
                f"bring your own engine for {name}: set {var} in your environment or compose env file"
            )
            continue

        lock_doc = engine_state.read_lock(data_dir, recipes=recipes, recipe_hint=name)
        _action, existing_build = classify_engine_recipe(name, rec, lock_doc)
        if existing_build is not None:
            kept.append(f"{name}={existing_build}")
            if name == "strata":
                meta = ((lock_doc or {}).get("recipes") or {}).get(name, {}).get("builds", {}).get(existing_build, {})
                checkout = meta.get("checkout_dir") or str(data_dir / "engines" / "strata" / existing_build / "src")
                py_bin = meta.get("python_bin") or str(data_dir / "engines" / "strata" / existing_build / "venv" / "bin" / "python")
                sha = meta.get("engine_sha256") or "<sha256>"
                remaining.append(
                    f"set A770B_STRATA_ROOT={checkout} A770B_STRATA_PYTHON={py_bin} A770B_STRATA_ENGINE_SHA256={sha} and install Level Zero packages (libze1, libze-intel-gpu1)"
                )
            elif name == "sglang":
                meta = ((lock_doc or {}).get("recipes") or {}).get(name, {}).get("builds", {}).get(existing_build, {})
                ov = meta.get("overlay_dir") or str(data_dir / "engines" / "sglang" / existing_build)
                remaining.append(
                    f"copy A770B_SGLANG_* paths from {ov}/overlay.env into compose/b70-sglang.env and set A770B_SGLANG_PACK and A770B_SGLANG_TCACHE"
                )
            continue

        lock_sidecars = (
            data_dir / "engines.lock.flock",
            data_dir / "engines.lock.json",
            data_dir / "engines.lock.json.bak",
        )
        existed_before = {p: os.path.lexists(p) for p in lock_sidecars}
        # Hash before the build. The child rewrites these files, and a hash
        # taken afterwards would treat a user's earlier edit as setup's bytes.
        prior_digest = {
            str(sidecar): file_sha256(str(sidecar))
            for sidecar, had_before in existed_before.items()
            if had_before
        }
        try:
            res = _run_child(
                ["bash", script, "engine", "build", name, "--yes"],
                env=child_env,
                cwd=project,
                json_mode=parsed["json"],
            )
        finally:
            for sidecar, had_before in existed_before.items():
                if not had_before and os.path.lexists(sidecar) and not sidecar.is_symlink():
                    manifest.record_file(str(sidecar))
                elif had_before and str(sidecar) in manifest.doc["files"]:
                    manifest.note_written(str(sidecar), prior_digest.get(str(sidecar)))
        if res.returncode != 0:
            raise ApplyStepError(
                "engines",
                f"engine build {name} failed (exit {res.returncode})",
            )

        updated_lock = engine_state.read_lock(data_dir, recipes=recipes, recipe_hint=name)
        active_build = (
            ((updated_lock or {}).get("recipes") or {}).get(name, {}).get("active_build")
            or "unknown"
        )
        manifest.record_engine(name, active_build)
        built.append(f"{name}={active_build}")

        if name == "strata":
            meta = ((updated_lock or {}).get("recipes") or {}).get(name, {}).get("builds", {}).get(active_build, {})
            checkout = meta.get("checkout_dir") or str(data_dir / "engines" / "strata" / active_build / "src")
            py_bin = meta.get("python_bin") or str(data_dir / "engines" / "strata" / active_build / "venv" / "bin" / "python")
            sha = meta.get("engine_sha256") or "<sha256>"
            remaining.append(
                f"set A770B_STRATA_ROOT={checkout} A770B_STRATA_PYTHON={py_bin} A770B_STRATA_ENGINE_SHA256={sha} and install Level Zero packages (libze1, libze-intel-gpu1)"
            )
        elif name == "sglang":
            meta = ((updated_lock or {}).get("recipes") or {}).get(name, {}).get("builds", {}).get(active_build, {})
            ov = meta.get("overlay_dir") or str(data_dir / "engines" / "sglang" / active_build)
            remaining.append(
                f"copy A770B_SGLANG_* paths from {ov}/overlay.env into compose/b70-sglang.env and set A770B_SGLANG_PACK and A770B_SGLANG_TCACHE"
            )

    parts: list[str] = []
    if built:
        parts.append("built " + ", ".join(built))
    if kept:
        parts.append("kept existing " + ", ".join(kept))
    if byo:
        parts.append("bring-your-own " + ", ".join(byo))
    status = "done" if built else ("kept" if kept and not byo else "skipped")
    return {"step": 4, "name": "engines", "status": status, "detail": "; ".join(parts)}


def _step_opencode(
    parsed: dict[str, Any],
    plan: dict[str, Any],
    *,
    project: str,
    data_dir: Path,
    manifest: ManifestStore,
    remaining: list[str],
) -> dict[str, Any]:
    """Step 5: install OpenCode 1.19.6 via setup-opencode --yes only when none is selected."""
    state = plan["opencode"]["state"]
    if state.startswith("OpenCode 1 is already selected"):
        return {
            "step": 5,
            "name": "opencode",
            "status": "kept",
            "detail": f"OpenCode 1 already selected ({plan['opencode'].get('version') or 'unknown'})",
        }
    pin = plan["opencode"].get("pin")
    if pin is None:
        remaining.append("install OpenCode 1.19.6 manually (no upstream tarball for this platform)")
        return {
            "step": 5,
            "name": "opencode",
            "status": "skipped",
            "detail": "no upstream tarball for this platform",
        }

    dest = Path(pin["destination"])
    existed_before = os.path.lexists(dest)
    bin_existed_before = (dest / "opencode").is_file()
    missing_before = _missing_dirs(dest)
    script = _local_build_script(project)
    child_env = dict(os.environ)
    child_env["A770B_PROJECT"] = project
    child_env["A770B_DATA"] = str(data_dir)
    child_env["A770B_DEFER_DATA_DIRS"] = "1"
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"

    try:
        res = _run_child(
            ["bash", script, "setup-opencode", "--yes"],
            env=child_env,
            cwd=project,
            json_mode=parsed["json"],
        )
    finally:
        if not existed_before and dest.is_dir():
            parents = [str(p) for p in missing_before if p != dest and p.is_dir()]
            if parents:
                manifest.record_dirs(parents)
            manifest.record_opencode_dir(str(dest))
    if res.returncode != 0:
        raise ApplyStepError(
            "opencode",
            f"setup-opencode --yes failed (exit {res.returncode})",
        )
    if bin_existed_before:
        return {
            "step": 5,
            "name": "opencode",
            "status": "kept",
            "detail": f"OpenCode 1 already selected in {dest}",
        }
    return {
        "step": 5,
        "name": "opencode",
        "status": "done",
        "detail": f"installed OpenCode 1.19.6 in {dest}",
    }


def _step_uv_cache(
    parsed: dict[str, Any],
    *,
    project: str,
    user_path: Path,
    project_path: Path,
    manifest: ManifestStore,
) -> dict[str, Any]:
    """Step 6: warm the sandbox uv cache using harness/warm_cache.sh."""
    chain = setup_plan._load_builder_env_chain(project, user_path, project_path)
    user_vals = chain["user_values"]
    proj_vals = chain["project_values"]
    mode_files = chain["per_mode_files"]
    mode_dicts = [vals for _p, _ex, vals in mode_files if vals]
    eff_data_raw = setup_plan._resolve_data_dir(proj_vals, user_vals, mode_dicts)
    eff_data = (
        str(_canonical_data_dir(Path(eff_data_raw)))
        if setup_plan._is_resolved_abs_path(eff_data_raw)
        else eff_data_raw
    )
    uv_cache_str = setup_plan._resolve_uv_cache_dir(eff_data, proj_vals, user_vals, mode_dicts)
    trackable = setup_plan._is_resolved_abs_path(uv_cache_str)
    uv_cache = Path(uv_cache_str) if trackable else None
    existed_before = os.path.lexists(uv_cache) if uv_cache is not None else True
    missing_before = _missing_dirs(uv_cache) if uv_cache is not None else []

    child_env = dict(os.environ)
    child_env["A770B_PROJECT"] = project
    child_env["A770B_DATA"] = eff_data
    child_env["A770B_DEFER_DATA_DIRS"] = "1"
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"

    try:
        res = _run_child(
            ["bash", str(Path(project) / "harness" / "warm_cache.sh")],
            env=child_env,
            cwd=project,
            json_mode=parsed["json"],
        )
    finally:
        if uv_cache is not None and not existed_before and uv_cache.is_dir():
            parents = [str(p) for p in missing_before if p != uv_cache and p.is_dir()]
            if parents:
                manifest.record_dirs(parents)
            manifest.record_uv_cache_dir(str(uv_cache))

    if res.returncode != 0:
        raise ApplyStepError(
            "uv cache",
            f"warm_cache.sh failed (exit {res.returncode})",
        )

    if not trackable:
        return {
            "step": 6,
            "name": "uv cache",
            "status": "done",
            "detail": f"warmed uv cache (A770B_UV_CACHE={uv_cache_str!r} cannot be tracked in manifest because it is relative or unexpanded)",
        }
    return {
        "step": 6,
        "name": "uv cache",
        "status": "done" if not existed_before else "kept",
        "detail": f"warmed uv cache at {uv_cache}",
    }


def _missing_package_remaining(plan: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for line in plan.get("package_commands", []):
        if line == "These commands are printed, never executed.":
            continue
        lines.append(line)
    return lines


def _acquire_setup_lock(flock_path: Path) -> tuple[int, bool]:
    """Open flock_path without following symlinks and wait for an exclusive flock."""
    flags_create = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    flags_open = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    created = False
    while True:
        try:
            fd = os.open(str(flock_path), flags_create, 0o600)
            created = True
            break
        except FileExistsError:
            try:
                fd = os.open(str(flock_path), flags_open)
                created = False
                break
            except FileNotFoundError:
                continue
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{flock_path} is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            print(f"waiting for setup lock {flock_path}...", file=sys.stderr, flush=True)
            fcntl.flock(fd, fcntl.LOCK_EX)
        return fd, created
    except Exception:
        os.close(fd)
        raise


def _cleanup_empty_dirs(dirs: list[str]) -> None:
    """Remove directories created by this run when a refusal aborts before any change."""
    for d in reversed(dirs):
        try:
            os.rmdir(d)
        except OSError:
            pass


def _cleanup_refused_lock(flock_path: Path, created_flock: bool, created_data_dirs: list[str]) -> None:
    """Remove setup.flock and any empty dirs created by this run when aborted under the lock."""
    if created_flock:
        try:
            flock_path.unlink(missing_ok=True)
        except OSError:
            pass
    if created_data_dirs:
        _cleanup_empty_dirs(created_data_dirs)


def _applied_plan_for_json(plan: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of plan without the dry-run 'nothing was changed' line."""
    out = copy.deepcopy(plan)
    choices = out.get("choices")
    if isinstance(choices, dict):
        choices.pop("unchanged", None)
    return out


def _emit_refusal(parsed: dict[str, Any], plan: dict[str, Any], errors: list[str]) -> int:
    if parsed["json"]:
        payload = {
            "plan": plan,
            "preflight": {"ok": False, "errors": errors},
            "steps": [],
            "remaining": [],
        }
        print(json.dumps(payload, indent=2))
        for err in errors:
            print(f"⛔ {err}", file=sys.stderr)
    else:
        sys.stdout.write(setup_plan._render(plan, include_unchanged=False))
        for err in errors:
            print(f"⛔ {err}", file=sys.stderr)
    return 2


def _emit_failure(
    parsed: dict[str, Any],
    plan: dict[str, Any] | None,
    steps: list[dict[str, Any]],
    remaining: list[str],
    *,
    step_name: str,
    message: str,
    changed: list[str],
    rerun_cmd: str,
    exit_code: int,
    preflight_ok: bool = True,
) -> int:
    if parsed["json"]:
        payload = {
            "plan": _applied_plan_for_json(plan) if plan is not None else None,
            "preflight": {"ok": preflight_ok, "errors": []},
            "steps": steps,
            "error": {
                "step": step_name,
                "message": message,
                "already_changed": changed,
                "rerun": rerun_cmd,
            },
            "remaining": remaining,
        }
        print(json.dumps(payload, indent=2))
    else:
        changed_txt = ", ".join(changed) if changed else "nothing"
        verb = "interrupted" if exit_code == 130 else "failed"
        where = "before changes" if step_name == "preflight" else f"at step {step_name}"
        print(
            f"⛔ {verb} {where}: {message}. "
            f"Already changed: {changed_txt}. Re-run: {rerun_cmd}",
            file=sys.stderr,
        )
    return exit_code


def _load_apply_inputs(
    parsed: dict[str, Any],
    project: str,
) -> tuple[
    dict[str, Any],
    Path,
    Path,
    bool,
    bool,
    dict[str, str],
    dict[str, str],
    list[tuple[Path, bool, dict[str, str]]],
    str,
]:
    plan = setup_plan.build_plan(parsed)
    user_path = Path(plan["config"]["user_builder_env"]["path"])
    project_path = Path(plan["config"]["project_builder_env"]["path"])
    user_exists = os.path.lexists(user_path)
    project_exists = os.path.lexists(project_path)
    chain = setup_plan._load_builder_env_chain(project, user_path, project_path)
    user_values = chain["user_values"]
    project_values = chain["project_values"]
    per_mode_files = chain["per_mode_files"]
    per_mode_dicts = [vals for _p, _ex, vals in per_mode_files if vals]
    data_dir_str = setup_plan._resolve_data_dir(project_values, user_values, per_mode_dicts)
    return (
        plan,
        user_path,
        project_path,
        user_exists,
        project_exists,
        user_values,
        project_values,
        per_mode_files,
        data_dir_str,
    )


def run(parsed: dict[str, Any]) -> int:
    """Execute `setup --apply` (refusing without `--yes`)."""
    rerun_cmd = setup_plan._apply_command(parsed)
    plan: dict[str, Any] | None = None
    steps: list[dict[str, Any]] = []
    remaining: list[str] = []
    created_data_dirs: list[str] = []
    created_flock = False
    flock_path: Path | None = None
    lock_fd: int | None = None

    try:
        project = os.environ.get("A770B_PROJECT") or str(Path(__file__).resolve().parents[1])
        (
            plan,
            user_path,
            project_path,
            user_exists,
            project_exists,
            user_values,
            project_values,
            per_mode_files,
            data_dir_str,
        ) = _load_apply_inputs(parsed, project)

        if not parsed["yes"]:
            if parsed["json"]:
                print(json.dumps(plan, indent=2))
                print(plan["choices"]["unchanged"], file=sys.stderr)
            else:
                sys.stdout.write(setup_plan._render(plan, include_unchanged=True))
            return 2

        ok, preflight_errors = _run_preflight(
            parsed,
            plan,
            project=project,
            user_path=user_path,
            project_path=project_path,
            user_exists=user_exists,
            project_exists=project_exists,
            user_values=user_values,
            project_values=project_values,
            per_mode_files=per_mode_files,
            data_dir=data_dir_str,
        )
        if not ok:
            return _emit_refusal(parsed, plan, preflight_errors)

        data_dir = _canonical_data_dir(Path(data_dir_str))
        flock_path = data_dir / FLOCK_NAME
        try:
            created_data_dirs = _mkdir_track(data_dir)
            lock_fd, created_flock = _acquire_setup_lock(flock_path)
        except OSError as exc:
            _cleanup_empty_dirs(created_data_dirs)
            created_data_dirs = []
            return _emit_refusal(parsed, plan, [f"cannot acquire setup lock {flock_path}: {exc}"])

        manifest_path = data_dir / MANIFEST_NAME
        try:
            existing_manifest = read_manifest(manifest_path)
        except (ManifestError, OSError) as exc:
            _cleanup_refused_lock(flock_path, created_flock, created_data_dirs)
            created_flock = False
            created_data_dirs = []
            return _emit_refusal(parsed, plan, [str(exc)])

        # Re-read configuration and re-run preflight under the lock so concurrent runs see earlier writes.
        (
            plan,
            user_path,
            project_path,
            user_exists,
            project_exists,
            user_values,
            project_values,
            per_mode_files,
            data_dir_str,
        ) = _load_apply_inputs(parsed, project)

        ok, preflight_errors = _run_preflight(
            parsed,
            plan,
            project=project,
            user_path=user_path,
            project_path=project_path,
            user_exists=user_exists,
            project_exists=project_exists,
            user_values=user_values,
            project_values=project_values,
            per_mode_files=per_mode_files,
            data_dir=data_dir_str,
        )
        if not ok:
            _cleanup_refused_lock(flock_path, created_flock, created_data_dirs)
            created_flock = False
            created_data_dirs = []
            return _emit_refusal(parsed, plan, preflight_errors)

        manifest = ManifestStore(manifest_path, existing_manifest)

        if not parsed["json"]:
            sys.stdout.write(setup_plan._render(plan, include_unchanged=False))
            print("preflight: ok", flush=True)

        def _record_step(row: dict[str, Any]) -> None:
            steps.append(row)
            if not parsed["json"]:
                print(
                    f"step {row['step']} ({row['name']}): {row['status']} - {row['detail']}",
                    flush=True,
                )

        current_step = "manifest"
        try:
            if created_data_dirs:
                manifest.record_dirs(created_data_dirs)
            if created_flock:
                manifest.record_file(str(flock_path))

            current_step = "builder.env"
            step1, updated_user_values, updated_mode_dicts = _step_builder_env(
                parsed,
                plan,
                project=project,
                user_path=user_path,
                project_path=project_path,
                user_exists=user_exists,
                project_exists=project_exists,
                user_values=user_values,
                project_values=project_values,
                per_mode_files=per_mode_files,
                manifest=manifest,
                remaining=remaining,
            )
            _record_step(step1)

            current_step = "compose env"
            step2, newly_written_vllm, drm_ctx = _step_compose_envs(
                parsed,
                plan,
                project=project,
                user_values=updated_user_values,
                project_values=project_values,
                per_mode_dicts=updated_mode_dicts,
                manifest=manifest,
                remaining=remaining,
            )
            _record_step(step2)

            current_step = "vllm by-path"
            step3 = _step_vllm_by_path(
                parsed,
                project=project,
                data_dir=data_dir,
                newly_written_vllm=newly_written_vllm,
                drm_ctx=drm_ctx,
                manifest=manifest,
                remaining=remaining,
            )
            _record_step(step3)

            current_step = "engines"
            step4 = _step_engines(
                parsed,
                project=project,
                data_dir=data_dir,
                manifest=manifest,
                remaining=remaining,
            )
            _record_step(step4)

            current_step = "opencode"
            step5 = _step_opencode(
                parsed,
                plan,
                project=project,
                data_dir=data_dir,
                manifest=manifest,
                remaining=remaining,
            )
            _record_step(step5)

            current_step = "uv cache"
            step6 = _step_uv_cache(
                parsed,
                project=project,
                user_path=user_path,
                project_path=project_path,
                manifest=manifest,
            )
            _record_step(step6)

            current_step = "next steps"
            for pkg_line in _missing_package_remaining(plan):
                remaining.append(pkg_line)
            remaining.extend(
                [
                    "list profiles and states: local-build.sh models",
                    "plan a model download: local-build.sh fetch <profile>",
                    "verify an installed engine build: local-build.sh check <profile>",
                ]
            )
            step7 = {
                "step": 7,
                "name": "next steps",
                "status": "done",
                "detail": "no server started and no model downloaded; run models, fetch <profile>, check <profile>",
            }
            _record_step(step7)
        except (ApplyStepError, OSError, engine_state.EngineStateError, ManifestError) as exc:
            step_name = exc.step_name if isinstance(exc, ApplyStepError) else current_step
            return _emit_failure(
                parsed,
                plan,
                steps,
                remaining,
                step_name=step_name,
                message=str(exc),
                changed=manifest.this_run,
                rerun_cmd=rerun_cmd,
                exit_code=1,
            )
        except KeyboardInterrupt:
            return _emit_failure(
                parsed,
                plan,
                steps,
                remaining,
                step_name=current_step,
                message="interrupted",
                changed=manifest.this_run,
                rerun_cmd=rerun_cmd,
                exit_code=130,
            )
    except KeyboardInterrupt:
        if flock_path is not None:
            _cleanup_refused_lock(flock_path, created_flock, created_data_dirs)
        elif created_data_dirs:
            _cleanup_empty_dirs(created_data_dirs)
        return _emit_failure(
            parsed,
            plan,
            steps,
            remaining,
            step_name="preflight",
            message="interrupted",
            changed=[],
            rerun_cmd=rerun_cmd,
            exit_code=130,
            preflight_ok=False,
        )
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    if parsed["json"]:
        payload = {
            "plan": _applied_plan_for_json(plan),
            "preflight": {"ok": True, "errors": []},
            "steps": steps,
            "remaining": remaining,
        }
        print(json.dumps(payload, indent=2))
    else:
        print("remaining:")
        for item in remaining:
            print(f"  {item}")
    return 0
