#!/usr/bin/env python3
"""Engine recipe catalog, `$A770B_DATA/engines.lock.json` state, and image precedence.

Loads `config/engines.json`, reads and atomically mutates `engines.lock.json` under
`engines.lock.flock`, and resolves container images with `env > lock > row > legacy`
precedence while failing closed on corrupt lock state.
"""

from __future__ import annotations

import argparse
import copy
import errno
import fcntl
import json
import math
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
IMAGE_VARS = {
    "vulkan": "A770B_LLAMA_IMAGE",
    "sycl": "A770B_LLAMA_IMAGE",
    "vllm": "A770B_VLLM_IMAGE",
    "sglang": "A770B_SGLANG_IMAGE",
}
BACKEND_RECIPE = {
    "vulkan": "llama-vulkan",
    "sycl": "llama-sycl",
    "vllm": "vllm",
    "sglang": "sglang",
    "strata": "strata",
}
VALID_ENGINES = {"llama.cpp", "vllm", "sglang", "strata"}
VALID_BACKENDS = {"vulkan", "sycl", "vllm", "sglang", "strata"}
VALID_CHANNELS = {"latest", "tested", "byo"}
SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
RECIPE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
BUILD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
# Docker tag grammar for tested_builds.tag and upstream.base_tag.
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
# Device code passed to one kernel build. Not a card id; the caller chooses it.
SYCL_TARGET_RE = re.compile(r"^[A-Za-z0-9_,.-]+$")
DEFAULT_LOCK_TIMEOUT_S = 30.0
_LOCK_RETRY_SLEEP_S = 0.02
_PROPAGATED_SOURCES = {"env", "lock", "row", "legacy"}


class EngineStateError(Exception):
    """Base error for engine catalog, lock state, and image resolution failures."""


class EngineCatalogError(EngineStateError):
    """Raised when config/engines.json is unreadable, malformed, or invalid."""


class EngineLockError(EngineStateError):
    """Raised when engines.lock.json is corrupt, unsafe, or fails validation."""


class EngineLockTimeoutError(EngineLockError):
    """Raised when acquiring engines.lock.flock exceeds the configured timeout."""


class _DuplicateKeyError(Exception):
    """Raised during strict JSON decoding when an object repeats a key."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(key)


def _unsafe_text(value: Any) -> bool:
    """Return True when any string holds NUL or an unpaired UTF-16 surrogate."""
    if isinstance(value, str):
        return any(ch == "\0" or "\ud800" <= ch <= "\udfff" for ch in value)
    if isinstance(value, dict):
        return any(_unsafe_text(k) or _unsafe_text(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_unsafe_text(item) for item in value)
    return False


def _strict_json_loads(text: str) -> Any:
    """Decode JSON while rejecting duplicate keys, NULs, and unpaired surrogates."""
    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise _DuplicateKeyError(k)
            out[k] = v
        return out

    data = json.loads(text, object_pairs_hook=_pairs_hook)
    if _unsafe_text(data):
        raise ValueError("JSON contains NUL or unpaired surrogate characters")
    return data


def _sh_single_quote(s: str) -> str:
    """Quote a string safely for POSIX shells using single quotes."""
    return "'" + s.replace("'", "'\\''") + "'"


def _fsync_dir(directory: Path) -> None:
    """Flush directory entry updates to disk so atomic replacements survive power loss."""
    fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write bytes to `path` via a mode-0600 sibling temp file, fsync, and replace."""
    if path.parent.is_symlink():
        raise EngineLockError(f"refusing symlink parent directory {path.parent}")
    if path.is_symlink():
        raise EngineLockError(f"refusing symlink target {path}")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.tmp.",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            os.chmod(tmp_path, 0o600)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if path.is_symlink():
            raise EngineLockError(f"refusing symlink target {path}")
        os.replace(tmp_path, path)
        tmp_path = None
        _fsync_dir(path.parent)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Serialize `data` safely and atomically write it to `path`."""
    if _unsafe_text(data):
        raise EngineLockError("JSON payload contains NUL or unpaired surrogate characters")
    text = json.dumps(data, indent=2, sort_keys=False) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


def engines_file_path(
    project_root: str | Path | None = None,
    engines_file: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Return the resolved path to `config/engines.json`."""
    if engines_file:
        return Path(engines_file)
    environ = env if env is not None else os.environ
    from_env = environ.get("A770B_ENGINES_FILE")
    if from_env:
        return Path(from_env)
    root = project_root or environ.get("A770B_PROJECT") or REPO_ROOT
    return Path(root) / "config" / "engines.json"


