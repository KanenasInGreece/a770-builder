#!/usr/bin/env python3
"""Check a profile on the installed engine build, and decide whether serve or run may start.

The record is one entry in engines.lock.json. The label is computed when it is
printed, from the lock and the row, so a restart does not drop it. Speed is
stored and never decides pass or fail. bench_speed.sh is not used: it refuses
while a server is up and runs a GPU bench. The 8k rates come from one loopback
completion's own timings.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import engine_evidence
import engine_record
import engine_state
import live_backend
import model_resolve
import profiling_contract
import strata_attach
import strata_managed

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SHA_IN_IMAGE = re.compile(r"sha256:[0-9a-fA-F]{64}")
BUILD_NUM = re.compile(r"^b(\d+)$")
PROBE_NAME = "probe_ping"
PROBE_ARGS = {"n": 1}
CODE_LIMIT = 8192
READ_LIMIT = 1_000_000
SPEED_TOKENS = 8192
UNMAPPED = "running image does not match engines.lock.json"
LEGACY_LABEL = "legacy pin; build unverified against row"
# Reported in this order. Speed never fails the check. `record` is the lock write
# after every probe passed, and only then is it the failing step.
STEP_ORDER = ("load", "tool-call", "code-edit", "depth", "speed", "record")


class CheckError(Exception):
    """A check or gate stop that is not a graded step failure."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _present(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _triple(build_id: str, fields: dict | None) -> dict[str, str]:
    """Identity fields that are present. An empty string is the same as absent."""
    out: dict[str, str] = {}
    if _present(build_id):
        out["build"] = _present(build_id)
    for key in ("commit", "base_digest"):
        text = _present((fields or {}).get(key))
        if text:
            out[key] = text
    return out


def builds_match(installed: dict[str, str], tested: dict[str, str]) -> bool:
    """True when the fields both sides state agree.

    A build, commit, or base_digest present on only one side is not a difference.
    Commits match by prefix, the same rule as engine_build._commit_matches.
    """
    import engine_build

    for key in ("build", "commit", "base_digest"):
        left = _present(installed.get(key))
        right = _present(tested.get(key))
        if not left or not right:
            continue
        if key == "commit":
            if not engine_build._commit_matches(left, right):
                return False
        elif left != right:
            return False
    return True


def relation(installed_build: str, tested_build: str) -> str:
    """newer, older, or different. Numeric bN order is only for a llama.cpp-style id."""
    left = BUILD_NUM.fullmatch(installed_build or "")
    right = BUILD_NUM.fullmatch(tested_build or "")
    if not left or not right:
        return "different"
    a, b = int(left.group(1)), int(right.group(1))
    if a > b:
        return "newer"
    if a < b:
        return "older"
    return "different"


def differ_phrase(installed_build: str, tested_build: str) -> str:
    rel = relation(installed_build, tested_build)
    return f"{rel} build {installed_build} (row measured on {tested_build})"


def _join(parts: list[str]) -> str:
    return "; ".join(part for part in parts if part)


def pin_digest(image: str) -> str:
    found = SHA_IN_IMAGE.search(image or "")
    if not found:
        return ""
    return "sha256:" + found.group(0).split(":", 1)[1].lower()


def norm_image(image: str) -> str:
    return pin_digest(image)


def check_key(card: str, mode: str, profile: str, build: str, model_hash: str) -> str:
    parts = (card, mode, profile, build, model_hash)
    if any(("|" in part) or (not part) for part in parts):
        raise CheckError("check key needs card, mode, profile, build and model hash, with no '|'")
    return "|".join(parts)


def accept_key(recipe: str, build: str) -> str:
    if (not recipe) or (not build) or ("|" in recipe) or ("|" in build):
        raise CheckError("acceptance needs a recipe and a build, with no '|'")
    return f"{recipe}|{build}"


def _catalog(env: dict[str, str]):
    try:
        return engine_state.known_recipes(env=env)
    except engine_state.EngineStateError:
        return None


def _read_lock(data_dir: str, env: dict[str, str]):
    if not data_dir:
        return None
    recipes = _catalog(env)
    return engine_state.read_lock(data_dir, recipes=recipes)


def _profiles_file(env: dict[str, str]) -> Path:
    explicit = _present(env.get("A770B_PROFILES_FILE"))
    if explicit:
        return Path(explicit)
    card = _present(env.get("A770B_CARD"))
    mode = _present(env.get("A770B_CARD_MODE")) or "display"
    project = _present(env.get("A770B_PROJECT")) or str(ROOT)
    return Path(project) / "config" / "registry" / f"{card}.{mode}.json"


def load_profile(name: str, env: dict[str, str]) -> dict:
    path = _profiles_file(env)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CheckError(f"cannot read registry {path}: {exc}") from exc
    profiles = data.get("profiles") if isinstance(data, dict) else None
    row = profiles.get(name) if isinstance(profiles, dict) else None
    if not isinstance(row, dict):
        raise CheckError(f"profile {name} is not in {path}")
    return row


def _engine_of(row: dict) -> str:
    engine = _present(row.get("engine"))
    if engine:
        return engine
    backend = _present(row.get("backend"))
    if backend in ("vllm", "sglang", "strata"):
        return backend
    return "llama.cpp"


def _recipe_of(row: dict, env: dict[str, str]) -> str:
    tested = row.get("engine_tested") if isinstance(row.get("engine_tested"), dict) else {}
    named = _present(tested.get("recipe")) or _present(row.get("recipe"))
    if named:
        return named
    chosen = engine_state.default_recipe_for(
        _engine_of(row),
        _present(row.get("backend")),
        row_recipe="",
        row_vllm_image=_present(row.get("vllm_image")),
    )
    return chosen or ""


def _compose_env_file(backend: str, env: dict[str, str]) -> str:
    """The ``.env`` beside the compose file ``select_serve_envelope`` assigns.

    Serve replaces ``A770B_COMPOSE_ENV_FILE`` with that sibling before it reads
    an image. A value already set does not choose a different file.
    """
    names = {
        "vulkan": "a770-vulkan.env",
        "sycl": "a770-sycl.env",
        "vllm": "vllm.env",
        "sglang": "b70-sglang.env",
    }
    name = names.get(backend)
    if not name:
        return ""
    project = _present(env.get("A770B_PROJECT")) or str(ROOT)
    path = Path(project) / "compose" / name
    return str(path) if path.is_file() else ""


