#!/usr/bin/env python3
"""Download a profile's weights, or move a copy between storage and working directories.

`fetch` prints the size, licence, destination and free space, and downloads
only with `--yes`. `swap in` copies a storage file into the working directory
when there is room. `swap out` removes the working copy only with `--yes`,
and only when a different storage copy has the same sha256 and the file is
not being served. A token already on the machine is sent as a header and is
never printed. A redirect to another host is followed without that header.
Registry paths and network replies are not trusted as names.
"""

from __future__ import annotations

import contextvars
import errno
import http.client
import json
import os
import shutil
import ssl
import stat
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

_HARNESS = Path(__file__).resolve().parent
if str(_HARNESS) not in sys.path:
    sys.path.insert(0, str(_HARNESS))

import engine_evidence  # noqa: E402
import engine_state
import model_resolve
import profiles
import strata_managed

DOWNLOAD_TIMEOUT_S = 60.0
API_BODY_LIMIT = 1024 * 1024
REDIRECT_LIMIT = 5
READ_CHUNK = 1024 * 1024
HF_HOST = "huggingface.co"
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_HASH_CACHE: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "model_transfer_hash_cache", default=None
)
_DRAFT_FLAGS = ("--draft-model", "--mtp-draft-vocab", "--mtp")
_EXPORT_FS = frozenset({"nfs", "nfs4", "cifs", "smb3"})


class TransferError(Exception):
    """The transfer did not run. The message names the fix."""


def _env_map(env):
    return os.environ if env is None else env


def _token(env) -> str:
    """Return a Hugging Face token from the environment or the auth file.

    The value is for the Authorization header only. Callers must not place it
    in a message, a log line, a URL, or a command line.
    """
    for key in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
        value = str(env.get(key, "")).strip()
        if value:
            return value
    explicit = str(env.get("HF_TOKEN_PATH", "")).strip()
    if explicit:
        path = Path(explicit)
    else:
        home = str(env.get("HF_HOME", "")).strip()
        if home:
            path = Path(home) / "token"
        else:
            base = str(env.get("HOME", "")).strip()
            path = Path(base) / ".cache" / "huggingface" / "token" if base else None
    if path is None or not path.is_file():
        return ""
    try:
        raw = path.read_bytes()[:4096]
    except OSError:
        return ""
    return raw.decode("utf-8", "replace").strip()


def _data_dir(env) -> Path:
    raw = str(env.get("A770B_DATA", "")).strip()
    if not raw:
        raise TransferError("A770B_DATA is not set. Set it and run the command again.")
    path = Path(raw)
    if path.is_symlink():
        raise TransferError(f"refusing symlink data directory {path}")
    return path


def _lock_timeout(env) -> float:
    raw = str(env.get("A770B_MODELS_LOCK_TIMEOUT_S", "")).strip()
    if not raw:
        return engine_state.DEFAULT_LOCK_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError as exc:
        raise TransferError(f"invalid A770B_MODELS_LOCK_TIMEOUT_S {raw!r}") from exc
    if value < 0:
        raise TransferError(f"A770B_MODELS_LOCK_TIMEOUT_S must be non-negative (got {raw!r})")
    return value


def _acquire_models_lock(env) -> int:
    """Take `$A770B_DATA/models.lock.flock` without following a symlink.

    Lock order is `card_lock (FD 9) -> seat_lock (FD 7) -> engines.lock.flock
    -> models.lock.flock`. `swap out` takes the card lock in the shell first.
    """
    data = _data_dir(env)
    try:
        data.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise TransferError(f"cannot create data directory {data}: {exc}") from exc
    if data.is_symlink() or not data.is_dir():
        raise TransferError(f"data path {data} is not a real directory")
    flock_path = data / "models.lock.flock"
    timeout = _lock_timeout(env)
    try:
        return engine_state._acquire_flock(flock_path, timeout)
    except engine_state.EngineLockTimeoutError as exc:
        raise TransferError(
            f"timed out waiting for {flock_path}. Retry the command when that lock is free."
        ) from exc
    except engine_state.EngineLockError as exc:
        raise TransferError(str(exc)) from exc


def _load_rows(env) -> dict:
    raw = str(env.get("A770B_PROFILES_FILE", "")).strip()
    if not raw:
        return {}
    data, err = profiles._load(Path(raw))
    if err:
        raise TransferError(err)
    rows = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        raise TransferError(f"{raw} has no profiles object")
    return rows


def _profile(env, name: str) -> dict | None:
    rows = _load_rows(env)
    row = rows.get(name)
    return row if isinstance(row, dict) else None


def _artifact_problems(name: str, row: dict) -> list[str]:
    if not isinstance(row, dict) or "artifact" not in row or not isinstance(row.get("artifact"), dict):
        return [f"{name}: artifact is missing (repo, revision, licence, files)"]
    errors: list[str] = []
    profiles._validate_artifact(errors, name, row)
    return errors


def _file_rows(artifact: dict) -> list[dict]:
    rows = []
    for item in artifact["files"]:
        remote = item["path"]
        local = item.get("local_path") or remote
        rows.append(
            {
                "rel": local,
                "remote": remote,
                "bytes": int(item["bytes"]),
                "sha256": item["sha256"],
                "repo": artifact["repo"],
                "revision": artifact["revision"],
            }
        )
    tokenizer = artifact.get("tokenizer")
    if isinstance(tokenizer, dict):
        for item in tokenizer["files"]:
            remote = item["path"]
            rows.append(
                {
                    "rel": remote,
                    "remote": remote,
                    "bytes": int(item["bytes"]),
                    "sha256": item["sha256"],
                    "repo": tokenizer["repo"],
                    "revision": tokenizer["revision"],
                }
            )
    return rows


def _destination_root(env) -> str:
    download = str(env.get("A770B_DOWNLOAD_DIR", "")).strip()
    if download:
        return download
    working = model_resolve.split_dirs(env.get("A770B_MODELS"))
    if not working:
        raise TransferError(
            "set A770B_DOWNLOAD_DIR or A770B_MODELS, then run fetch again"
        )
    return working[0]


def _existing_ancestor(path: str) -> str:
    current = os.path.abspath(path)
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def _free_bytes(path: str, disk_usage) -> int:
    usage = (shutil.disk_usage if disk_usage is None else disk_usage)(_existing_ancestor(path))
    return int(usage.free)


def _host_key(url: str) -> tuple[str, int]:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.port is not None:
        port = parsed.port
    else:
        port = 443 if parsed.scheme == "https" else 80
    return host, port


def _header(resp, name: str) -> str:
    headers = getattr(resp, "headers", {}) or {}
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    value = getter(name)
    if not value:
        value = getter(name.lower())
    return "" if value is None else str(value)


def _close(resp) -> None:
    close = getattr(resp, "close", None)
    if close is not None:
        try:
            close()
        except OSError:
            pass


class _StreamResponse:
    """A streaming HTTPS body. The connection closes with the response."""

    def __init__(self, conn, resp):
        self._conn = conn
        self._resp = resp
        self.status = resp.status
        self.headers = resp.headers

    def read(self, amount=-1):
        return self._resp.read(amount)

    def close(self):
        try:
            self._resp.close()
        finally:
            self._conn.close()