def _lock_abs_path(value: Any) -> bool:
    """True for a non-empty absolute path with no NUL or unpaired surrogate."""
    if not isinstance(value, str) or not value or not os.path.isabs(value):
        return False
    return not any(ch == "\0" or "\ud800" <= ch <= "\udfff" for ch in value)


def _relative_repo_path(value: Any) -> bool:
    """True for a relative path that cannot escape the checkout."""
    if not isinstance(value, str) or not value or "\0" in value or value.startswith("/"):
        return False
    return ".." not in Path(value).parts


def _validate_upstream_pins(errors: list[str], where: str, upstream: Mapping[str, Any]) -> None:
    """Check digest, commit, tag, and dockerfile pins when those keys are present."""
    for key in ("base_digest", "prebuilt_digest"):
        if key not in upstream:
            continue
        val = upstream[key]
        if not isinstance(val, str) or not SHA256_RE.fullmatch(val):
            errors.append(f"{where}.upstream.{key}: must match {SHA256_RE.pattern}")
    for key in ("commit", "plugin_commit", "offload_commit"):
        if key not in upstream:
            continue
        val = upstream[key]
        if not isinstance(val, str) or not COMMIT_RE.fullmatch(val):
            errors.append(f"{where}.upstream.{key}: must match {COMMIT_RE.pattern}")
    for key in ("engine_asset_sha256", "engine_sha256"):
        if key not in upstream:
            continue
        val = upstream[key]
        if not isinstance(val, str) or not HEX64_RE.fullmatch(val):
            errors.append(f"{where}.upstream.{key}: must match {HEX64_RE.pattern}")
    if "base_tag" in upstream:
        val = upstream["base_tag"]
        if not isinstance(val, str) or not TAG_RE.fullmatch(val):
            errors.append(f"{where}.upstream.base_tag: must match {TAG_RE.pattern}")
    if "dockerfile" in upstream and not _relative_repo_path(upstream["dockerfile"]):
        errors.append(
            f"{where}.upstream.dockerfile: must be a relative path without '..' "
            "or a leading '/'"
        )