def _active(lock: dict | None, recipe: str) -> tuple[str, dict]:
    if not lock or not recipe:
        return "", {}
    entry = (lock.get("recipes") or {}).get(recipe) or {}
    if not isinstance(entry, dict):
        return "", {}
    build_id = _present(entry.get("active_build"))
    builds = entry.get("builds") if isinstance(entry.get("builds"), dict) else {}
    build = builds.get(build_id) if build_id else None
    if not isinstance(build, dict):
        return "", {}
    return build_id, build


def _build_for_image(lock: dict | None, image: str) -> tuple[str, str, dict] | None:
    want = norm_image(image)
    if not lock or not want:
        return None
    recipes = lock.get("recipes") if isinstance(lock.get("recipes"), dict) else {}
    for recipe, entry in recipes.items():
        if not isinstance(entry, dict):
            continue
        builds = entry.get("builds") if isinstance(entry.get("builds"), dict) else {}
        for build_id, build in builds.items():
            if isinstance(build, dict) and norm_image(_present(build.get("image_id"))) == want:
                return str(recipe), str(build_id), build
    return None


def _lookup_check(lock: dict | None, key: str) -> dict | None:
    checks = (lock or {}).get("checks") if isinstance((lock or {}).get("checks"), dict) else {}
    found = checks.get(key)
    return found if isinstance(found, dict) else None


def _lookup_accept(lock: dict | None, recipe: str, build: str) -> bool:
    if not recipe or not build or not lock:
        return False
    accepted = lock.get("accepted_engines")
    if not isinstance(accepted, dict):
        return False
    try:
        key = accept_key(recipe, build)
    except CheckError:
        return False
    return isinstance(accepted.get(key), dict)


def _resolved(row: dict, env: dict[str, str]) -> dict[str, str]:
    backend = _present(row.get("backend")) or "vulkan"
    tested = row.get("engine_tested") if isinstance(row.get("engine_tested"), dict) else {}
    return engine_state.resolve_image(
        backend,
        data_dir=_present(env.get("A770B_DATA")),
        compose_env_file=_compose_env_file(backend, env),
        engine=_engine_of(row),
        row_recipe=_present(tested.get("recipe")),
        row_vllm_image=_present(row.get("vllm_image")),
        env=env,
    )


def assess(
    name: str,
    env: dict[str, str] | None = None,
    *,
    live_image: str = "",
    live_commit: str = "",
    hash_write: bool = True,
) -> dict:
    """One profile's engine situation. live_image is for a label, not for the serve gate."""
    environ = dict(os.environ if env is None else env)
    try:
        row = load_profile(name, environ)
    except CheckError as exc:
        # A candidate is named only in the shell list. It has no registry row and no engine_tested,
        # so serve and run are not gated and no label is invented.
        text = str(exc)
        if text.startswith("profile ") and " is not in " in text:
            return _situation(name, {}, "none", "", "", "", {}, False, None, False, None)
        raise
    tested_row = row.get("engine_tested") if isinstance(row.get("engine_tested"), dict) else {}
    has_tested = bool(_present(tested_row.get("recipe")) and _present(tested_row.get("build")))
    tested = _triple(_present(tested_row.get("build")), tested_row) if has_tested else {}
    recipe = _recipe_of(row, environ)
    data_dir = _present(environ.get("A770B_DATA"))
    try:
        lock = _read_lock(data_dir, environ) if data_dir else None
    except engine_state.EngineLockError as exc:
        raise CheckError(str(exc)) from exc
    resolved = _resolved(row, environ)
    source = resolved.get("source") or ""
    # Strata has no image variable. A lock build is still engine state.
    if not source and recipe and _active(lock, recipe)[0]:
        source = "lock"
    build_id, build = _active(lock, recipe)
    if live_image and lock is not None:
        mapped = _build_for_image(lock, live_image)
        if mapped is None and norm_image(live_image):
            return {
                "name": name,
                "row": row,
                "kind": "unmapped",
                "label": UNMAPPED,
                "recipe": recipe,
                "build": "",
                "tested": tested,
                "match": False,
                "check": None,
                "accepted": False,
                "lock": lock,
            }
        if mapped is not None and mapped[0] == recipe:
            build_id, build = mapped[1], mapped[2]
    installed = _triple(build_id, build)
    if live_commit and _engine_of(row) == "strata" and _present(live_commit):
        installed["commit"] = _present(live_commit)
    if source == "env":
        var = resolved.get("var") or "image"
        return _situation(name, row, "env", f"engine state bypassed ({var})", recipe, build_id, tested, False, None, False, lock)
    if not has_tested or source == "" or not build_id:
        if source in ("legacy", "row") or (source == "" and _present(resolved.get("image"))):
            image = resolved.get("image") or ""
            digest = pin_digest(image)
            want = _present(tested_row.get("base_digest"))
            label = "" if digest and want and digest == want else LEGACY_LABEL
            if not has_tested:
                label = ""
            return _situation(name, row, "legacy", label, recipe, build_id, tested, False, None, False, lock)
        return _situation(name, row, "none", "", recipe, build_id, tested, False, None, False, lock)
    matched = builds_match(installed, tested)
    model_hash = _model_hash(row, environ, write=hash_write)
    try:
        key = check_key(
            _present(row.get("card")) or _present(environ.get("A770B_CARD")) or "card",
            _present(row.get("mode")) or _present(environ.get("A770B_CARD_MODE")) or "display",
            name,
            build_id,
            model_hash,
        )
    except CheckError:
        key = ""
    found = _lookup_check(lock, key) if key else None
    accepted = _lookup_accept(lock, recipe, build_id)
    return _situation(name, row, "lock", "", recipe, build_id, tested, matched, found, accepted, lock, key=key)


def _situation(name, row, kind, label, recipe, build, tested, matched, found, accepted, lock, key=""):
    return {
        "name": name,
        "row": row,
        "kind": kind,
        "label": label,
        "recipe": recipe,
        "build": build,
        "tested": tested,
        "match": matched,
        "check": found,
        "accepted": accepted,
        "lock": lock,
        "key": key,
    }