class HttpsOpener:
    """Open one HTTPS request and do not follow a redirect."""

    def open(self, request, timeout=DOWNLOAD_TIMEOUT_S):
        if os.environ.get("PYTEST_CURRENT_TEST"):
            raise TransferError("refusing a network call from a test")
        parsed = urllib.parse.urlparse(request.full_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise TransferError("refusing a URL that is not https")
        conn = http.client.HTTPSConnection(
            parsed.hostname,
            parsed.port or 443,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
        target = parsed.path or "/"
        if parsed.query:
            target = target + "?" + parsed.query
        headers = {key: value for key, value in request.header_items()}
        try:
            conn.request("GET", target, headers=headers)
            resp = conn.getresponse()
        except Exception as exc:
            conn.close()
            raise TransferError(f"download failed: {exc.__class__.__name__}") from exc
        return _StreamResponse(conn, resp)


def _exchange(opener, url: str, token: str, timeout: float):
    """GET `url`, following HTTPS redirects by hand.

    A redirect to another host is followed without the Authorization header.
    The token is not copied into the URL. The opener must not follow redirects
    itself, or it could send the header after this check.
    """
    if opener is None:
        opener = HttpsOpener()
    current = url
    origin = _host_key(url)
    for _hop in range(REDIRECT_LIMIT + 1):
        if token and token in current:
            raise TransferError("refusing a URL that contains the token")
        parsed = urllib.parse.urlparse(current)
        if parsed.scheme != "https" or not parsed.hostname:
            raise TransferError("refusing a redirect that is not https")
        here = _host_key(current)
        request = urllib.request.Request(current)
        if token and here == origin:
            request.add_header("Authorization", "Bearer " + token)
        resp = opener.open(request, timeout=timeout)
        status = getattr(resp, "status", None)
        if status is None:
            status = getattr(resp, "code", 200)
        if int(status) in _REDIRECTS:
            location = _header(resp, "Location")
            _close(resp)
            if not location:
                raise TransferError("a redirect had no Location")
            current = urllib.parse.urljoin(current, location)
            continue
        return resp
    raise TransferError("too many redirects. Run the command again.")


def _hf_url(repo: str, revision: str, remote: str) -> str:
    repo_parts = [urllib.parse.quote(part) for part in repo.split("/")]
    file_parts = [urllib.parse.quote(part) for part in remote.split("/")]
    return (
        f"https://{HF_HOST}/"
        + "/".join(repo_parts)
        + "/resolve/"
        + revision
        + "/"
        + "/".join(file_parts)
    )


def _api_url(repo: str) -> str:
    parts = [urllib.parse.quote(part) for part in repo.split("/")]
    return f"https://{HF_HOST}/api/models/" + "/".join(parts)


def _read_limited(resp, limit: int) -> bytes:
    chunks = []
    remaining = limit
    while remaining:
        chunk = resp.read(min(READ_CHUNK, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _gated(opener, repo: str, token: str) -> bool | None:
    """True, False, or None when the licence page could not be read."""
    resp = _exchange(opener, _api_url(repo), token, DOWNLOAD_TIMEOUT_S)
    try:
        status = int(getattr(resp, "status", getattr(resp, "code", 0)))
        if status in (401, 403):
            return True
        body = _read_limited(resp, API_BODY_LIMIT)
    finally:
        _close(resp)
    if status != 200:
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    flag = payload.get("gated")
    if flag in (False, None, "", "false"):
        return False
    return True


def _licence_lines(artifact: dict, opener, token: str) -> list[str]:
    licence = str(artifact.get("licence", ""))
    lines = [f"licence: {licence}"]
    repo = str(artifact.get("repo", ""))
    try:
        flag = _gated(opener, repo, token)
    except Exception:
        flag = None
    page = f"https://{HF_HOST}/{repo}"
    if flag is True:
        lines.append(f"gated licence: {page}")
    elif flag is None:
        lines.append("the licence page was not read")
    return lines


def _join_under(root: str, rel: str) -> str:
    if not profiles._is_safe_relpath(rel):
        raise TransferError(
            f"refusing {rel!r}: it is not a path inside the download directory"
        )
    root_abs = os.path.abspath(root)
    dest = os.path.abspath(os.path.join(root_abs, *rel.split("/")))
    if os.path.commonpath([root_abs, dest]) != root_abs:
        raise TransferError(f"refusing {rel!r}: it leaves the download directory")
    return dest


def _reject_escaping_link(root: str, rel: str) -> None:
    """Refuse a symlink below `root` whose target leaves it.

    The path is created one component at a time so a link cannot retarget the
    write outside the download directory.
    """
    root_abs = os.path.abspath(root)
    root_real = os.path.realpath(root_abs) if os.path.exists(root_abs) else root_abs
    current = root_abs
    for part in rel.split("/")[:-1]:
        nxt = os.path.join(current, part)
        if os.path.islink(nxt):
            target = os.path.realpath(nxt)
            if not model_resolve._inside(root_real, target):
                raise TransferError(
                    f"{nxt} points outside {root}. Use a directory inside the download directory."
                )
        current = nxt


def _prepare_parent(root: str, rel: str) -> None:
    _reject_escaping_link(root, rel)
    parent_rel = "/".join(rel.split("/")[:-1])
    if not parent_rel:
        return
    current = os.path.abspath(root)
    for part in parent_rel.split("/"):
        nxt = os.path.join(current, part)
        if os.path.islink(nxt):
            current = nxt
            continue
        if not os.path.exists(nxt):
            os.mkdir(nxt)
        elif not os.path.isdir(nxt):
            raise TransferError(
                f"{nxt} is not a directory. Remove it and run fetch again."
            )
        current = nxt


def _part_path(root: str, rel: str) -> str:
    parts = rel.split("/")
    if len(parts) == 1:
        return _join_under(root, ".part." + parts[0])
    top = ".part." + parts[0]
    rest = "/".join([top, *parts[1:]])
    return _join_under(root, rest)


def _unlink_nofollow(path: str) -> None:
    """Remove `path` without following a symlink at any component."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise TransferError(
            f"cannot remove {path}: {exc}. Remove it and run the command again."
        ) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        os.unlink(path)
        return
    try:
        names = os.listdir(path)
    except OSError as exc:
        raise TransferError(
            f"cannot read {path}: {exc}. Remove it and run the command again."
        ) from exc
    for name in names:
        _unlink_nofollow(os.path.join(path, name))
    os.rmdir(path)


def _open_exclusive(path: str):
    """Create a new regular file. An existing name, including a symlink, is refused."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise TransferError(
            "this system cannot create a file without following a link. "
            "Run the command on a system that supports O_NOFOLLOW."
        )
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o644)
    except FileExistsError as exc:
        raise TransferError(
            f"{path} already exists. Remove it and run the command again."
        ) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise TransferError(
                f"{path} is a symlink. Remove that link and run the command again."
            ) from exc
        raise
    return os.fdopen(fd, "wb")


def _prepare_write(root: str, dest: str) -> None:
    """Create parents of a temp file. A `.part` name that is a link is removed; a link under it is refused."""
    root_abs = os.path.abspath(root)
    dest_abs = os.path.abspath(dest)
    rel = os.path.relpath(dest_abs, root_abs)
    if rel.startswith(".."):
        raise TransferError(f"refusing {dest}: it is not inside {root}")
    current = root_abs
    under = False
    for index, part in enumerate(rel.split(os.sep)):
        nxt = os.path.join(current, part)
        leaf = index == len(rel.split(os.sep)) - 1
        try:
            st = os.lstat(nxt)
        except FileNotFoundError:
            st = None
        except OSError as exc:
            raise TransferError(
                f"cannot inspect {nxt}: {exc}. Remove it and run the command again."
            ) from exc
        if st is not None and stat.S_ISLNK(st.st_mode):
            if part.startswith(".part."):
                os.unlink(nxt)
                st = None
            elif under:
                raise TransferError(
                    f"{nxt} is a symlink. Remove that link and run the command again."
                )
        if part.startswith(".part."):
            under = True
        if leaf:
            if st is not None and stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                raise TransferError(
                    f"{nxt} is a directory. Remove it and run the command again."
                )
            if st is not None:
                os.unlink(nxt)
            return
        if st is None:
            os.mkdir(nxt)
        elif not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            raise TransferError(
                f"{nxt} is not a directory. Remove it and run the command again."
            )
        current = nxt


def _mkdirs_nofollow(path: str) -> None:
    path = os.path.abspath(path)
    if os.path.islink(path):
        raise TransferError(
            f"{path} is a symlink. Remove that link and run the command again."
        )
    if os.path.isdir(path):
        return
    parent = os.path.dirname(path)
    if parent and parent != path:
        _mkdirs_nofollow(parent)
    if os.path.islink(path):
        raise TransferError(
            f"{path} is a symlink. Remove that link and run the command again."
        )
    if not os.path.exists(path):
        os.mkdir(path)
    elif not os.path.isdir(path):
        raise TransferError(
            f"{path} is not a directory. Remove it and run the command again."
        )


def _refuse_links_under(root: str) -> None:
    if not os.path.lexists(root):
        return
    if os.path.islink(root):
        raise TransferError(
            f"{root} is a symlink. Remove that link and run the command again."
        )
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in list(dirnames) + list(filenames):
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                raise TransferError(
                    f"{path} is a symlink. Remove that link and run the command again."
                )


def _stream_exact(resp, dest: str, nbytes: int, on_write) -> None:
    remaining = nbytes
    with _open_exclusive(dest) as handle:
        while remaining:
            try:
                chunk = resp.read(min(READ_CHUNK, remaining))
            except Exception as exc:
                raise TransferError(
                    f"download ended after {nbytes - remaining} of {nbytes} bytes. "
                    "Run fetch again with --yes."
                ) from exc
            if not chunk:
                break
            if on_write is not None:
                on_write(chunk)
            handle.write(chunk)
            remaining -= len(chunk)
        handle.flush()
        os.fsync(handle.fileno())
    if remaining:
        raise TransferError(
            f"download ended after {nbytes - remaining} of {nbytes} bytes. "
            "Run fetch again with --yes."
        )


def _digest(path: str) -> str:
    """Sha256 of one regular file. A cache for this operation hashes each file once."""
    cache = _HASH_CACHE.get()
    if cache is not None:
        try:
            info = os.lstat(path)
        except OSError:
            info = None
        if info is not None and stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            key = (os.path.abspath(path), info.st_size, info.st_mtime_ns, info.st_ino)
            found = cache.get(key)
            if found is not None:
                return found
            digest = engine_evidence._sha256_file(Path(path))
            cache[key] = digest
            return digest
    return engine_evidence._sha256_file(Path(path))


def _require_regular(path: str) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise TransferError(
            f"cannot inspect {path}: {exc}. Remove it and run the command again."
        ) from exc
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        raise TransferError(f"{path} is not a regular file. The download was not kept.")


def _promote_new(temp: str, dest: str) -> None:
    """Replace nothing. `os.replace` only runs when `dest` is absent and `temp` is a regular file."""
    _require_regular(temp)
    if os.path.lexists(dest):
        raise TransferError(f"{dest} appeared during the download. It was left in place.")
    os.replace(temp, dest)


def _promote_dir(temp: str, dest: str) -> None:
    """Publish a directory model by renaming the temp directory once."""
    try:
        st = os.lstat(temp)
    except OSError as exc:
        raise TransferError(
            f"cannot inspect {temp}: {exc}. Remove it and run the command again."
        ) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise TransferError(f"{temp} is not a directory. The download was not kept.")
    if os.path.lexists(dest):
        raise TransferError(f"{dest} appeared during the download. It was left in place.")
    _refuse_links_under(temp)
    os.replace(temp, dest)


def _classify_existing(dest: str, expected: str) -> str:
    if not os.path.lexists(dest):
        return "missing"
    try:
        have = _digest(dest)
    except OSError as exc:
        raise TransferError(f"cannot read {dest}: {exc}") from exc
    if have == expected:
        return "present"
    return "differs"


def _download_file(row: dict, root: str, temp: str, opener, token: str, on_write) -> None:
    rel = row["rel"]
    _prepare_write(root, temp)
    url = _hf_url(row["repo"], row["revision"], row["remote"])
    resp = None
    try:
        resp = _exchange(opener, url, token, DOWNLOAD_TIMEOUT_S)
        status = int(getattr(resp, "status", getattr(resp, "code", 0)))
        if status != 200:
            raise TransferError(
                f"download of {rel} failed with HTTP {status}. Run fetch again with --yes."
            )
        try:
            _stream_exact(resp, temp, row["bytes"], on_write)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise TransferError(
                    f"the disk filled while writing {rel}. "
                    "Free space and run fetch again with --yes."
                ) from exc
            raise
        got = _digest(temp)
        if got != row["sha256"]:
            raise TransferError(
                f"sha256 of {rel} is {got}, not {row['sha256']}. The download was not kept."
            )
        _require_regular(temp)
    finally:
        if resp is not None:
            _close(resp)


def _file_state(row: dict, root: str) -> tuple[str, str]:
    dest = _join_under(root, row["rel"])
    if not os.path.lexists(dest):
        return dest, "missing"
    return dest, _classify_existing(dest, row["sha256"])


def _download_one(row: dict, root: str, opener, token: str, on_write) -> str:
    rel = row["rel"]
    dest, state = _file_state(row, root)
    if state == "present":
        return f"present: {dest}"
    if state == "differs":
        return f"warning: {dest} differs from the artifact and was left in place"
    temp = _part_path(root, rel)
    try:
        _download_file(row, root, temp, opener, token, on_write)
        _prepare_parent(root, rel)
        _promote_new(temp, dest)
    except Exception:
        _unlink_nofollow(temp)
        raise
    return f"downloaded: {dest}"


def _part_rel(rel: str) -> str:
    return "/".join(rel.split("/")[1:])


def _require_manifest(part: str, expected: set[str], again: str) -> None:
    """Refuse a part tree that holds a file the manifest did not stage.

    A link under the tree is refused. The walk does not follow one.
    """
    if not os.path.lexists(part):
        return
    _refuse_links_under(part)
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(part, followlinks=False):
        dirnames[:] = [
            name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))
        ]
        for name in filenames:
            path = os.path.join(dirpath, name)
            found.add(os.path.relpath(path, part).replace(os.sep, "/"))
    extra = sorted(found - expected)
    if extra:
        raise TransferError(
            f"{part} has files that are not in the manifest: {', '.join(extra)}. "
            f"It was not kept. Remove that directory and run {again}."
        )