def validate_engines_doc(doc: Any) -> list[str]:
    """Validate a parsed `config/engines.json` structure and return error strings."""
    if not isinstance(doc, dict):
        return ["engines catalog must be a JSON object"]
    errors: list[str] = []
    if _unsafe_text(doc):
        errors.append("engines catalog contains NUL or unpaired surrogate characters")
    schema = doc.get("schema")
    if isinstance(schema, bool) or schema != 1:
        errors.append("schema: must be 1")
    recipes = doc.get("recipes")
    if not isinstance(recipes, dict) or not recipes:
        errors.append("recipes: must be a non-empty object")
        return errors

    required = (
        "engine",
        "backend",
        "default_channel",
        "bring_your_own",
        "image_var",
        "local_tag_prefix",
        "build_mode",
        "upstream",
        "host_requirements",
    )
    for name, rec in recipes.items():
        if not isinstance(name, str) or not RECIPE_RE.fullmatch(name):
            errors.append(f"recipes.{name}: invalid recipe name")
        where = f"recipes.{name}"
        if not isinstance(rec, dict):
            errors.append(f"{where}: must be an object")
            continue
        for key in required:
            if key not in rec:
                errors.append(f"{where}: missing key {key}")
        if "engine" in rec and rec["engine"] not in VALID_ENGINES:
            errors.append(f"{where}.engine: must be one of {sorted(VALID_ENGINES)}")
        if "backend" in rec and rec["backend"] not in VALID_BACKENDS:
            errors.append(f"{where}.backend: must be one of {sorted(VALID_BACKENDS)}")
        if "default_channel" in rec and rec["default_channel"] not in VALID_CHANNELS:
            errors.append(
                f"{where}.default_channel: must be one of {sorted(VALID_CHANNELS)}"
            )
        if "bring_your_own" in rec and not isinstance(rec["bring_your_own"], bool):
            errors.append(f"{where}.bring_your_own: must be a boolean")
        for nullable_str in ("image_var", "local_tag_prefix"):
            if nullable_str in rec and rec[nullable_str] is not None:
                val = rec[nullable_str]
                if not isinstance(val, str) or not val.strip():
                    errors.append(
                        f"{where}.{nullable_str}: must be a non-empty string or null"
                    )
        if "build_mode" in rec:
            bm = rec["build_mode"]
            if not isinstance(bm, str) or not bm.strip():
                errors.append(f"{where}.build_mode: must be a non-empty string")
        if "upstream" in rec:
            if not isinstance(rec["upstream"], dict):
                errors.append(f"{where}.upstream: must be an object")
            else:
                _validate_upstream_pins(errors, where, rec["upstream"])
        if "host_requirements" in rec:
            reqs = rec["host_requirements"]
            if not isinstance(reqs, list) or any(
                not isinstance(item, str) or not item.strip() for item in reqs
            ):
                errors.append(
                    f"{where}.host_requirements: must be a list of non-empty strings"
                )
        if "estimated_size_gb" in rec:
            size_gb = rec["estimated_size_gb"]
            if (
                isinstance(size_gb, bool)
                or not isinstance(size_gb, (int, float))
                or not math.isfinite(size_gb)
                or size_gb <= 0
            ):
                errors.append(
                    f"{where}.estimated_size_gb: must be a finite positive number"
                )
        if "tested_builds" in rec:
            tb = rec["tested_builds"]
            mode = rec.get("build_mode")
            upstream = rec.get("upstream") if isinstance(rec.get("upstream"), dict) else {}
            host_pin_keys = (
                "commit",
                "engine_version",
                "engine_asset_url",
                "engine_asset_sha256",
                "engine_sha256",
            )
            if not isinstance(tb, dict):
                errors.append(f"{where}.tested_builds: must be an object")
            else:
                for bid, bmeta in tb.items():
                    b_where = f"{where}.tested_builds.{bid}"
                    if not isinstance(bid, str) or not BUILD_ID_RE.fullmatch(bid):
                        errors.append(
                            f"{b_where}: build id must match {BUILD_ID_RE.pattern}"
                        )
                    if not isinstance(bmeta, dict):
                        errors.append(f"{b_where}: must be an object")
                        continue
                    if mode == "host_checkout":
                        for pin_key in host_pin_keys:
                            if pin_key not in bmeta:
                                errors.append(f"{b_where}: missing key {pin_key}")
                    if "commit" in bmeta:
                        cm = bmeta["commit"]
                        if not isinstance(cm, str) or not COMMIT_RE.fullmatch(cm):
                            errors.append(
                                f"{b_where}.commit: must match {COMMIT_RE.pattern}"
                            )
                    if "tag" in bmeta:
                        tg = bmeta["tag"]
                        if not isinstance(tg, str) or not TAG_RE.fullmatch(tg):
                            errors.append(f"{b_where}.tag: must match {TAG_RE.pattern}")
                    if "base_digest" in bmeta:
                        bd = bmeta["base_digest"]
                        if not isinstance(bd, str) or not SHA256_RE.fullmatch(bd):
                            errors.append(
                                f"{b_where}.base_digest: must match ^sha256:[0-9a-f]{{64}}$"
                            )
                    for str_key in ("engine_version", "engine_asset_url"):
                        if str_key in bmeta:
                            sv = bmeta[str_key]
                            if not isinstance(sv, str) or not sv.strip():
                                errors.append(
                                    f"{b_where}.{str_key}: must be a non-empty string"
                                )
                    for hex_key in ("engine_asset_sha256", "engine_sha256"):
                        if hex_key in bmeta:
                            hv = bmeta[hex_key]
                            if not isinstance(hv, str) or not HEX64_RE.fullmatch(hv):
                                errors.append(
                                    f"{b_where}.{hex_key}: must match {HEX64_RE.pattern}"
                                )
                up_ver = upstream.get("version")
                if (
                    mode == "host_checkout"
                    and isinstance(up_ver, str)
                    and up_ver in tb
                    and isinstance(tb[up_ver], dict)
                ):
                    default_meta = tb[up_ver]
                    for pin_key in host_pin_keys:
                        if default_meta.get(pin_key) != upstream.get(pin_key):
                            errors.append(
                                f"{where}.tested_builds.{up_ver}.{pin_key}: "
                                f"must equal upstream.{pin_key}"
                            )
        if "default_tested" in rec:
            dt = rec["default_tested"]
            upstream = rec.get("upstream") if isinstance(rec.get("upstream"), dict) else {}
            mode = rec.get("build_mode")
            if not isinstance(dt, str) or not BUILD_ID_RE.fullmatch(dt):
                errors.append(
                    f"{where}.default_tested: must match {BUILD_ID_RE.pattern}"
                )
            elif isinstance(rec.get("tested_builds"), dict):
                if dt not in rec["tested_builds"]:
                    errors.append(
                        f"{where}.default_tested: {dt!r} is not in tested_builds"
                    )
                if mode == "host_checkout" and dt != upstream.get("version"):
                    errors.append(
                        f"{where}.default_tested: {dt!r} must equal upstream.version "
                        f"{upstream.get('version')!r}"
                    )
            elif "tested_builds" not in rec:
                # No tested_builds map: the default has to name the upstream pin.
                if mode == "image_pull_or_source" and dt != upstream.get("tag"):
                    errors.append(
                        f"{where}.default_tested: {dt!r} must equal upstream.tag "
                        f"{upstream.get('tag')!r}"
                    )
                elif mode == "host_checkout" and dt != upstream.get("version"):
                    errors.append(
                        f"{where}.default_tested: {dt!r} must equal upstream.version "
                        f"{upstream.get('version')!r}"
                    )
    return errors