def _combine_digests(digests: list[str]) -> str:
    if len(digests) == 1:
        return digests[0]
    if not digests:
        return "missing"
    return hashlib.sha256("\n".join(digests).encode("utf-8")).hexdigest()


def _cached_only_hash(path: Path, cache: Path | None) -> str:
    """A hash already stored for this weight. A miss does not read the file or write the cache."""
    if cache is None or not cache.is_file():
        return "missing"
    try:
        loaded, _dirty = engine_evidence._load_hash_cache(cache)
    except (OSError, ValueError):
        return "missing"
    files: list[Path] = []
    if path.is_file():
        files = [path]
    elif path.is_dir():
        for root, dirs, names in os.walk(path):
            dirs[:] = sorted(item for item in dirs if not item.startswith("."))
            for name in sorted(names):
                if name.startswith("."):
                    continue
                candidate = Path(root) / name
                if candidate.is_file():
                    files.append(candidate)
    else:
        return "missing"
    digests: list[str] = []
    for item in files:
        try:
            real = os.path.realpath(item)
            st = os.stat(real)
        except OSError:
            return "missing"
        cached = loaded.get(real)
        if not engine_evidence._is_valid_cached_hash(cached, int(st.st_size), int(st.st_mtime_ns)):
            return "missing"
        digests.append(cached["sha256"])
    return _combine_digests(sorted(digests))


def _model_hash(row: dict, env: dict[str, str], *, write: bool = True) -> str:
    """sha256 of one weight file, or of the sorted digests. A cache hit is not hashed again.

    write=False is the read-only path (status, menu): an existing cache entry is used,
    and a miss does not read the weight or create the cache.
    """
    model = _present(row.get("model"))
    if not model:
        return "missing"
    notes: list[str] = []
    try:
        found = model_resolve.locate(model, None, None, set(), notes)
        path = found.path
    except (OSError, TypeError, AttributeError):
        return "missing"
    if not path or not os.path.exists(path):
        return "missing"
    cache = None
    data_dir = _present(env.get("A770B_DATA"))
    if data_dir:
        cache = Path(data_dir) / "model-hashes.json"
    if not write:
        return _cached_only_hash(Path(path), cache)
    try:
        rows = engine_evidence.model_weight_hashes(Path(path), cache)
    except (OSError, FileNotFoundError):
        return "missing"
    digests = sorted(_present(item.get("sha256")) for item in rows if _present(item.get("sha256")))
    return _combine_digests(digests)


def display_label(sit: dict, *, override: bool = False) -> str:
    """The sentence to print. Empty when this state carries no label."""
    if sit.get("kind") != "lock":
        return sit.get("label") or ""
    tested_build = (sit.get("tested") or {}).get("build") or ""
    installed = sit.get("build") or ""
    base = "" if sit.get("match") else differ_phrase(installed, tested_build)
    found = sit.get("check") if isinstance(sit.get("check"), dict) else None
    status = (found or {}).get("status")
    if status == "failed":
        step = _present((found or {}).get("failing_step")) or "load"
        parts = [base, f"check failed at {step}"]
        if override:
            parts.append("override")
        return _join(parts)
    if sit.get("match"):
        return ""
    if status == "passed":
        return _join([base, f"checked on {installed}, kit not rerun"])
    if sit.get("accepted"):
        return _join([base, "accepted, not checked"])
    if override and base:
        return _join([base, "override"])
    return base


def refusal_text(sit: dict) -> str:
    """What serve and run print when they do not start."""
    tested_build = (sit.get("tested") or {}).get("build") or ""
    recipe = sit.get("recipe") or "recipe"
    name = sit.get("name") or "profile"
    engine = _engine_of(sit.get("row") or {})
    if engine not in ("llama.cpp", "vllm", "sglang", "strata"):
        engine = "llama.cpp"
    found = sit.get("check") if isinstance(sit.get("check"), dict) else None
    if found and found.get("status") == "failed":
        step = _present(found.get("failing_step")) or "load"
        return (
            f"check failed at {step}\n"
            f"The tested build is {tested_build}. "
            f"Build or switch to it, or pass --override-check.\n"
            f"  local-build.sh engine build {recipe} --build {tested_build}\n"
            f"  local-build.sh serve {name} --override-check"
        )
    installed = sit.get("build") or ""
    return (
        f"installed build {installed} differs from the row's {tested_build}.\n"
        "accept and run check (checked on this build, kit not rerun), "
        "qualify on this build, or build or switch to the tested build. "
        "To run this build without that, pass --override-check.\n"
        f"  local-build.sh check {name}\n"
        f"  local-build.sh qualify start --engine {engine} --model {name}\n"
        f"  local-build.sh engine build {recipe} --build {tested_build}\n"
        f"  local-build.sh serve {name} --accept-build"
    )


def decide(sit: dict, *, intent: str, accept: bool, override: bool, attached: bool) -> tuple[bool, str, str]:
    """(proceed, label, refusal). Acceptance lets a differing build run; a failed check still blocks."""
    if sit.get("kind") == "unmapped":
        return True, UNMAPPED, ""
    label = display_label(sit, override=override and intent != "check")
    if attached:
        if sit.get("kind") == "lock" and not sit.get("match") and sit.get("accepted"):
            label = display_label({**sit, "accepted": True}, override=False)
        if accept and sit.get("kind") == "lock" and not sit.get("match"):
            copied = dict(sit)
            copied["accepted"] = True
            failed = isinstance(sit.get("check"), dict) and sit["check"].get("status") == "failed"
            if not failed:
                copied["check"] = None
            label = display_label(copied, override=False)
        return True, label, ""
    # An explicit measurement still starts. When serve would refuse, the label says so.
    if intent == "measure":
        proceed, _serve_label, _refusal = decide(
            sit, intent="serve", accept=accept, override=override, attached=attached,
        )
        if proceed:
            return True, label, ""
        note = "measurement skipped the gate"
        found = sit.get("check") if isinstance(sit.get("check"), dict) else None
        if found and found.get("status") == "failed":
            note = "measurement skipped the gate; a failed check was passed over"
        return True, _join([label, note]), ""
    # A check records the lock build. An image variable would start a different image, so refuse before serve.
    if intent == "check":
        if sit.get("kind") == "env":
            bypass = sit.get("label") or "engine state bypassed"
            return False, bypass, f"{bypass}. Unset the image variable to check the installed build."
        if sit.get("kind") != "lock":
            return False, label, (
                "check needs an installed build in engines.lock.json for this profile's recipe"
            )
        return True, label, ""
    if sit.get("kind") != "lock":
        return True, label, ""
    found = sit.get("check") if isinstance(sit.get("check"), dict) else None
    # The measured build is the fallback. A failed check of that same build is a label, not a refusal.
    if sit.get("match"):
        return True, display_label(sit, override=override), ""
    if found and found.get("status") == "failed":
        if override:
            return True, display_label(sit, override=True), ""
        return False, display_label(sit, override=False), refusal_text(sit)
    if found and found.get("status") == "passed":
        return True, display_label(sit), ""
    if sit.get("accepted") or accept:
        copied = dict(sit)
        copied["accepted"] = True
        copied["check"] = None
        return True, display_label(copied), ""
    if override:
        return True, display_label(sit, override=True), ""
    return False, display_label(sit), refusal_text(sit)