def _drop_part(part: str) -> None:
    """Remove a leftover part tree. A symlink is unlinked and its target is kept."""
    if os.path.lexists(part):
        _unlink_nofollow(part)


def _fetch_directory(group: list[dict], root: str, top: str, opener, token: str, on_write) -> list[str]:
    """Download every file first. A new directory appears by one rename of `.part.<top>`."""
    for item in group:
        _reject_escaping_link(root, item["rel"])
    final = _join_under(root, top)
    if os.path.islink(final):
        raise TransferError(
            f"{final} is a symlink, so fetch will not add files through it. "
            "Remove that link and run fetch again with --yes."
        )
    if os.path.lexists(final) and not os.path.isdir(final):
        raise TransferError(
            f"{final} is not a directory. Remove it and run fetch again with --yes."
        )
    notes = []
    pending = []
    for item in group:
        dest, state = _file_state(item, root)
        if state == "present":
            notes.append(f"present: {dest}")
        elif state == "differs":
            notes.append(f"warning: {dest} differs from the artifact and was left in place")
        else:
            pending.append(item)
    if not pending:
        return notes
    part = _join_under(root, ".part." + top)
    _drop_part(part)
    fresh = not os.path.lexists(final)
    staged = group if fresh else pending
    try:
        for item in staged:
            rel_under = _part_rel(item["rel"])
            temp = os.path.join(part, *rel_under.split("/"))
            _download_file(item, root, temp, opener, token, on_write)
        _require_manifest(part, {_part_rel(item["rel"]) for item in staged}, "fetch again with --yes")
        if fresh:
            _promote_dir(part, final)
            notes.append(f"downloaded: {final}")
        else:
            for item in pending:
                rel_under = _part_rel(item["rel"])
                temp = os.path.join(part, *rel_under.split("/"))
                dest = _join_under(root, item["rel"])
                parent = os.path.dirname(dest)
                if parent:
                    _mkdirs_nofollow(parent)
                _promote_new(temp, dest)
                notes.append(f"downloaded: {dest}")
        return notes
    finally:
        _drop_part(part)


def _shard_batches(items: list[dict]) -> tuple[list[list[dict]], list[dict]]:
    grouped: dict[tuple[str, int], list[dict]] = {}
    singles = []
    for item in items:
        base = os.path.basename(item["rel"])
        match = model_resolve.SHARD_RE.search(base)
        if match is None or "/" in item["rel"]:
            singles.append(item)
            continue
        grouped.setdefault((base[: match.start()], int(match.group(2))), []).append(item)
    batches = []
    for (_prefix, total), group in grouped.items():
        numbers = set()
        for item in group:
            match = model_resolve.SHARD_RE.search(os.path.basename(item["rel"]))
            if match is not None:
                numbers.add(int(match.group(1)))
        if len(group) == total and numbers == set(range(1, total + 1)):
            batches.append(group)
        else:
            singles.extend(group)
    return batches, singles


def _fetch_shard_group(group: list[dict], root: str, opener, token: str, on_write) -> list[str]:
    """Verify every temp file, then promote the set. A failed file promotes nothing."""
    notes = []
    staged = []
    try:
        for item in group:
            dest, state = _file_state(item, root)
            if state == "present":
                notes.append(f"present: {dest}")
                continue
            if state == "differs":
                notes.append(f"warning: {dest} differs from the artifact and was left in place")
                continue
            temp = _part_path(root, item["rel"])
            _download_file(item, root, temp, opener, token, on_write)
            staged.append((temp, dest))
        for temp, dest in staged:
            _promote_new(temp, dest)
            notes.append(f"downloaded: {dest}")
        return notes
    finally:
        for item in group:
            path = _part_path(root, item["rel"])
            if os.path.lexists(path):
                _unlink_nofollow(path)