def load_engines(
    path: str | Path | None = None,
    *,
    project_root: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Load, strictly parse, and validate `config/engines.json`."""
    target = engines_file_path(project_root=project_root, engines_file=path, env=env)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise EngineCatalogError(f"cannot read {target}: {exc}") from exc
    try:
        doc = _strict_json_loads(text)
    except _DuplicateKeyError as exc:
        raise EngineCatalogError(f"{target}: duplicate key {exc.key!r}") from exc
    except (json.JSONDecodeError, ValueError) as exc:
        raise EngineCatalogError(f"{target}: invalid JSON: {exc}") from exc
    errors = validate_engines_doc(doc)
    if errors:
        raise EngineCatalogError(f"{target}: {'; '.join(errors)}")
    return doc


def known_recipes(
    path: str | Path | None = None,
    *,
    project_root: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return the validated recipe mapping from `config/engines.json`."""
    return load_engines(path=path, project_root=project_root, env=env)["recipes"]


def empty_lock_doc() -> dict[str, Any]:
    """Return an empty valid `engines.lock.json` document."""
    return {"schema": 1, "recipes": {}, "accepted_engines": {}, "checks": {}}


def _validate_lock_builds(
    errors: list[str],
    r_name: str,
    builds: Any,
    recipe_meta: dict[str, Any] | None,
) -> None:
    """Validate the `builds` map for one recipe entry in `engines.lock.json`."""
    where = f"recipes.{r_name}.builds"
    if not isinstance(builds, dict):
        errors.append(f"{where}: must be an object")
        return
    need_image_id = (
        recipe_meta is not None and recipe_meta.get("image_var") is not None
    )
    for build_id, build in builds.items():
        b_where = f"{where}.{build_id}"
        if not isinstance(build_id, str) or not build_id.strip():
            errors.append(f"{b_where}: build id must be a non-empty string")
        if not isinstance(build, dict):
            errors.append(f"{b_where}: must be an object")
            continue
        if "channel" in build and build["channel"] not in VALID_CHANNELS:
            errors.append(
                f"{b_where}.channel: must be one of {sorted(VALID_CHANNELS)}"
            )
        built_at = build.get("built_at")
        if not isinstance(built_at, str) or not built_at.strip():
            errors.append(f"{b_where}.built_at: must be a non-empty string")
        if not isinstance(build.get("ca_refreshed"), bool):
            errors.append(f"{b_where}.ca_refreshed: must be a boolean")
        if "base_digest" in build and build["base_digest"] is not None:
            bd = build["base_digest"]
            if not isinstance(bd, str) or not SHA256_RE.fullmatch(bd):
                errors.append(f"{b_where}.base_digest: must match ^sha256:[0-9a-f]{{64}}$")
        if "commit" in build:
            cm = build["commit"]
            if not isinstance(cm, str) or not COMMIT_RE.fullmatch(cm):
                errors.append(f"{b_where}.commit: must match {COMMIT_RE.pattern}")
        if "engine_version" in build:
            ev = build["engine_version"]
            if not isinstance(ev, str) or not ev.strip():
                errors.append(f"{b_where}.engine_version: must be a non-empty string")
        if "offload_commit" in build:
            oc = build["offload_commit"]
            if not isinstance(oc, str) or not COMMIT_RE.fullmatch(oc):
                errors.append(
                    f"{b_where}.offload_commit: must match {COMMIT_RE.pattern}"
                )
        if "sycl_target" in build:
            st = build["sycl_target"]
            if not isinstance(st, str) or not SYCL_TARGET_RE.fullmatch(st):
                errors.append(
                    f"{b_where}.sycl_target: must match {SYCL_TARGET_RE.pattern}"
                )
        for path_key in ("overlay_dir", "checkout_dir", "python_bin", "engine_bin"):
            if path_key not in build:
                continue
            if not _lock_abs_path(build[path_key]):
                errors.append(
                    f"{b_where}.{path_key}: must be a non-empty absolute path "
                    "without NUL or surrogates"
                )
        for hex_key in ("engine_sha256", "engine_asset_sha256"):
            if hex_key not in build:
                continue
            hv = build[hex_key]
            if not isinstance(hv, str) or not HEX64_RE.fullmatch(hv):
                errors.append(
                    f"{b_where}.{hex_key}: must match {HEX64_RE.pattern}"
                )
        if "local_tag" in build:
            lt = build["local_tag"]
            if not isinstance(lt, str) or not lt.strip():
                errors.append(f"{b_where}.local_tag: must be a non-empty string")
        if need_image_id or "image_id" in build:
            img_id = build.get("image_id")
            if not isinstance(img_id, str) or not SHA256_RE.fullmatch(img_id):
                errors.append(
                    f"{b_where}.image_id: must match ^sha256:[0-9a-f]{{64}}$"
                )


def validate_lock_doc(
    doc: Any,
    recipes: Mapping[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Validate an `engines.lock.json` document against schema and optional catalog."""
    if not isinstance(doc, dict):
        return ["lock file must be a JSON object"]
    errors: list[str] = []
    if _unsafe_text(doc):
        errors.append("lock file contains NUL or unpaired surrogate characters")
    schema = doc.get("schema")
    if isinstance(schema, bool) or schema != 1:
        errors.append("schema: must be 1")

    doc_recipes = doc.get("recipes")
    if not isinstance(doc_recipes, dict):
        errors.append("recipes: must be an object")
    else:
        for r_name, r_entry in doc_recipes.items():
            if not isinstance(r_name, str) or not RECIPE_RE.fullmatch(r_name):
                errors.append(f"recipes.{r_name}: invalid recipe name")
            elif recipes is not None and r_name not in recipes:
                errors.append(f"recipes.{r_name}: unknown recipe {r_name!r}")
            if not isinstance(r_entry, dict):
                errors.append(f"recipes.{r_name}: must be an object")
                continue
            builds = r_entry.get("builds")
            recipe_meta = recipes.get(r_name) if recipes is not None else None
            _validate_lock_builds(errors, str(r_name), builds, recipe_meta)
            active = r_entry.get("active_build")
            if active is not None:
                if not isinstance(active, str) or not active.strip():
                    errors.append(
                        f"recipes.{r_name}.active_build: must be a non-empty string or null"
                    )
                elif isinstance(builds, dict) and active not in builds:
                    errors.append(
                        f"recipes.{r_name}.active_build {active!r} is not in builds"
                    )

    if "accepted_engines" in doc and not isinstance(doc["accepted_engines"], dict):
        errors.append("accepted_engines: must be an object")

    if "checks" in doc:
        checks = doc["checks"]
        if not isinstance(checks, dict):
            errors.append("checks: must be an object")
        else:
            for c_name, c_entry in checks.items():
                if not isinstance(c_entry, dict):
                    errors.append(f"checks.{c_name}: must be an object")
                    continue
                if c_entry.get("status") not in {"passed", "failed"}:
                    errors.append(
                        f"checks.{c_name}.status: must be 'passed' or 'failed'"
                    )
                checked_at = c_entry.get("checked_at")
                if not isinstance(checked_at, str) or not checked_at.strip():
                    errors.append(
                        f"checks.{c_name}.checked_at: must be a non-empty string"
                    )
    return errors


def _recovery_hint(data_path: Path, recipe: str = "<recipe>") -> str:
    """Return backup-restore and rebuild guidance for a corrupt lock file."""
    bak_path = data_path / "engines.lock.json.bak"
    lock_path = data_path / "engines.lock.json"
    return (
        f"restore with `cp {bak_path} {lock_path}` "
        f"or rebuild with `local-build.sh engine build {recipe}`"
    )


def _parse_and_validate_lock(
    raw: bytes,
    lock_path: Path,
    data_path: Path,
    recipes: Mapping[str, dict[str, Any]] | None,
    recipe_hint: str,
) -> dict[str, Any]:
    """Decode and validate raw `engines.lock.json` bytes, failing closed with hints."""
    try:
        text = raw.decode("utf-8")
        doc = _strict_json_loads(text)
    except _DuplicateKeyError as exc:
        detail = f"duplicate key {exc.key!r}"
        raise EngineLockError(
            f"engines.lock.json at {lock_path} is corrupt or invalid ({detail}); "
            f"{_recovery_hint(data_path, recipe_hint)}"
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise EngineLockError(
            f"engines.lock.json at {lock_path} is corrupt or invalid ({exc}); "
            f"{_recovery_hint(data_path, recipe_hint)}"
        ) from exc
    errors = validate_lock_doc(doc, recipes=recipes)
    if errors:
        detail = "; ".join(errors)
        raise EngineLockError(
            f"engines.lock.json at {lock_path} is corrupt or invalid ({detail}); "
            f"{_recovery_hint(data_path, recipe_hint)}"
        )
    return doc


def read_lock(
    data_dir: str | Path,
    *,
    recipes: Mapping[str, dict[str, Any]] | None = None,
    recipe_hint: str = "<recipe>",
) -> dict[str, Any] | None:
    """Read and validate `$A770B_DATA/engines.lock.json` without creating files."""
    data_path = Path(data_dir)
    lock_path = data_path / "engines.lock.json"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        detail = (
            "refusing symlink lock file"
            if exc.errno == errno.ELOOP
            else str(exc)
        )
        raise EngineLockError(
            f"engines.lock.json at {lock_path} is corrupt or invalid ({detail}); "
            f"{_recovery_hint(data_path, recipe_hint)}"
        ) from exc
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
    except OSError as exc:
        raise EngineLockError(
            f"engines.lock.json at {lock_path} is corrupt or invalid ({exc}); "
            f"{_recovery_hint(data_path, recipe_hint)}"
        ) from exc
    finally:
        os.close(fd)
    return _parse_and_validate_lock(raw, lock_path, data_path, recipes, recipe_hint)


def _resolve_lock_timeout(
    timeout_s: float | None,
    env: Mapping[str, str] | None,
) -> float:
    """Return the flock wait timeout from argument, environment, or default."""
    if timeout_s is not None:
        return float(timeout_s)
    environ = env if env is not None else os.environ
    raw = environ.get("A770B_ENGINES_LOCK_TIMEOUT_S", "")
    if raw:
        try:
            val = float(raw)
        except ValueError as exc:
            raise EngineLockError(
                f"invalid A770B_ENGINES_LOCK_TIMEOUT_S {raw!r}"
            ) from exc
        if val < 0:
            raise EngineLockError(
                f"A770B_ENGINES_LOCK_TIMEOUT_S must be non-negative (got {raw!r})"
            )
        return val
    return DEFAULT_LOCK_TIMEOUT_S


def _acquire_flock(flock_path: Path, timeout: float) -> int:
    """Open `flock_path` without following symlinks and take an exclusive flock."""
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(flock_path), flags, 0o600)
    except OSError as exc:
        raise EngineLockError(f"cannot open lock file {flock_path}: {exc}") from exc
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise EngineLockError(
                        f"cannot lock {flock_path}: {exc}"
                    ) from exc
                if time.monotonic() >= deadline:
                    raise EngineLockTimeoutError(
                        f"timed out after {timeout:.2f}s waiting for {flock_path}"
                    ) from exc
                time.sleep(_LOCK_RETRY_SLEEP_S)
    except Exception:
        os.close(fd)
        raise


def update_lock(
    data_dir: str | Path,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    timeout_s: float | None = None,
    recipes: Mapping[str, dict[str, Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Mutate `$A770B_DATA/engines.lock.json` under exclusive flock with `.bak` backup.

    Lock ordering contract across the harness:
    `card_lock (FD 9) -> seat_lock (FD 7) -> engines.lock.flock -> models.lock.flock`.
    """
    timeout = _resolve_lock_timeout(timeout_s, env)
    data_path = Path(data_dir)
    if data_path.is_symlink():
        raise EngineLockError(f"refusing symlink data directory {data_path}")
    try:
        data_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EngineLockError(f"cannot create data directory {data_path}: {exc}") from exc
    if data_path.is_symlink() or not data_path.is_dir():
        raise EngineLockError(f"data path {data_path} is not a real directory")

    flock_path = data_path / "engines.lock.flock"
    lock_path = data_path / "engines.lock.json"
    bak_path = data_path / "engines.lock.json.bak"
    for path in (flock_path, lock_path, bak_path):
        if path.is_symlink():
            raise EngineLockError(f"refusing symlink path {path}")

    fd = _acquire_flock(flock_path, timeout)
    try:
        for path in (lock_path, bak_path):
            if path.is_symlink():
                raise EngineLockError(f"refusing symlink path {path}")
        raw_existing: bytes | None = None
        if lock_path.exists():
            try:
                raw_existing = lock_path.read_bytes()
            except OSError as exc:
                raise EngineLockError(
                    f"engines.lock.json at {lock_path} is corrupt or invalid ({exc}); "
                    f"{_recovery_hint(data_path)}"
                ) from exc
            current_doc = _parse_and_validate_lock(
                raw_existing, lock_path, data_path, recipes, "<recipe>"
            )
        else:
            current_doc = empty_lock_doc()

        updated = mutator(copy.deepcopy(current_doc))
        errors = validate_lock_doc(updated, recipes=recipes)
        if errors:
            raise EngineLockError(
                f"updated engines.lock.json failed validation: {'; '.join(errors)}"
            )
        if raw_existing is not None:
            _atomic_write_bytes(bak_path, raw_existing)
        else:
            _atomic_write_json(bak_path, updated)
        _atomic_write_json(lock_path, updated)
        return updated
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_compose_env_var(env_file: str | Path, var: str) -> str:
    """Read `var` from a compose `.env` file (last match wins, outer quotes stripped)."""
    if not env_file:
        return ""
    path = Path(env_file)
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    pattern = re.compile(rf"^\s*{re.escape(var)}=(.*)$")
    matched = ""
    for line in lines:
        cleaned = line.rstrip("\r\n")
        m = pattern.match(cleaned)
        if m:
            matched = m.group(1)
    if len(matched) >= 2 and (
        (matched[0] == '"' and matched[-1] == '"')
        or (matched[0] == "'" and matched[-1] == "'")
    ):
        matched = matched[1:-1]
    return matched


def default_recipe_for(
    engine: str = "",
    backend: str = "",
    *,
    row_recipe: str = "",
    row_vllm_image: str = "",
) -> str | None:
    """Choose the default recipe id while keeping legacy pinned vLLM rows isolated."""
    if row_recipe:
        return row_recipe
    if backend == "vllm" and row_vllm_image:
        # Legacy rows that pin vllm_image without engine_tested.recipe must not inherit
        # the stock vllm lock build.
        return None
    return BACKEND_RECIPE.get(backend) or None


def resolve_image(
    backend: str,
    *,
    data_dir: str | Path = "",
    compose_env_file: str | Path = "",
    engine: str = "",
    row_recipe: str = "",
    row_vllm_image: str = "",
    env: Mapping[str, str] | None = None,
    engines_file: str | Path | None = None,
) -> dict[str, str]:
    """Resolve a container image with precedence `env > lock > row > legacy`."""
    var = IMAGE_VARS.get(backend, "")
    environ = env if env is not None else os.environ
    recipes: dict[str, dict[str, Any]] | None = None
    mismatch = ""
    effective_row = row_recipe
    if row_recipe:
        catalog_path = engines_file_path(engines_file=engines_file, env=environ)
        if catalog_path.exists():
            recipes = known_recipes(catalog_path, env=environ)
            catalog_backend = str((recipes.get(row_recipe) or {}).get("backend") or "")
            if catalog_backend and catalog_backend != backend:
                # The row names a recipe for a different backend. Use what a row
                # with no recipe gets, so the lock and the legacy hint follow it.
                effective_row = ""
                mismatch = (
                    f"note: row recipe {row_recipe} is catalog backend "
                    f"{catalog_backend}, not served backend {backend}"
                )
    recipe = (
        default_recipe_for(
            engine,
            backend,
            row_recipe=effective_row,
            row_vllm_image=row_vllm_image,
        )
        or ""
    )

    def finish(result: dict[str, str]) -> dict[str, str]:
        other = result.get("notice") or ""
        if mismatch and other:
            result["notice"] = f"{mismatch}; {other}"
        elif mismatch:
            result["notice"] = mismatch
        return result

    if not var:
        return finish(
            {
                "var": "",
                "image": "",
                "source": "",
                "recipe": recipe,
                "build_id": "",
                "notice": "",
            }
        )

    if recipe:
        if recipes is None:
            catalog_path = engines_file_path(engines_file=engines_file, env=environ)
            if catalog_path.exists():
                recipes = known_recipes(catalog_path, env=environ)
        if recipes and recipe in recipes and recipes[recipe].get("image_var") != var:
            raise EngineStateError(
                f"recipe {recipe!r} uses {recipes[recipe].get('image_var')}, "
                f"not {var} for backend {backend}"
            )

    # Outer caller already resolved and exported the image; propagate without re-warning.
    propagated_source = environ.get("A770B_IMAGE_SOURCE", "")
    if (
        propagated_source in _PROPAGATED_SOURCES
        and environ.get("A770B_IMAGE_SOURCE_VAR") == var
        and environ.get(var)
    ):
        return {
            "var": var,
            "image": environ[var],
            "source": propagated_source,
            "recipe": recipe,
            "build_id": "",
            "notice": "",
        }

    env_val = environ.get(var, "")
    if env_val:
        return finish(
            {
                "var": var,
                "image": env_val,
                "source": "env",
                "recipe": recipe,
                "build_id": "",
                "notice": f"note: {var} set in environment — bypassing engine state",
            }
        )

    if data_dir and recipe:
        lock_doc = read_lock(data_dir, recipes=recipes, recipe_hint=recipe)
        if lock_doc is not None:
            rec_entry = (lock_doc.get("recipes") or {}).get(recipe) or {}
            active_build = rec_entry.get("active_build") or ""
            builds = rec_entry.get("builds") or {}
            image_id = (
                (builds.get(active_build) or {}).get("image_id") or ""
                if active_build
                else ""
            )
            if image_id:
                return finish(
                    {
                        "var": var,
                        "image": image_id,
                        "source": "lock",
                        "recipe": recipe,
                        "build_id": active_build,
                        "notice": "",
                    }
                )

    if backend == "vllm" and row_vllm_image:
        return finish(
            {
                "var": var,
                "image": row_vllm_image,
                "source": "row",
                "recipe": recipe,
                "build_id": "",
                "notice": "",
            }
        )

    legacy_val = read_compose_env_var(compose_env_file, var) if compose_env_file else ""
    if legacy_val:
        hint_recipe = recipe or BACKEND_RECIPE.get(backend, backend)
        return finish(
            {
                "var": var,
                "image": legacy_val,
                "source": "legacy",
                "recipe": hint_recipe,
                "build_id": "",
                "notice": (
                    f"note: using {var} from {compose_env_file} "
                    f"(no engines.lock.json build for {hint_recipe}; "
                    f"run local-build.sh engine build {hint_recipe})"
                ),
            }
        )

    return finish(
        {
            "var": var,
            "image": "",
            "source": "",
            "recipe": recipe,
            "build_id": "",
            "notice": "",
        }
    )


def _cmd_check(args: argparse.Namespace) -> int:
    try:
        load_engines(args.engines_file)
    except EngineStateError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 2
    return 0


def _cmd_resolve_image(args: argparse.Namespace) -> int:
    try:
        result = resolve_image(
            args.backend,
            data_dir=args.data_dir,
            compose_env_file=args.compose_env_file,
            engine=args.engine,
            row_recipe=args.recipe,
            row_vllm_image=args.row_vllm_image,
            engines_file=args.engines_file,
        )
        if _unsafe_text(result):
            raise EngineStateError(
                "resolved image metadata contains NUL or unpaired surrogate characters"
            )
    except EngineStateError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 2

    if args.shell:
        for env_key, field in (
            ("A770B_RESOLVED_IMAGE_VAR", "var"),
            ("A770B_RESOLVED_IMAGE", "image"),
            ("A770B_RESOLVED_IMAGE_SOURCE", "source"),
            ("A770B_RESOLVED_IMAGE_RECIPE", "recipe"),
            ("A770B_RESOLVED_IMAGE_NOTICE", "notice"),
        ):
            print(f"{env_key}={_sh_single_quote(result[field])}")
    else:
        print(json.dumps(result))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Engine recipe catalog and lock-state resolver."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_p = subparsers.add_parser("check", help="Validate config/engines.json.")
    check_p.add_argument("--engines-file", default=None, help="Path to engines.json")

    res_p = subparsers.add_parser(
        "resolve-image",
        help="Resolve container image using env > lock > row > legacy precedence.",
    )
    res_p.add_argument("--backend", required=True)
    res_p.add_argument("--engine", default="")
    res_p.add_argument("--recipe", default="")
    res_p.add_argument("--row-vllm-image", default="")
    res_p.add_argument("--data-dir", default="")
    res_p.add_argument("--compose-env-file", default="")
    res_p.add_argument("--engines-file", default=None)
    fmt = res_p.add_mutually_exclusive_group()
    fmt.add_argument("--shell", action="store_true", help="Emit POSIX shell assignments")
    fmt.add_argument("--json", action="store_true", help="Emit JSON output")

    args = parser.parse_args(argv)
    if args.command == "check":
        return _cmd_check(args)
    if args.command == "resolve-image":
        return _cmd_resolve_image(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