def _record_accept(data_dir: str, env: dict[str, str], recipe: str, build: str) -> None:
    key = accept_key(recipe, build)
    when = _now()

    def mutate(doc: dict) -> dict:
        accepted = doc.get("accepted_engines")
        if not isinstance(accepted, dict):
            doc["accepted_engines"] = {}
            accepted = doc["accepted_engines"]
        accepted[key] = {"accepted_at": when}
        return doc

    engine_state.update_lock(data_dir, mutate, recipes=_catalog(env), env=env)


def _emit_check_failed(step: str, *, later_unrun: bool = True) -> None:
    """One verdict line. Probe names after `step` did not run.

    `record` is the lock write, not a probe. It is named only when that write
    is the failure, so it is not listed as a step that did not run.
    """
    if later_unrun:
        probes = [name for name in STEP_ORDER if name != "record"]
        if step not in STEP_ORDER:
            for name in probes:
                print(f"{name}: not run")
        else:
            seen = False
            for name in probes:
                if name == step:
                    seen = True
                    continue
                if seen:
                    print(f"{name}: not run")
    print(f"check failed: {step}")


def _print_probe_context(sit: dict, failing: str, message: str) -> None:
    if message:
        print(message, file=sys.stderr)
    tested = (sit.get("tested") or {}).get("build")
    if not tested:
        return
    body = refusal_text({**sit, "check": {"status": "failed", "failing_step": failing}})
    kept = [line for line in body.splitlines() if not line.startswith("check failed at ")]
    if kept:
        print("\n".join(kept), file=sys.stderr)


def cmd_loopback(env: dict[str, str]) -> int:
    host = _present(env.get("A770B_HOST")) or "127.0.0.1"
    if live_backend.remote_cannot_switch(host):
        print(f"check refused: {host} is not loopback", file=sys.stderr)
        _emit_check_failed("loopback")
        return 2
    return 0


def cmd_gate(args, env: dict[str, str]) -> int:
    # serve and run may attach or start on a host the operator named. check may not.
    if args.intent == "check" and cmd_loopback(env) != 0:
        return 2
    try:
        sit = assess(args.profile, env)
    except CheckError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 2
    if args.accept_build and sit.get("recipe") and sit.get("build"):
        data_dir = _present(env.get("A770B_DATA"))
        if not data_dir:
            print("⛔ --accept-build needs A770B_DATA", file=sys.stderr)
            return 2
        try:
            _record_accept(data_dir, env, sit["recipe"], sit["build"])
        except (CheckError, engine_state.EngineLockError) as exc:
            print(f"⛔ {exc}", file=sys.stderr)
            return 2
        sit = assess(args.profile, env)
    proceed, label, refusal = decide(
        sit,
        intent=args.intent,
        accept=bool(args.accept_build),
        override=bool(args.override_check),
        attached=bool(args.attached),
    )
    if label:
        print(label)
    if not proceed:
        print(refusal, file=sys.stderr)
        return 2
    return 0


def _timeout(env: dict[str, str]) -> float:
    raw = _present(env.get("A770B_CHECK_HTTP_TIMEOUT")) or "60"
    try:
        value = float(raw)
    except ValueError as exc:
        raise CheckError(f"A770B_CHECK_HTTP_TIMEOUT must be a number (got {raw!r})") from exc
    if value <= 0:
        raise CheckError("A770B_CHECK_HTTP_TIMEOUT must be greater than 0")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A check talks to loopback only. A redirect is a failed step, not a second request."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _key(env: dict[str, str]) -> str:
    path = _present(env.get("A770B_API_KEY_FILE"))
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.readline().strip()
    except OSError:
        return ""