def _place_downloads(files: list[dict], root: str, opener, token: str, on_write) -> list[str]:
    directories: dict[str, list[dict]] = {}
    loose = []
    for item in files:
        if "/" in item["rel"]:
            directories.setdefault(item["rel"].split("/")[0], []).append(item)
        else:
            loose.append(item)
    notes = []
    for top, group in directories.items():
        notes.extend(_fetch_directory(group, root, top, opener, token, on_write))
    batches, singles = _shard_batches(loose)
    for group in batches:
        notes.extend(_fetch_shard_group(group, root, opener, token, on_write))
    for item in singles:
        notes.append(_download_one(item, root, opener, token, on_write))
    return notes


def _transfer_bytes(files: list[dict], root: str) -> tuple[int, int]:
    """Bytes still to write, and bytes already present with the artifact sha256."""
    needed = 0
    present = 0
    for item in files:
        _dest, state = _file_state(item, root)
        if state == "present":
            present += int(item["bytes"])
        elif state == "missing":
            needed += int(item["bytes"])
    return needed, present


def _rmtree_parts(root: str) -> None:
    root_abs = os.path.abspath(root)
    try:
        names = os.listdir(root_abs)
    except OSError:
        return
    for name in names:
        if name.startswith(".part."):
            _unlink_nofollow(os.path.join(root_abs, name))


def fetch_profile(name: str, *, yes: bool, env=None, opener=None, disk_usage=None, on_write=None) -> int:
    env = _env_map(env)
    row = _profile(env, name)
    if row is None:
        raise TransferError(f"no profile {name}. Run profiles to list names.")
    problems = _artifact_problems(name, row)
    if problems:
        raise TransferError(
            "cannot fetch; missing artifact data: " + "; ".join(problems)
        )
    artifact = row["artifact"]
    files = _file_rows(artifact)
    for item in files:
        _join_under(_destination_root(env), item["rel"])
    root = _destination_root(env)
    total = sum(item["bytes"] for item in files)
    token = _token(env)
    if not yes:
        free = _free_bytes(root, disk_usage)
        needed, present = _transfer_bytes(files, root)
        lines = [
            f"fetch {name}",
            f"size: {total} bytes",
            *_licence_lines(artifact, opener, token),
            f"destination: {root}",
            f"free space: {free} bytes",
            f"run fetch {name} --yes to download",
        ]
        if present:
            lines.append(f"already present: {present} bytes")
        if free < needed:
            lines.append(
                f"need {needed} bytes and {free} are free in {root}. "
                "Free space and run fetch again with --yes."
            )
        print("\n".join(lines))
        return 2
    fd = _acquire_models_lock(env)
    cache_token = _HASH_CACHE.set({})
    try:
        os.makedirs(root, exist_ok=True)
        free = _free_bytes(root, disk_usage)
        needed, _present = _transfer_bytes(files, root)
        if free < needed:
            raise TransferError(
                f"need {needed} bytes and {free} are free in {root}. "
                "Free space and run fetch again with --yes."
            )
        notes = _licence_lines(artifact, opener, token)
        try:
            results = _place_downloads(files, root, opener, token, on_write)
        finally:
            _rmtree_parts(root)
        print("\n".join([f"fetch {name}", f"size: {total} bytes", *notes, f"destination: {root}", *results]))
        return 0
    finally:
        _HASH_CACHE.reset(cache_token)
        os.close(fd)


def _remember(found: list, seen: set[str], path: str, root: str, index: int) -> None:
    key = os.path.abspath(path)
    if key in seen or not os.path.lexists(path):
        return
    seen.add(key)
    rel = os.path.relpath(path, root)
    found.append(model_resolve.Found(path, root, index, 1, rel))


def _links_named(root: str, name: str, found: list, seen: set[str], index: int) -> None:
    """Include a symlink the model search skips because its target leaves the directory.

    Swap has to see that link: it may be the storage file, and removing it must
    unlink the link rather than the target.
    """
    exact = os.path.join(root, name)
    if os.path.lexists(exact):
        _remember(found, seen, exact, root, index)
    if os.sep in name:
        return
    root_real = os.path.realpath(root)
    visited: set[str] = set()

    def walk(directory: str, depth: int) -> None:
        if depth > model_resolve.SCAN_DEPTH:
            return
        real = os.path.realpath(directory)
        if real in visited or not model_resolve._inside(root_real, real):
            return
        visited.add(real)
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.name == name and entry.is_symlink():
                _remember(found, seen, entry.path, root, index)
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            if is_dir:
                walk(entry.path, depth + 1)

    walk(root, 0)


def _hits(roots: list[str], name: str):
    found: list = []
    seen: set[str] = set()
    for index, root in enumerate(roots):
        if os.path.isdir(root):
            model_resolve._search_root(root, index, name, found, seen)
            _links_named(root, name, found, seen, index)
    return found


def _mount_table(text: str | None) -> str:
    if text is None:
        return model_resolve._mountinfo_text(None) or ""
    return text


def _split_export(fstype: str, source: str) -> tuple[str, str, str] | None:
    """`(family, host, export path)` for nfs `host:/path` and cifs `//host/share/path`.

    nfs and nfs4 are one family. cifs and smb3 are one family. A host named
    once by address and once by name is not the same string, and this cannot
    tell that those two names are one machine. CIFS and SMB are case-insensitive
    for the whole location: host, share, and the path below the share. A false
    same only refuses a removal, so folding is the safe direction. An NFS path
    stays case-sensitive.
    """
    if fstype in ("nfs", "nfs4"):
        if source.startswith("["):
            end = source.find("]")
            if end < 0 or not source[end + 1 :].startswith(":"):
                return None
            host = source[1:end]
            export = source[end + 2 :]
        else:
            host, sep, export = source.partition(":")
            if not sep:
                return None
        if not host or not export.startswith("/"):
            return None
        return ("nfs", host, export)
    if fstype in ("cifs", "smb3"):
        if not source.startswith("//"):
            return None
        host, sep, share = source[2:].partition("/")
        if not host or not sep or not share:
            return None
        share_name, _, rest = share.partition("/")
        host_key = host.casefold()
        share_key = share_name.casefold()
        rest_key = rest.casefold()
        export = "/" + share_key + (("/" + rest_key) if rest else "")
        return ("cifs", host_key, export)
    return None


def _export_location(export: str, within: str) -> str:
    """Server path of `within` on `export`. Both pieces are absolute."""
    export_path = os.path.normpath(export if export.startswith("/") else "/" + export)
    within_path = os.path.normpath(within if within.startswith("/") else "/" + within)
    if export_path == "/":
        return within_path
    if within_path == "/":
        return export_path
    return os.path.normpath(export_path + within_path)


def _net_identity(fstype: str, source: str, within: str):
    """One key for a network file.

    nfs and cifs use `(family, host, export path + path within the mount)`,
    so a nested export of the same host is the same directory. A source that
    is not `host:/path` or `//host/share/path` is `(unsure, ...)`. Other
    network filesystems keep the source string, so two mounts of one source
    still match.
    """
    parsed = _split_export(fstype, source)
    if parsed is None:
        if fstype in _EXPORT_FS:
            return ("unsure", fstype, within)
        return ("net", fstype, source, within)
    family, host, export = parsed
    location = _export_location(export, within)
    if family == "cifs":
        location = location.casefold()
    return ("net", family, host, location)


def _mount_identity(path: str, table: str):
    """Identity of the longest mount covering `path`.

    A local filesystem is `(dev, major:minor, path within the mount)`. A
    network filesystem is `(net, family, host, server path)` for nfs and cifs,
    so two mounts of one export match even when their major:minor differ and
    even when one export is nested in the other. nfs and nfs4 are one family,
    and cifs and smb3 are one family. A host named once by address and once
    by name cannot be detected. `(unsure, ...)` means the source was missing
    or not a known export shape.
    """
    shown = os.path.abspath(path)
    best = None
    best_len = -1
    for line in table.splitlines():
        if " - " not in line:
            continue
        left, right = line.split(" - ", 1)
        fields = left.split()
        right_fields = right.split()
        if len(fields) < 5 or not right_fields:
            continue
        major = fields[2]
        root = model_resolve._unescape_mount(fields[3])
        point = model_resolve._unescape_mount(fields[4])
        if not (model_resolve._covers(point, shown) and len(point) >= best_len):
            continue
        rel = os.path.relpath(shown, point)
        within = os.path.normpath(root if rel == "." else os.path.join(root, rel))
        fstype = right_fields[0]
        if model_resolve._no_relabel_fs(fstype):
            if len(right_fields) < 2 or not right_fields[1]:
                best = ("unsure", fstype, within)
            else:
                best = _net_identity(fstype, right_fields[1], within)
        else:
            best = ("dev", major, within)
        best_len = len(point)
    return best


def _mount_ids(path: str, table: str) -> list:
    """Mount identity of the path as written and, when it differs, of its realpath."""
    found = []
    seen = set()
    candidates = [path]
    if os.path.lexists(path):
        try:
            real = os.path.realpath(path)
        except OSError:
            real = ""
        if real and os.path.abspath(real) != os.path.abspath(path):
            candidates.append(real)
    for candidate in candidates:
        ident = _mount_identity(candidate, table)
        if ident is None or ident in seen:
            continue
        seen.add(ident)
        found.append(ident)
    return found


def same_object(left: str, right: str, mountinfo_text: str | None = None) -> str:
    """Why `left` and `right` are one filesystem object, or an empty string.

    `realpath` sees a symlink. `lstat` sees a hard link and not the target of
    a symlink. Mount identity is computed for the path as written and for its
    realpath, so a symlinked directory uses the mount of its target.
    """
    if os.path.realpath(left) == os.path.realpath(right):
        return "realpath"
    try:
        left_stat = os.lstat(left)
        right_stat = os.lstat(right)
    except OSError:
        left_stat = None
        right_stat = None
    if (
        left_stat is not None
        and right_stat is not None
        and (left_stat.st_dev, left_stat.st_ino) == (right_stat.st_dev, right_stat.st_ino)
    ):
        return "inode"
    table = _mount_table(mountinfo_text)
    if table:
        left_ids = _mount_ids(left, table)
        right_ids = _mount_ids(right, table)
        if any(item[0] == "unsure" for item in left_ids + right_ids):
            return "unsure"
        if any(item in right_ids for item in left_ids):
            return "mountinfo"
    return ""


def _parent(path: str) -> str:
    return os.path.dirname(os.path.abspath(path))


def _dir_relation(left: str, right: str) -> str:
    if not left or not right:
        return ""
    left_abs = os.path.abspath(left)
    right_abs = os.path.abspath(right)
    try:
        left_real = os.path.realpath(left)
        right_real = os.path.realpath(right)
    except OSError:
        left_real, right_real = left_abs, right_abs
    if left_abs == right_abs or left_real == right_real:
        return "same directory"
    if left_real != right_real and (
        model_resolve._inside(left_real, right_real) or model_resolve._inside(right_real, left_real)
    ):
        return "nested"
    if left_abs != right_abs and (
        model_resolve._covers(left_abs, right_abs) or model_resolve._covers(right_abs, left_abs)
    ):
        return "nested"
    return ""


def _configured_relation(env) -> str:
    working = model_resolve.split_dirs(env.get("A770B_MODELS"))
    storage = model_resolve.split_dirs(env.get("A770B_MODEL_STORE"))
    for left in working:
        for right in storage:
            relation = _dir_relation(left, right)
            if relation:
                return relation
    return ""


def _object_reason(left: str, right: str, table: str | None) -> str:
    kind = same_object(left, right, table)
    if kind == "unsure":
        return (
            "not comparable: a network or fuse mount source could not be read. "
            "Run findmnt, then run swap out again"
        )
    if kind:
        return f"the same file ({kind})"
    parent = same_object(_parent(left), _parent(right), table)
    if parent == "unsure":
        return (
            "not comparable: a network or fuse mount source could not be read. "
            "Run findmnt, then run swap out again"
        )
    if parent:
        return f"the same parent directory ({parent})"
    return ""


def _walk_files(root: str) -> list[tuple[str, str]]:
    found = []
    root_real = os.path.realpath(root)

    def walk(directory: str, prefix: str) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError as exc:
            raise TransferError(f"cannot read {directory}: {exc}") from exc
        for entry in entries:
            if entry.name.startswith("."):
                continue
            rel = entry.name if not prefix else prefix + "/" + entry.name
            if not profiles._is_safe_relpath(rel):
                raise TransferError(f"refusing {rel!r} under {root}")
            if entry.is_symlink():
                target = os.path.realpath(entry.path)
                if not model_resolve._inside(root_real, target) and entry.is_dir(follow_symlinks=True):
                    raise TransferError(f"{entry.path} points outside {root}")
                if not entry.is_dir(follow_symlinks=True):
                    found.append((rel, entry.path))
                    continue
            if entry.is_dir(follow_symlinks=False):
                walk(entry.path, rel)
            elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                found.append((rel, entry.path))

    walk(root, "")
    return found


def _pairs_for(work: str, store: str) -> list[tuple[str, str]]:
    if os.path.isdir(work) and not os.path.islink(work):
        if not os.path.isdir(store):
            raise TransferError(f"storage has no directory {store}. Nothing was removed.")
        pairs = []
        for rel, src in _walk_files(work):
            other = os.path.join(store, *rel.split("/"))
            if not os.path.lexists(other):
                raise TransferError(f"storage has no {rel}. Nothing was removed.")
            pairs.append((src, other))
        if not pairs:
            raise TransferError(f"{work} has no files. Nothing was removed.")
        return pairs
    pairs = []
    for item in model_resolve._shard_set(work):
        other = os.path.join(os.path.dirname(store), os.path.basename(item))
        if item == work:
            other = store if os.path.basename(store) == os.path.basename(work) else other
        if not os.path.lexists(other):
            raise TransferError(
                f"storage has no {os.path.basename(item)}. Nothing was removed."
            )
        pairs.append((item, other))
    return pairs


def _unlink_under(root: str, rel: str) -> None:
    """Remove one plain relative path. A final symlink is unlinked itself."""
    if not profiles._is_safe_relpath(rel) or any(part.startswith(".") for part in rel.split("/")):
        raise TransferError(f"refusing to remove {rel!r} under {root}")
    root_abs = os.path.abspath(root)
    current = root_abs
    parts = rel.split("/")
    for index, part in enumerate(parts):
        nxt = os.path.join(current, part)
        leaf = index == len(parts) - 1
        if os.path.commonpath([root_abs, os.path.abspath(nxt)]) != root_abs:
            raise TransferError(f"refusing to remove {rel!r}: it leaves {root}")
        if os.path.islink(nxt):
            if not leaf:
                raise TransferError(
                    f"{nxt} is a symlink. Remove that link, or name the file it points at."
                )
            os.unlink(nxt)
            return
        if leaf:
            if os.path.isdir(nxt):
                raise TransferError(f"{nxt} is a directory. Remove the files inside it by name.")
            os.unlink(nxt)
            return
        if not os.path.isdir(nxt):
            raise TransferError(f"{nxt} is not a directory. Nothing was removed.")
        current = nxt


def _remove_tree_dirs(root: str, rels: list[str]) -> None:
    directories = set()
    for rel in rels:
        parent = "/".join(rel.split("/")[:-1])
        while parent:
            directories.add(parent)
            parent = "/".join(parent.split("/")[:-1])
    for rel in sorted(directories, key=lambda item: item.count("/"), reverse=True):
        path = os.path.join(os.path.abspath(root), *rel.split("/"))
        if os.path.islink(path) or not os.path.isdir(path):
            continue
        try:
            if not os.listdir(path):
                os.rmdir(path)
        except OSError:
            pass


def _mark_line(env) -> str:
    path = _data_dir(env) / "logs" / "llamacpp-a770.model"
    if not path.exists():
        return ""
    if path.is_symlink():
        raise TransferError(
            f"{path} is a symlink. Remove that link and run swap out again."
        )
    try:
        line = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise TransferError(
            f"the mark file cannot be read ({exc}). Stop the server and run swap out again."
        ) from exc
    return line[0].strip() if line else ""