def _request(env: dict[str, str], method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    host = _present(env.get("A770B_HOST")) or "127.0.0.1"
    if live_backend.remote_cannot_switch(host):
        raise CheckError(f"{host} is not loopback")
    port = _present(env.get("A770B_PORT")) or "7890"
    url = f"http://{host}:{port}{path}"
    parsed = urllib.parse.urlparse(url)
    if live_backend.remote_cannot_switch(parsed.hostname or ""):
        raise CheckError(f"{parsed.hostname} is not loopback")
    req = urllib.request.Request(url, data=body, method=method)
    token = _key(env)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with _opener().open(req, timeout=_timeout(env)) as resp:
            return int(resp.status), resp.read(READ_LIMIT)
    except urllib.error.HTTPError as exc:
        raw = exc.read(READ_LIMIT) if exc.fp is not None else b""
        return int(exc.code), raw


def _cpu_offload(extra: str) -> bool:
    """True when the row asks llama.cpp to keep work on the CPU. -ngl 99 is the full GPU offload."""
    words = (extra or "").split()
    if any(word in ("--n-cpu-moe", "-ncmoe", "--cpu-moe") for word in words):
        return True
    for index, word in enumerate(words):
        if word != "-ngl":
            continue
        if index + 1 >= len(words):
            return True
        try:
            return int(words[index + 1]) != 99
        except ValueError:
            return True
    return False


def _logs(env: dict[str, str]) -> str:
    docker = _present(env.get("A770B_DOCKER")) or "docker"
    data = _present(env.get("A770B_DATA"))
    cid = ""
    if data:
        cid_path = Path(data) / "logs" / "llamacpp-a770.cid"
        try:
            cid = cid_path.read_text(encoding="utf-8").strip()
        except OSError:
            cid = ""
    project = _present(env.get("A770B_COMPOSE_PROJECT")) or "a770"
    container = cid or f"{project}-llama-1"
    try:
        done = subprocess.run(
            [docker, "logs", container],
            check=False,
            capture_output=True,
            text=True,
            timeout=_timeout(env),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (done.stdout or "") + (done.stderr or "")


def _vram_limit(engine: str, env: dict[str, str]) -> float | None:
    def number(name: str) -> float | None:
        raw = _present(env.get(name))
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    cap = number("A770B_VRAM_CAP_GIB")
    total = number("A770B_CARD_VRAM_TOTAL")
    if engine == "vllm":
        return None if total is None else total * 0.9
    if engine == "sglang":
        return total
    return cap


def _step_load(row: dict, env: dict[str, str], vram_used: float | None) -> float | None:
    engine = _engine_of(row)
    status, _body = _request(env, "GET", "/health")
    if status != 200:
        raise StepFail("load", f"/health returned {status}")
    if engine == "llama.cpp":
        logs = _logs(env)
        confirmed = profiling_contract.confirm_started(
            "llama.cpp",
            _present(env.get("A770B_HOST")) or "127.0.0.1",
            int(_present(env.get("A770B_PORT")) or "7890"),
            logs,
            _present(env.get("A770B_API_KEY_FILE")) or None,
            timeout=min(_timeout(env), 10.0),
        )
        if not confirmed or not all(confirmed.values()):
            raise StepFail("load", "llama.cpp did not confirm metrics and verbosity")
        if not _cpu_offload(_present(row.get("extra"))):
            off = (engine_evidence.parse_llamacpp_log(logs).get("offload") or {})
            if off.get("layers") != off.get("of") or not off:
                raise StepFail("load", "llama.cpp did not offload every layer")
    else:
        code, raw = _request(env, "GET", "/v1/models")
        if code != 200:
            raise StepFail("load", f"/v1/models returned {code}")
        try:
            listed = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise StepFail("load", "/v1/models was not JSON") from exc
        ids = []
        for item in (listed.get("data") or []) if isinstance(listed, dict) else []:
            if isinstance(item, dict) and _present(item.get("id")):
                ids.append(item["id"])
        alias = _present(env.get("A770B_ALIAS")) or "local-builder"
        model = _present(row.get("model"))
        if alias not in ids and model not in ids:
            raise StepFail("load", "the served model is not in /v1/models")
        limit = _vram_limit(engine, env)
        if vram_used is None:
            if _present(env.get("A770B_ALLOW_NO_NVTOP")) == "1":
                print("post-load VRAM: not measured")
            else:
                raise StepFail("load", "post-load VRAM is not within the engine limit")
        elif limit is None or vram_used > limit:
            raise StepFail("load", "post-load VRAM is not within the engine limit")
    row_vram = row.get("vram_gib_after_load")
    if vram_used is None or isinstance(row_vram, bool) or not isinstance(row_vram, (int, float)):
        return None
    return round(float(vram_used) - float(row_vram), 3)


class StepFail(Exception):
    def __init__(self, step: str, message: str) -> None:
        super().__init__(message)
        self.step = step
        self.message = message


def _reasoning_and_budget(row: dict) -> tuple[str, Any]:
    """The kit's rule: thinking.mode, else row.reasoning, else off. Budget from thinking.budget."""
    thinking = row.get("thinking") if isinstance(row.get("thinking"), dict) else {}
    mode = thinking.get("mode") if thinking.get("mode") in ("on", "off") else None
    if mode is None and row.get("reasoning") in ("on", "off"):
        mode = row.get("reasoning")
    if mode is None:
        mode = "off"
    budget = thinking.get("budget") if "budget" in thinking else None
    return str(mode), budget


def _context_tokens(row: dict) -> int:
    ctx = row.get("ctx")
    if not isinstance(ctx, bool) and isinstance(ctx, int) and ctx > 0:
        return ctx
    useful = row.get("useful_ctx")
    if not isinstance(useful, bool) and isinstance(useful, int) and useful > 0:
        return useful
    return 0


def _reply_budget(row: dict, step: str) -> tuple[int, int]:
    """far_end_and_gen: the same far end and reply budget the kit serves with."""
    import qualify_lib

    reasoning, budget = _reasoning_and_budget(row)
    try:
        end, gen = qualify_lib.far_end_and_gen(_context_tokens(row), reasoning, budget)
    except qualify_lib.QualifyError as exc:
        raise StepFail(step, str(exc)) from exc
    return end, gen


def _sampling_fields(row: dict) -> dict[str, float]:
    sampling = row.get("sampling") if isinstance(row.get("sampling"), dict) else {}
    raw = sampling.get("temperature", 0)
    try:
        temperature = float(raw)
    except (TypeError, ValueError):
        temperature = 0.0
    fields: dict[str, float] = {"temperature": temperature}
    if "top_p" in sampling:
        try:
            fields["top_p"] = float(sampling["top_p"])
        except (TypeError, ValueError):
            pass
    return fields


def _depth_target(row: dict) -> int:
    """Prompt size for the depth step.

    A positive integer requests.max_prompt_tokens wins. Otherwise a useful_ctx
    that is the whole ctx leaves no generation room, so the probe is the far
    end, with or without a requests object. A smaller useful_ctx is already
    inside that room.
    """
    requests = row.get("requests") if isinstance(row.get("requests"), dict) else {}
    asked = requests.get("max_prompt_tokens") if requests else None
    if not isinstance(asked, bool) and isinstance(asked, int) and asked > 0:
        return asked
    end, _gen = _reply_budget(row, "depth")
    useful = row.get("useful_ctx")
    ctx = row.get("ctx")
    useful_ok = not isinstance(useful, bool) and isinstance(useful, int) and useful > 0
    ctx_ok = not isinstance(ctx, bool) and isinstance(ctx, int) and ctx > 0
    if useful_ok and ctx_ok and useful == ctx:
        if end <= 0:
            raise StepFail("depth", "the row leaves no room to generate")
        return end
    if useful_ok:
        return useful
    if end > 0:
        return end
    raise StepFail("depth", "the row has no max_prompt_tokens or useful_ctx")


def _step_tool(row: dict, env: dict[str, str]) -> None:
    alias = _present(env.get("A770B_ALIAS")) or "local-builder"
    _end, gen = _reply_budget(row, "tool-call")
    payload = {
        "model": alias,
        **_sampling_fields(row),
        "max_tokens": gen,
        "stream": True,
        "tools": [{
            "type": "function",
            "function": {
                "name": PROBE_NAME,
                "description": "Return n.",
                "parameters": {
                    "type": "object",
                    "properties": {"n": {"type": "integer"}},
                    "required": ["n"],
                },
            },
        }],
        "tool_choice": "auto",
        "messages": [{"role": "user", "content": "Call probe_ping with n set to 1."}],
    }
    status, raw = _request(
        env, "POST", "/v1/chat/completions",
        json.dumps(payload).encode("utf-8"),
        {"Content-Type": "application/json", "Accept": "text/event-stream"},
    )
    if status != 200:
        raise StepFail("tool-call", f"the tool call returned {status}")
    parsed = strata_attach.parse_sse(raw.decode("utf-8", "replace").splitlines())
    calls = parsed.get("tool_calls") or []
    if len(calls) != 1 or calls[0].get("name") != PROBE_NAME or calls[0].get("arguments") != PROBE_ARGS:
        raise StepFail("tool-call", "the stream did not call probe_ping with {\"n\": 1}")


def _extract_python(text: str) -> str:
    fenced = re.search(r"```(?:python)?\s*\n(.*?)```", text, re.S)
    body = fenced.group(1) if fenced else text
    if len(body.encode("utf-8")) > CODE_LIMIT:
        raise StepFail("code-edit", f"the reply is over {CODE_LIMIT} bytes")
    return body


def _step_code(row: dict, env: dict[str, str]) -> None:
    """Run the model's file inside sandbox_run.sh. The file is untrusted, so it is not run on the host."""
    if shutil.which("bwrap") is None or shutil.which("setpriv") is None:
        missing = "bwrap" if shutil.which("bwrap") is None else "setpriv"
        raise StepFail("code-edit", f"{missing} is not installed; the model file was not run")
    alias = _present(env.get("A770B_ALIAS")) or "local-builder"
    _end, gen = _reply_budget(row, "code-edit")
    payload = {
        "model": alias,
        **_sampling_fields(row),
        "max_tokens": gen,
        "messages": [{
            "role": "user",
            "content": "Write only a Python file add.py. It defines add(a, b) and returns a + b.",
        }],
    }
    try:
        status, raw = _request(
            env, "POST", "/v1/chat/completions",
            json.dumps(payload).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
    except (urllib.error.URLError, TimeoutError, OSError, CheckError) as exc:
        raise StepFail("code-edit", f"the edit request did not finish: {exc}") from exc
    if status != 200:
        raise StepFail("code-edit", f"the edit request returned {status}")
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
        text = body["choices"][0]["message"].get("content")
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise StepFail("code-edit", "the edit reply had no content") from exc
    if not isinstance(text, str) or not text.strip():
        raise StepFail("code-edit", "the edit reply had no content")
    source = _extract_python(text)
    import tempfile
    directory = tempfile.mkdtemp(prefix="check-code-")
    try:
        add_path = Path(directory) / "add.py"
        test_path = Path(directory) / "test_add.py"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        for path, content in (
            (add_path, source),
            (test_path, "import add\nraise SystemExit(0 if add.add(2, 3) == 5 else 1)\n"),
        ):
            fd = os.open(path, flags, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
        try:
            done = subprocess.run(
                ["bash", str(HERE / "sandbox_run.sh"), "--code-only", directory, "--", "python3", "test_add.py"],
                check=False,
                capture_output=True,
                text=True,
                timeout=_timeout(env) + 30,
            )
        except subprocess.TimeoutExpired as exc:
            raise StepFail("code-edit", "the sandbox test did not finish") from exc
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "the sandbox test failed").strip().splitlines()
            raise StepFail("code-edit", detail[-1] if detail else "the sandbox test failed")
    finally:
        import shutil as _shutil
        _shutil.rmtree(directory, ignore_errors=True)


def _tokenizer_args(row: dict, env: dict[str, str]) -> list[str]:
    engine = _engine_of(row)
    if engine == "llama.cpp":
        return ["--tokenize", "llama"]
    explicit = _present(env.get("A770B_TOKENIZER_DIR"))
    model = _present(row.get("model"))
    notes: list[str] = []
    path = ""
    if model:
        try:
            path = model_resolve.locate(model, None, None, set(), notes).path or ""
        except (OSError, TypeError, AttributeError):
            path = ""
    if engine == "strata":
        tokenizer = explicit
        if not tokenizer and path and path.endswith(".json") and os.path.isfile(path):
            try:
                doc = json.loads(Path(path).read_text(encoding="utf-8"))
                if isinstance(doc, dict):
                    tokenizer = _present(doc.get("eval_tokenizer")) or _present(doc.get("tokenizer"))
            except (OSError, json.JSONDecodeError):
                tokenizer = ""
        if not tokenizer:
            raise StepFail("depth", "the Strata config did not name a tokenizer")
        if strata_managed.is_strata_tokenizer_stub(tokenizer):
            raise StepFail(
                "depth",
                "Strata pack tokenizer is an engine stub; set A770B_TOKENIZER_DIR or eval_tokenizer in the prepared Strata config",
            )
        return ["--tokenize", "openai", "--tokenizer", tokenizer]
    if explicit:
        return ["--tokenize", "openai", "--tokenizer", explicit]
    if path and os.path.isdir(path):
        return ["--tokenize", "openai", "--tokenizer", path]
    if path:
        return ["--tokenize", "openai", "--tokenizer", str(Path(path).parent)]
    raise StepFail("depth", "no tokenizer directory for this model")


def _step_depth(row: dict, env: dict[str, str]) -> None:
    target = _depth_target(row)
    _end, gen = _reply_budget(row, "depth")
    sampling = _sampling_fields(row)
    host = _present(env.get("A770B_HOST")) or "127.0.0.1"
    port = _present(env.get("A770B_PORT")) or "7890"
    alias = _present(env.get("A770B_ALIAS")) or "local-builder"
    cmd = [
        "bash", str(HERE / "depth_probe.sh"), str(target),
        "--content-only",
        "--gen", str(gen),
        "--temperature", str(sampling["temperature"]),
        "--base-url", f"http://{host}:{port}",
        "--model", alias,
        *_tokenizer_args(row, env),
    ]
    if "top_p" in sampling:
        cmd.extend(["--top-p", str(sampling["top_p"])])
    done = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if done.stdout:
        print(done.stdout, end="" if done.stdout.endswith("\n") else "\n")
    # A question FAIL is a failed probe even when two of three still exit 0.
    # Fewer than the probe's required count is a non-zero exit. The model's
    # answer is printed first and may itself begin with FAIL:.
    failed = _depth_grade_failures(done.stdout)
    if done.returncode != 0 or failed:
        if failed:
            detail = failed[-1]
        else:
            line = (done.stderr or done.stdout or "depth probe failed").strip().splitlines()
            detail = line[-1] if line else "depth probe failed"
        raise StepFail("depth", detail)


def _depth_grade_failures(stdout: str) -> list[str]:
    """The probe's own FAIL lines, the ones just before `depth probe at N: n/3`.

    Lines inside the answer are not grades. A grade line is `FAIL: Q1`, `Q2` or `Q3`.
    """
    lines = stdout.splitlines()
    summary = None
    for index, line in enumerate(lines):
        if line.startswith("depth probe at ") and ": " in line and line.rsplit(": ", 1)[1].endswith("/3"):
            summary = index
    if summary is None:
        return []
    failed: list[str] = []
    index = summary - 1
    while index >= 0:
        line = lines[index]
        if line.startswith("  Q3 matched"):
            index -= 1
            continue
        if line.startswith("PASS: Q") or line.startswith("FAIL: Q"):
            if line.startswith("FAIL: Q"):
                failed.append(line)
            index -= 1
            continue
        break
    failed.reverse()
    return failed


def _step_speed(row: dict, env: dict[str, str]) -> dict[str, float] | None:
    """One completion. Missing timings are reported and do not fail the check."""
    alias = _present(env.get("A770B_ALIAS")) or "local-builder"
    payload = {
        "model": alias,
        "temperature": 0,
        "max_tokens": 8,
        "messages": [{"role": "user", "content": "token " * SPEED_TOKENS}],
    }
    try:
        status, raw = _request(
            env, "POST", "/v1/chat/completions",
            json.dumps(payload).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
    except (urllib.error.URLError, TimeoutError, OSError, CheckError):
        print("8k speed: not measured")
        return None
    if status != 200:
        print("8k speed: not measured")
        return None
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        print("8k speed: not measured")
        return None
    record = engine_record.completion_record(body)
    prompt = record.get("prompt_tokens")
    prefill = record.get("prefill_tps")
    decode = record.get("decode_tps")
    if not isinstance(prompt, int) or prompt < SPEED_TOKENS:
        print("8k speed: not measured")
        return None
    if isinstance(prefill, bool) or isinstance(decode, bool):
        print("8k speed: not measured")
        return None
    if not isinstance(prefill, (int, float)) or not isinstance(decode, (int, float)):
        print("8k speed: not measured")
        return None
    print(f"8k prefill_tps={prefill} decode_tps={decode}")
    return {"prefill_tps": prefill, "decode_tps": decode}


def _write_check(env: dict[str, str], key: str, entry: dict) -> None:
    data_dir = _present(env.get("A770B_DATA"))
    if not data_dir:
        raise CheckError("A770B_DATA is unset; the check record was not written")
    cleaned = {name: value for name, value in entry.items() if value is not None}

    def mutate(doc: dict) -> dict:
        checks = doc.get("checks")
        if not isinstance(checks, dict):
            doc["checks"] = {}
            checks = doc["checks"]
        checks[key] = cleaned
        return doc

    engine_state.update_lock(data_dir, mutate, recipes=_catalog(env), env=env)


def cmd_steps(args, env: dict[str, str]) -> int:
    # A host that is not loopback prints a verdict and exits 2. The other
    # verdicts in this function exit 1. A passed record exits 0.
    if cmd_loopback(env) != 0:
        return 2
    try:
        sit = assess(args.profile, env)
    except (CheckError, engine_state.EngineLockError, urllib.error.URLError, OSError) as exc:
        # steps runs only after serve. This read returned no key, so nothing new is recorded.
        print(f"⛔ {exc}", file=sys.stderr)
        _emit_check_failed("load")
        return 1
    try:
        row = sit["row"]
        if sit.get("kind") != "lock" or not sit.get("key"):
            # steps runs after serve. The gate refuses this same gap before any
            # serve, and that refusal stays exit 2 with no verdict.
            message = "check needs an installed build in engines.lock.json for this profile's recipe"
            if sit.get("key"):
                try:
                    _write_check(env, sit["key"], {
                        "status": "failed",
                        "checked_at": _now(),
                        "failing_step": "load",
                        "speeds_8k": None,
                        "vram_delta_gib": None,
                    })
                except (CheckError, engine_state.EngineLockError, urllib.error.URLError, OSError) as exc:
                    print(f"⛔ {exc}", file=sys.stderr)
            _print_probe_context(sit, "load", message)
            _emit_check_failed("load")
            return 1
        vram = None
        if args.vram_used not in (None, ""):
            try:
                vram = float(args.vram_used)
            except ValueError:
                vram = None
        delta = None
        speeds = None
        failing = ""
        message = ""
        step = "load"
        try:
            delta = _step_load(row, env, vram)
            step = "tool-call"
            _step_tool(row, env)
            step = "code-edit"
            _step_code(row, env)
            step = "depth"
            _step_depth(row, env)
            step = "speed"
            speeds = _step_speed(row, env)
        except StepFail as exc:
            failing = exc.step
            message = exc.message
        except (urllib.error.URLError, TimeoutError, OSError, CheckError) as exc:
            # A transport error or a CheckError inside a probe is a failed step.
            failing = step
            message = str(exc)
        entry = {
            "status": "failed" if failing else "passed",
            "checked_at": _now(),
            "failing_step": failing or None,
            "speeds_8k": speeds,
            "vram_delta_gib": delta,
        }
        try:
            _write_check(env, sit["key"], entry)
        except (CheckError, engine_state.EngineLockError, urllib.error.URLError, OSError) as exc:
            # A failed probe keeps its own step. When every probe passed, the
            # lock write is the step named record. CheckError, EngineLockError,
            # URLError and OSError on this write print that verdict and exit 1.
            print(f"⛔ {exc}", file=sys.stderr)
            if failing:
                _print_probe_context(sit, failing, message)
                _emit_check_failed(failing)
            else:
                _emit_check_failed("record")
            return 1
    except (CheckError, engine_state.EngineLockError) as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 2
    if failing:
        # Steps after the failure did not run. They are not a pass.
        # The verdict is the one stdout line. The refusal keeps its next command.
        _print_probe_context(sit, failing, message)
        _emit_check_failed(failing)
        return 1
    label = ""
    try:
        label = display_label(assess(args.profile, env))
    except (CheckError, engine_state.EngineLockError, urllib.error.URLError, OSError) as exc:
        # The record already says passed. This read only chooses a label.
        print(f"warning: {exc}", file=sys.stderr)
    if label:
        print(label)
    print("check passed")
    return 0


def cmd_failed(args, env: dict[str, str]) -> int:
    """Record and print a failure that happened before the probe loop, usually serve."""
    step = args.step or "serve"
    try:
        sit = assess(args.profile, env)
        key = sit.get("key") or ""
        if key:
            _write_check(env, key, {
                "status": "failed",
                "checked_at": _now(),
                "failing_step": step,
                "speeds_8k": None,
                "vram_delta_gib": None,
            })
    except (CheckError, engine_state.EngineLockError, urllib.error.URLError, OSError) as exc:
        print(f"⛔ {exc}", file=sys.stderr)
    _emit_check_failed(step)
    return 1


def _print_label(name: str, env: dict[str, str], args) -> str:
    sit = assess(
        name, env,
        live_image=getattr(args, "running_image", "") or "",
        live_commit=getattr(args, "strata_commit", "") or "",
        hash_write=False,
    )
    if sit.get("kind") == "unmapped":
        return UNMAPPED
    return display_label(sit)


def cmd_labels(args, env: dict[str, str]) -> int:
    try:
        if args.all:
            data_dir = _present(env.get("A770B_DATA"))
            lock = _read_lock(data_dir, env) if data_dir else None
            note = ""
            if args.running_image and lock is not None and norm_image(args.running_image):
                if _build_for_image(lock, args.running_image) is None:
                    note = UNMAPPED
            if note:
                print(f"*\t{note}")
                return 0
            path = _profiles_file(env)
            data = json.loads(path.read_text(encoding="utf-8"))
            profiles = data.get("profiles") if isinstance(data, dict) else {}
            if not isinstance(profiles, dict):
                return 0
            for name in profiles:
                label = _print_label(name, env, args)
                if label:
                    print(f"{name}\t{label}")
            return 0
        label = _print_label(args.profile, env, args)
    except (CheckError, engine_state.EngineLockError, OSError, json.JSONDecodeError) as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 2
    if label:
        print(label)
    return 0


def annotate_menu(out: dict, profiles: dict, *, data_dir: str, running_image: str = "", strata_commit: str = "") -> None:
    """Add engine_label on a menu row only when the label is non-empty."""
    env = dict(os.environ)
    if data_dir:
        env["A770B_DATA"] = data_dir
    try:
        lock = _read_lock(data_dir, env) if data_dir else None
    except engine_state.EngineLockError:
        return
    if running_image and lock is not None and norm_image(running_image):
        if _build_for_image(lock, running_image) is None:
            out["engine_label"] = UNMAPPED
            return
    rows = []
    if out.get("state") == "cold":
        rows = out.get("slice") or []
    else:
        rows = list(out.get("ready") or []) + list(out.get("also") or [])
    saved = os.environ.get("A770B_DATA")
    os.environ["A770B_DATA"] = data_dir
    try:
        for row in rows:
            name = row.get("name")
            if name not in profiles:
                continue
            try:
                sit = assess(name, None, live_image=running_image, live_commit=strata_commit, hash_write=False)
            except CheckError:
                continue
            if sit.get("kind") == "unmapped":
                continue
            label = display_label(sit)
            if label:
                row["engine_label"] = label
    finally:
        if saved is None:
            os.environ.pop("A770B_DATA", None)
        else:
            os.environ["A770B_DATA"] = saved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="engine_check.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("loopback")
    gate = sub.add_parser("gate")
    gate.add_argument("--profile", required=True)
    gate.add_argument("--intent", required=True, choices=("serve", "run", "check", "measure"))
    gate.add_argument("--accept-build", action="store_true")
    gate.add_argument("--override-check", action="store_true")
    gate.add_argument("--attached", action="store_true")
    steps = sub.add_parser("steps")
    steps.add_argument("--profile", required=True)
    steps.add_argument("--vram-used", default="")
    failed = sub.add_parser("failed")
    failed.add_argument("--profile", required=True)
    failed.add_argument("--step", required=True)
    labels = sub.add_parser("labels")
    labels.add_argument("--profile", default="")
    labels.add_argument("--all", action="store_true")
    labels.add_argument("--running-image", default="")
    labels.add_argument("--strata-commit", default="")
    args = parser.parse_args(argv)
    env = dict(os.environ)
    if args.cmd == "loopback":
        return cmd_loopback(env)
    if args.cmd == "gate":
        return cmd_gate(args, env)
    if args.cmd == "steps":
        return cmd_steps(args, env)
    if args.cmd == "failed":
        return cmd_failed(args, env)
    if args.cmd == "labels":
        if not args.all and not args.profile:
            print("labels needs --profile or --all", file=sys.stderr)
            return 2
        return cmd_labels(args, env)
    return 2


if __name__ == "__main__":
    sys.exit(main())