def _strata_state(env) -> dict | None:
    path = _data_dir(env) / "logs" / "strata-instance.json"
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise TransferError(
            f"{path} cannot be read. Stop Strata and run swap out again."
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransferError(
            f"the Strata state file cannot be read ({exc}). Stop Strata and run swap out again."
        ) from exc
    if not isinstance(payload, dict):
        raise TransferError(
            "the Strata state file is not an object. Stop Strata and run swap out again."
        )
    return payload


def _beneath(directory: str, path: str) -> bool:
    """True when `path` is `directory` or a path under it, not its parent."""
    directory_abs = os.path.abspath(directory)
    path_abs = os.path.abspath(path)
    if path_abs == directory_abs:
        return True
    try:
        directory_real = os.path.realpath(directory)
        path_real = os.path.realpath(path)
    except OSError as exc:
        raise TransferError(
            f"cannot tell whether {directory} is a file or a directory ({exc}). "
            "Stop the server and run swap out again."
        ) from exc
    return model_resolve._inside(directory_real, path_real) or model_resolve._inside(directory_abs, path_abs)


def _related(left: str, right: str, table: str | None) -> bool:
    """True when a mount or mark covers `right`.

    A file matches only that file. A directory matches paths beneath it.
    Anything that is not clearly a file or a directory refuses the swap.
    """
    if not left or not right:
        return False
    if os.path.abspath(left) == os.path.abspath(right) or same_object(left, right, table):
        return True
    try:
        info = os.lstat(left)
    except OSError as exc:
        raise TransferError(
            f"cannot tell whether {left} is a file or a directory ({exc}). "
            "Stop the server and run swap out again."
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        if not os.path.exists(left):
            raise TransferError(
                f"cannot tell whether {left} is a file or a directory. "
                "Stop the server and run swap out again."
            )
        if os.path.isdir(left):
            return _beneath(left, right)
        return False
    if stat.S_ISDIR(info.st_mode):
        return _beneath(left, right)
    if stat.S_ISREG(info.st_mode):
        return False
    raise TransferError(
        f"cannot tell whether {left} is a file or a directory. "
        "Stop the server and run swap out again."
    )


def _served_reason(paths: list[str], env, mounts, table: str | None, identity) -> str:
    if mounts is None:
        raise TransferError(
            "container mounts cannot be read. Stop the server and run swap out again."
        )
    mark = _mark_line(env)
    for path in paths:
        if mark and _related(mark, path, table):
            return (
                f"{path} is the served model in the mark file. "
                "Stop the server and run swap out again."
            )
        for mount in mounts:
            if _related(str(mount), path, table):
                return (
                    f"{path} is mounted in a container. "
                    "Stop the server and run swap out again."
                )
    state = _strata_state(env)
    if not state:
        return ""
    pid = state.get("server_pid")
    started = state.get("server_start")
    if pid is None or started is None:
        return ""
    current = identity(pid)
    if current != started:
        return ""
    snapshot = state.get("snapshot") if isinstance(state.get("snapshot"), str) else ""
    config = state.get("config") if isinstance(state.get("config"), str) else ""
    if not snapshot and not config:
        return (
            f"Strata pid {pid} is running and its model path is not in the state file. "
            "Stop Strata and run swap out again."
        )
    if not snapshot:
        raise TransferError(
            f"Strata pid {pid} is running and its snapshot cannot be read. "
            "Stop Strata and run swap out again."
        )
    if not os.path.lexists(snapshot):
        raise TransferError(
            f"the Strata snapshot {snapshot} is missing. Stop Strata and run swap out again."
        )
    watched = [snapshot]
    watched.extend(_snapshot_paths(snapshot))
    if config and not os.path.lexists(config):
        raise TransferError(
            f"the Strata config {config} is missing. Stop Strata and run swap out again."
        )
    if config:
        watched.append(config)
    for item in watched:
        for path in paths:
            if _related(item, path, table):
                return (
                    f"Strata pid {pid} is serving {item}. "
                    "Stop Strata and run swap out again."
                )
    return ""


def _snapshot_paths(path: str) -> list[str]:
    """`cwd`, `tokenizer`, `exe` and draft assets named by a Strata snapshot."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransferError(
            f"the Strata snapshot cannot be read ({exc}). Stop Strata and run swap out again."
        ) from exc
    if not isinstance(payload, dict):
        raise TransferError(
            "the Strata snapshot is not an object. Stop Strata and run swap out again."
        )
    found: list[str] = []
    for key in ("cwd", "tokenizer", "exe"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            found.append(value)
    pins = payload.get("draft_asset_sha256")
    if isinstance(pins, dict):
        for key in pins:
            if isinstance(key, str) and key:
                found.append(key)
    args = payload.get("args")
    if isinstance(args, list):
        split = strata_managed.split_joined_args([item for item in args if isinstance(item, str)])
        found.extend(_argument_paths(split))
    return found


def _argument_paths(split: list[str]) -> list[str]:
    """Absolute paths named by Strata arguments, plus a relative draft path.

    `--flag=value` is read after joined arguments are split, and also when the
    value is still attached. A relative path is watched only for the draft
    flags, because the snapshot already names the working directory.
    """
    found = []
    for index, item in enumerate(split):
        if not item:
            continue
        _flag, sep, inline = item.partition("=")
        if item.startswith("--") and sep and inline and os.path.isabs(inline):
            found.append(inline)
            continue
        if item.startswith("--"):
            continue
        if os.path.isabs(item):
            found.append(item)
            continue
        previous = split[index - 1] if index else ""
        if previous in _DRAFT_FLAGS:
            found.append(item)
    return found


def read_docker_mounts(env=None) -> list[str]:
    """Host paths mounted into this compose project. Unreadable means refuse."""
    env = _env_map(env)
    docker = str(env.get("A770B_DOCKER", "docker"))
    project = str(env.get("A770B_COMPOSE_PROJECT", "a770-builder"))
    try:
        listed = subprocess.run(
            [docker, "ps", "-q", "--filter", f"label=com.docker.compose.project={project}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TransferError(
            "container mounts cannot be read. Stop the server and run swap out again."
        ) from exc
    if listed.returncode != 0:
        raise TransferError(
            "container mounts cannot be read. Stop the server and run swap out again."
        )
    sources: list[str] = []
    for cid in listed.stdout.split():
        try:
            inspected = subprocess.run(
                [docker, "inspect", "-f", "{{json .Mounts}}", cid],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TransferError(
                "container mounts cannot be read. Stop the server and run swap out again."
            ) from exc
        if inspected.returncode != 0:
            raise TransferError(
                "container mounts cannot be read. Stop the server and run swap out again."
            )
        try:
            payload = json.loads(inspected.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise TransferError(
                "container mounts cannot be read. Stop the server and run swap out again."
            ) from exc
        if not isinstance(payload, list):
            raise TransferError(
                "container mounts cannot be read. Stop the server and run swap out again."
            )
        for item in payload:
            if isinstance(item, dict) and item.get("Source"):
                sources.append(str(item["Source"]))
    return sources


def _locate_pair(env, name: str):
    relation = _configured_relation(env)
    if relation:
        raise TransferError(
            f"working and storage are {relation}. swap out did not remove {name}."
        )
    working = _hits(model_resolve.split_dirs(env.get("A770B_MODELS")), name)
    storage = _hits(model_resolve.split_dirs(env.get("A770B_MODEL_STORE")), name)
    if not working and not storage:
        raise TransferError(f"no copy of {name}")
    if not working or not storage:
        only = (working or storage)[0].path
        raise TransferError(f"only one copy of {name} is in {only}. swap out did not remove it.")
    if len(working) != 1 or len(storage) != 1:
        raise TransferError(
            f"swap out needs one working copy and one storage copy of {name}."
        )
    return working[0], storage[0]


def _artifact_rels(row: dict) -> list[str]:
    artifact = row.get("artifact")
    rels: list[str] = []
    if isinstance(artifact, dict) and isinstance(artifact.get("files"), list):
        for item in artifact["files"]:
            if isinstance(item, dict):
                rel = item.get("local_path") or item.get("path")
                if isinstance(rel, str) and rel:
                    rels.append(rel)
    return rels


def _row_model_name(row: dict) -> str:
    model = row.get("model")
    if isinstance(model, str) and model and not os.path.isabs(model):
        return os.path.basename(model.rstrip("/"))
    return ""


def _row_weight_name(row: dict) -> str:
    """The file or directory the row serves.

    Flat artifact files name a directory when the row's model is not one of
    those files. A shared top directory in the artifact paths is that directory.
    """
    rels = _artifact_rels(row)
    model = _row_model_name(row)
    if rels:
        tops = {rel.split("/")[0] for rel in rels}
        if len(tops) == 1 and any("/" in rel for rel in rels):
            return next(iter(tops))
        names = {os.path.basename(rel) for rel in rels}
        if model and model not in names and all("/" not in rel for rel in rels):
            return model
        return os.path.basename(rels[0])
    return model


def _artifact_rows(env, name: str) -> list[dict]:
    """The rows this subject belongs to.

    A profile name is that one row. A weight name matches every row that serves
    it. None means there is nothing to compare.
    """
    row = _profile(env, name)
    if isinstance(row, dict):
        return [row]
    matched = []
    for item in _load_rows(env).values():
        if isinstance(item, dict) and _row_weight_name(item) == name:
            matched.append(item)
    return matched


def _digests_for(row: dict, filename: str) -> set[str]:
    digests: set[str] = set()
    artifact = row.get("artifact")
    files = artifact.get("files") if isinstance(artifact, dict) else None
    if not isinstance(files, list):
        return digests
    for item in files:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path", ""))
        local = str(item.get("local_path", ""))
        if filename in (os.path.basename(path), os.path.basename(local), path, local):
            digest = item.get("sha256")
            if isinstance(digest, str) and digest:
                digests.add(digest)
    return digests


def _artifact_sha(env, name: str, filename: str) -> str:
    """The digest every matched row gives this file.

    Several rows are accepted when they agree. They are not a guess: when the
    digests differ, or none names the file, the caller says nothing.
    """
    rows = _artifact_rows(env, name)
    if not rows:
        return ""
    digests: set[str] = set()
    for row in rows:
        digests.update(_digests_for(row, filename))
    if len(digests) == 1:
        return next(iter(digests))
    return ""


def _strata_name(path: str) -> bool:
    return path.endswith(".strata.json")


def _subject_name(env, name: str) -> str:
    """The file or directory a profile names, or `name` when it is already a file."""
    row = _profile(env, name)
    if not isinstance(row, dict):
        return name
    weight = _row_weight_name(row)
    return weight or name


def swap_out(
    name: str,
    *,
    yes: bool,
    env=None,
    mounts=None,
    mountinfo_text: str | None = None,
    identity=None,
    mount_reader=None,
) -> int:
    env = _env_map(env)
    if _strata_name(name):
        raise TransferError(
            "refusing to move a Strata config. Regenerate it with artifact.prepare "
            "on this host so its absolute paths match."
        )
    name = _subject_name(env, name)
    if _strata_name(name):
        raise TransferError(
            "refusing to move a Strata config. Regenerate it with artifact.prepare "
            "on this host so its absolute paths match."
        )
    work, store = _locate_pair(env, name)
    if _strata_name(work.path) or _strata_name(store.path):
        raise TransferError(
            "refusing to move a Strata config. Regenerate it with artifact.prepare "
            "on this host so its absolute paths match."
        )
    table = _mount_table(mountinfo_text)
    reason = _object_reason(work.path, store.path, table)
    if reason:
        raise TransferError(f"{work.path} and {store.path} are {reason}. Nothing was removed.")
    pairs = _pairs_for(work.path, store.path)
    for left, right in pairs:
        reason = _object_reason(left, right, table)
        if reason:
            raise TransferError(f"{left} and {right} are {reason}. Nothing was removed.")
    if identity is None:
        identity = strata_managed.process_identity
    if yes and mounts is None:
        mounts = read_docker_mounts(env) if mount_reader is None else mount_reader()
    if yes:
        served = _served_reason([item[0] for item in pairs], env, mounts, table, identity)
        if served:
            raise TransferError(served)
    if not yes:
        print(
            "\n".join(
                [
                    f"swap out {name}",
                    f"working: {work.path}",
                    f"storage: {store.path}",
                    f"run swap out {name} --yes to remove the working copy",
                ]
            )
        )
        return 2
    fd = _acquire_models_lock(env)
    try:
        fresh_reason = _object_reason(work.path, store.path, table)
        if fresh_reason:
            raise TransferError(
                f"{work.path} and {store.path} are {fresh_reason}. Nothing was removed."
            )
        served = _served_reason([item[0] for item in pairs], env, mounts, table, identity)
        if served:
            raise TransferError(served)
        checked = []
        for left, right in pairs:
            try:
                left_sha = _digest(left)
                right_sha = _digest(right)
            except OSError as exc:
                raise TransferError(f"cannot hash {left} and {right}: {exc}") from exc
            if left_sha != right_sha:
                raise TransferError(
                    f"{left} and {right} differ ({left_sha} and {right_sha}). Nothing was removed."
                )
            artifact = _artifact_sha(env, name, os.path.basename(left))
            if artifact and artifact != left_sha:
                print(
                    f"warning: {left} matches the storage copy but not the artifact sha256. "
                    "The working copy was removed.",
                    file=sys.stderr,
                )
            checked.append((left, work.root))
        rels = []
        removed: list[str] = []
        try:
            for path, root in checked:
                if not root:
                    raise TransferError(f"refusing to remove {path}: its directory is not configured")
                rel = os.path.relpath(path, root)
                _unlink_under(root, rel)
                removed.append(path)
                rels.append(rel)
        except (OSError, TransferError) as exc:
            if not removed and isinstance(exc, TransferError):
                raise
            left = [path for path, _root in checked if path not in removed]
            removed_text = ", ".join(removed) if removed else "nothing"
            left_text = ", ".join(left) if left else "nothing"
            raise TransferError(
                f"removed {removed_text}; still present: {left_text}. {exc} "
                "Remove the remaining files and run swap out again."
            ) from exc
        if os.path.isdir(work.path):
            _remove_tree_dirs(work.root, rels)
            if work.root and os.path.abspath(work.path) != os.path.abspath(work.root):
                rel = os.path.relpath(work.path, work.root)
                path = os.path.join(os.path.abspath(work.root), *rel.split("/"))
                if os.path.isdir(path) and not os.path.islink(path) and not os.listdir(path):
                    os.rmdir(path)
        print(f"removed {work.path}")
        return 0
    finally:
        os.close(fd)


def _copy_bytes(src: str, dest: str, on_write, root: str | None = None) -> None:
    if root is None:
        root = os.path.dirname(dest)
    _prepare_write(root, dest)
    with open(src, "rb") as incoming, _open_exclusive(dest) as outgoing:
        while True:
            chunk = incoming.read(READ_CHUNK)
            if not chunk:
                break
            if on_write is not None:
                on_write(chunk)
            outgoing.write(chunk)
        outgoing.flush()
        os.fsync(outgoing.fileno())


def _copy_verified(src: str, dest: str, on_write, root: str) -> None:
    _copy_bytes(src, dest, on_write, root)
    try:
        same = _digest(dest) == _digest(src)
    except OSError as exc:
        raise TransferError(f"cannot hash the copy of {src}: {exc}") from exc
    if not same:
        raise TransferError(
            f"sha256 of the copy of {src} does not match. The copy was not kept."
        )
    _require_regular(dest)


def _dest_state(src: str, dest: str) -> str:
    if not os.path.lexists(dest):
        return "missing"
    try:
        info = os.lstat(dest)
    except OSError as exc:
        raise TransferError(f"cannot inspect {dest}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        return "differs"
    try:
        if _digest(dest) == _digest(src):
            return "present"
    except OSError as exc:
        raise TransferError(f"cannot hash {dest}: {exc}") from exc
    return "differs"


def _require_shard_files(primary: str) -> list[str]:
    """Every shard of an -of-N set. A missing shard copies nothing."""
    base = os.path.basename(primary)
    match = model_resolve.SHARD_RE.search(base)
    if match is None:
        return [primary]
    total = int(match.group(2))
    prefix = base[: match.start()]
    directory = os.path.dirname(primary)
    names = [
        os.path.join(directory, f"{prefix}-{number:05d}-of-{total:05d}.gguf")
        for number in range(1, total + 1)
    ]
    missing = [
        os.path.basename(item)
        for item in names
        if not (os.path.lexists(item) and not os.path.isdir(item))
    ]
    if missing:
        raise TransferError(
            f"storage is missing {', '.join(missing)}. Nothing was copied."
        )
    return names


def _swap_in_files(sources: list[str], dest_dir: str, on_write) -> list[str]:
    """Copy every missing file to a temp name, then promote them together."""
    notes = []
    staged = []
    differing = []
    try:
        for src in sources:
            dest = os.path.join(dest_dir, os.path.basename(src))
            state = _dest_state(src, dest)
            if state == "present":
                notes.append(f"present: {dest}")
                continue
            if state == "differs":
                differing.append(dest)
                continue
            temp = os.path.join(dest_dir, ".part." + os.path.basename(src))
            _copy_verified(src, temp, on_write, dest_dir)
            staged.append((temp, dest))
        for temp, dest in staged:
            _promote_new(temp, dest)
            notes.append(f"copied: {dest}")
    finally:
        for src in sources:
            path = os.path.join(dest_dir, ".part." + os.path.basename(src))
            if os.path.lexists(path):
                _unlink_nofollow(path)
    if differing:
        if len(differing) == 1:
            message = f"{differing[0]} differs and was not overwritten."
        else:
            message = f"{', '.join(differing)} differ and were not overwritten."
        copied = [note.removeprefix("copied: ") for note in notes if note.startswith("copied: ")]
        if copied:
            message += " copied: " + ", ".join(copied) + "."
        message += " Replace the differing file and run swap in again."
        raise TransferError(message)
    return notes


def _swap_in_directory(src: str, dest: str, dest_root: str, on_write) -> None:
    """Copy a directory through `.part.<name>`. An existing directory is compared file by file."""
    files = _walk_files(src)
    part = os.path.join(dest_root, ".part." + os.path.basename(dest.rstrip(os.sep)))
    _drop_part(part)
    if not os.path.lexists(dest):
        try:
            for rel, item in files:
                _copy_verified(item, os.path.join(part, *rel.split("/")), on_write, dest_root)
            _require_manifest(part, {rel for rel, _item in files}, "swap in again")
            _promote_dir(part, dest)
        finally:
            _drop_part(part)
        print(f"copied: {dest}")
        return
    if os.path.islink(dest) or not os.path.isdir(dest):
        raise TransferError(
            f"{dest} is not a directory. Remove it and run swap in again."
        )
    missing = []
    differing = []
    for rel, item in files:
        target = os.path.join(dest, *rel.split("/"))
        state = _dest_state(item, target)
        if state == "missing":
            missing.append((rel, item, target))
        elif state == "differs":
            differing.append(rel)
    copied: list[str] = []
    try:
        for rel, item, target in missing:
            _copy_verified(item, os.path.join(part, *rel.split("/")), on_write, dest_root)
        if missing:
            _require_manifest(part, {rel for rel, _item, _target in missing}, "swap in again")
        for rel, _item, target in missing:
            parent = os.path.dirname(target)
            if parent:
                _mkdirs_nofollow(parent)
            _promote_new(os.path.join(part, *rel.split("/")), target)
            copied.append(rel)
            print(f"copied: {target}")
    finally:
        _drop_part(part)
    if differing:
        copied_text = ", ".join(copied)
        differ_text = ", ".join(differing)
        message = f"{dest} does not match. differs: {differ_text}."
        if copied_text:
            message += f" copied: {copied_text}."
        message += " A differing file was not overwritten. Replace the differing files and run swap in again."
        raise TransferError(message)


def _store_where(env) -> str:
    """Where swap in looked. An empty store is unset, not a searched directory."""
    raw = env.get("A770B_MODEL_STORE")
    if not isinstance(raw, str) or not raw.strip():
        return "A770B_MODEL_STORE is unset"
    dirs = model_resolve.split_dirs(raw)
    if not dirs:
        return "A770B_MODEL_STORE is unset"
    return "A770B_MODEL_STORE looks in " + ", ".join(dirs)


def _working_dest(env) -> str:
    working = model_resolve.split_dirs(env.get("A770B_MODELS"))
    if not working:
        raise TransferError("set A770B_MODELS, then run swap in again")
    return working[0]


def swap_in(name: str, *, env=None, disk_usage=None, on_write=None, mountinfo_text: str | None = None) -> int:
    env = _env_map(env)
    if _strata_name(name):
        raise TransferError(
            "refusing to copy a Strata config. Regenerate it with artifact.prepare "
            "on this host so its absolute paths match."
        )
    name = _subject_name(env, name)
    if _strata_name(name):
        raise TransferError(
            "refusing to copy a Strata config. Regenerate it with artifact.prepare "
            "on this host so its absolute paths match."
        )
    storage = _hits(model_resolve.split_dirs(env.get("A770B_MODEL_STORE")), name)
    if not storage:
        raise TransferError(
            f"no storage copy of {name}. fetch downloads a profile; swap in does not. "
            f"{_store_where(env)}."
        )
    if len(storage) != 1:
        listed = ", ".join(item.path for item in storage)
        raise TransferError(f"more than one storage copy of {name}: {listed}")
    src = storage[0].path
    if _strata_name(src):
        raise TransferError(
            "refusing to copy a Strata config. Regenerate it with artifact.prepare "
            "on this host so its absolute paths match."
        )
    dest_root = _working_dest(env)
    dest = os.path.join(dest_root, os.path.basename(src))
    table = _mount_table(mountinfo_text)
    if os.path.lexists(dest) and same_object(src, dest, table):
        print(f"{src} and {dest} are the same file. Nothing was copied.")
        return 0
    directory = os.path.isdir(src) and not os.path.islink(src)
    if directory:
        dest = os.path.join(dest_root, os.path.basename(src.rstrip(os.sep)))
        pairs = [(item, os.path.join(dest, *rel.split("/"))) for rel, item in _walk_files(src)]
    else:
        sources = _require_shard_files(src)
        pairs = [(item, os.path.join(dest_root, os.path.basename(item))) for item in sources]
    total = 0
    needed = 0
    for item, target in pairs:
        try:
            size = os.path.getsize(item)
        except OSError as exc:
            raise TransferError(f"cannot read {item}: {exc}") from exc
        total += size
        if not os.path.lexists(target):
            needed += size
    free = _free_bytes(dest_root, disk_usage)
    print("\n".join([f"swap in {name}", f"source: {src}", f"destination: {dest}", f"size: {total} bytes"]))
    if free < needed:
        raise TransferError(
            f"need {needed} bytes and {free} are free in {dest_root}. "
            "Free space and run swap in again."
        )
    artifact = _artifact_sha(env, name, os.path.basename(src))
    source_sha = ""
    if artifact and os.path.isfile(src) and not os.path.islink(src):
        try:
            source_sha = _digest(src)
        except OSError as exc:
            raise TransferError(f"cannot hash {src}: {exc}") from exc
    fd = _acquire_models_lock(env)
    try:
        os.makedirs(dest_root, exist_ok=True)
        if directory:
            _swap_in_directory(src, dest, dest_root, on_write)
        else:
            for note in _swap_in_files([item for item, _target in pairs], dest_root, on_write):
                print(note)
        if source_sha and artifact and source_sha != artifact:
            print(
                f"warning: {src} sha256 is {source_sha}, not the artifact {artifact}. "
                "The copy was still made.",
                file=sys.stderr,
            )
        return 0
    finally:
        os.close(fd)


def _parse_yes(argv: list[str], usage: str) -> tuple[bool, list[str]]:
    yes = False
    rest = []
    for item in argv:
        if item == "--yes":
            yes = True
        elif item == "--":
            continue
        elif item.startswith("-"):
            raise TransferError(usage)
        else:
            rest.append(item)
    return yes, rest


def cmd_fetch(argv: list[str], **kwargs) -> int:
    usage = "usage: fetch <profile> [--yes]"
    yes, rest = _parse_yes(argv, usage)
    if len(rest) != 1:
        raise TransferError(usage)
    return fetch_profile(rest[0], yes=yes, **kwargs)


def cmd_swap(argv: list[str], **kwargs) -> int:
    usage = "usage: swap in <profile|name> | swap out <name> --yes"
    if not argv or argv[0] not in ("in", "out"):
        raise TransferError(usage)
    direction = argv[0]
    yes, rest = _parse_yes(argv[1:], usage)
    if len(rest) != 1:
        raise TransferError(usage)
    if direction == "in":
        if yes:
            raise TransferError("swap in does not take --yes. Run swap in <profile|name>.")
        return swap_in(rest[0], **{key: kwargs[key] for key in ("env", "disk_usage", "on_write", "mountinfo_text") if key in kwargs})
    return swap_out(rest[0], yes=yes, **{key: kwargs[key] for key in ("env", "mounts", "mountinfo_text", "identity", "mount_reader") if key in kwargs})


def main(argv: list[str] | None = None, **kwargs) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    usage = (
        "usage: model_transfer.py fetch <profile> [--yes] | "
        "swap in <profile|name> | swap out <name> --yes"
    )
    try:
        if not argv or argv[0] not in ("fetch", "swap"):
            raise TransferError(usage)
        if argv[0] == "fetch":
            return cmd_fetch(argv[1:], **kwargs)
        return cmd_swap(argv[1:], **kwargs)
    except TransferError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
