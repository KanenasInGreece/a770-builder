#!/usr/bin/env python3
"""Offline tests for fetch and swap. Nothing here contacts a real host."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))

import model_transfer  # noqa: E402
import strata_managed  # noqa: E402
from model_transfer import TransferError  # noqa: E402

REV = "a" * 40
TOKEN = "hf-test-token"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Usage:
    def __init__(self, free: int):
        self.free = free


class _Body:
    def __init__(self, status: int, body: bytes = b"", headers=None, fail_at: int | None = None):
        self.status = status
        self.headers = headers or {}
        self._body = body
        self._off = 0
        self.fail_at = fail_at

    def read(self, amount=-1):
        if self.fail_at is not None and self._off >= self.fail_at:
            raise ConnectionError("reset")
        if amount is None or amount < 0:
            amount = len(self._body) - self._off
        if self.fail_at is not None:
            amount = min(amount, self.fail_at - self._off)
        chunk = self._body[self._off : self._off + amount]
        self._off += len(chunk)
        return chunk

    def close(self):
        return None


class _Opener:
    def __init__(self, routes: list):
        self.routes = routes
        self.calls: list[tuple[str, str | None]] = []

    def open(self, request, timeout=None):
        auth = request.get_header("Authorization")
        self.calls.append((request.full_url, auth))
        for predicate, factory in self.routes:
            if predicate(request.full_url):
                return factory()
        raise AssertionError(request.full_url)


def _api(body: bytes = b'{"gated": false}', status: int = 200):
    return lambda url: "/api/models/" in url, lambda: _Body(status, body)


def _file(url_tail: str, body: bytes, status: int = 200, headers=None, fail_at: int | None = None):
    return (
        lambda url, tail=url_tail: url.endswith(tail),
        lambda: _Body(status, body, headers, fail_at),
    )


def _profile(path: Path, files: list[dict], **extra) -> None:
    artifact = {
        "repo": "org/weights",
        "revision": REV,
        "licence": "apache-2.0",
        "files": files,
    }
    artifact.update(extra)
    path.write_text(
        json.dumps({"profiles": {"demo": {"model": "model.gguf", "artifact": artifact}}}),
        encoding="utf-8",
    )


def _env(tmp_path: Path, **extra) -> dict:
    home = tmp_path / "home"
    data = tmp_path / "data"
    dest = tmp_path / "download"
    for path in (home, data, dest):
        path.mkdir(exist_ok=True)
    env = {
        "A770B_DATA": str(data),
        "A770B_DOWNLOAD_DIR": str(dest),
        "A770B_PROFILES_FILE": str(tmp_path / "profiles.json"),
        "A770B_MODELS": str(dest),
        "HOME": str(home),
        "PATH": os.environ.get("PATH", ""),
    }
    env.update(extra)
    return env


def _file_row(name: str, body: bytes, local: str | None = None) -> dict:
    row = {"path": name, "bytes": len(body), "sha256": _sha(body)}
    if local:
        row["local_path"] = local
    return row


def _run(argv: list[str], env: dict, opener=None, **kwargs):
    return model_transfer.main(argv, env=env, opener=opener, **kwargs)


def test_fetch_plan_prints_size_licence_destination_and_free_space(tmp_path):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api()])
    code = _run(["fetch", "demo"], env, opener)
    assert code == 2
    text = ""  # main prints to stdout; capture via the function instead
    assert opener.calls and "/api/models/" in opener.calls[0][0]
    assert all("/resolve/" not in url for url, _auth in opener.calls)


def test_fetch_plan_text(tmp_path, capsys):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api()])
    code = _run(["fetch", "demo"], env, opener)
    out = capsys.readouterr().out
    assert code == 2
    assert "size: 7 bytes" in out
    assert "licence: apache-2.0" in out
    assert env["A770B_DOWNLOAD_DIR"] in out
    assert "free space:" in out
    assert "fetch demo --yes" in out
    assert not (Path(env["A770B_DOWNLOAD_DIR"]) / "model.gguf").exists()


def test_fetch_yes_verifies_and_promotes(tmp_path, capsys):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])
    code = _run(["fetch", "demo", "--yes"], env, opener)
    err = capsys.readouterr()
    assert code == 0, err.err
    dest = Path(env["A770B_DOWNLOAD_DIR"]) / "model.gguf"
    assert dest.read_bytes() == body
    assert list(Path(env["A770B_DOWNLOAD_DIR"]).glob(".*")) == []
    assert TOKEN not in err.out and TOKEN not in err.err


def test_fetch_sends_a_token_only_as_a_header(tmp_path, capsys):
    body = b"weights"
    env = _env(tmp_path, HF_TOKEN=TOKEN)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])
    code = _run(["fetch", "demo", "--yes"], env, opener)
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert TOKEN not in captured.out and TOKEN not in captured.err
    for url, auth in opener.calls:
        assert TOKEN not in url
        assert auth == "Bearer " + TOKEN


def test_fetch_reads_the_token_file_and_does_not_print_it(tmp_path, capsys):
    body = b"weights"
    env = _env(tmp_path)
    token_path = Path(env["HOME"]) / ".cache" / "huggingface" / "token"
    token_path.parent.mkdir(parents=True)
    token_path.write_text(TOKEN + "\n", encoding="utf-8")
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])
    assert _run(["fetch", "demo", "--yes"], env, opener) == 0
    captured = capsys.readouterr()
    assert TOKEN not in captured.out and TOKEN not in captured.err
    assert opener.calls[-1][1] == "Bearer " + TOKEN


def test_cross_host_redirect_drops_the_token_and_follows(tmp_path):
    body = b"weights"
    env = _env(tmp_path, HF_TOKEN=TOKEN)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener(
        [
            _api(),
            (
                lambda url: url.endswith("/model.gguf") and "cdn.example" not in url,
                lambda: _Body(302, headers={"Location": "https://cdn.example/signed/model.gguf"}),
            ),
            _file("/signed/model.gguf", body),
        ]
    )
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    assert (Path(env["A770B_DOWNLOAD_DIR"]) / "model.gguf").read_bytes() == body
    cdn = [(url, auth) for url, auth in opener.calls if "cdn.example" in url]
    assert cdn == [("https://cdn.example/signed/model.gguf", None)]
    assert any(
        auth == "Bearer " + TOKEN and url.endswith("/resolve/" + REV + "/model.gguf")
        for url, auth in opener.calls
    )


def test_cross_host_redirect_refuses_a_token_in_the_url(tmp_path):
    body = b"weights"
    env = _env(tmp_path, HF_TOKEN=TOKEN)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener(
        [
            _api(),
            _file("/model.gguf", b"", 302, {"Location": "https://cdn.example/get?token=" + TOKEN}),
        ]
    )
    with pytest.raises(TransferError, match="token"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    assert all("cdn.example" not in url for url, _auth in opener.calls)


def test_same_host_redirect_keeps_the_token(tmp_path):
    body = b"weights"
    env = _env(tmp_path, HF_TOKEN=TOKEN)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener(
        [
            _api(),
            (
                lambda url: url.endswith("/model.gguf") and "/redirected/" not in url,
                lambda: _Body(302, headers={"Location": f"https://huggingface.co/redirected/model.gguf"}),
            ),
            _file("/redirected/model.gguf", body),
        ]
    )
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    assert opener.calls[-1][1] == "Bearer " + TOKEN
    assert "huggingface.co" in opener.calls[-1][0]


def test_http_redirect_is_refused(tmp_path):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener(
        [_api(), _file("/model.gguf", b"", 302, {"Location": "http://huggingface.co/org/weights/model.gguf"})]
    )
    with pytest.raises(TransferError, match="not https"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)


def test_missing_artifact_names_every_missing_field(tmp_path, capsys):
    env = _env(tmp_path)
    Path(env["A770B_PROFILES_FILE"]).write_text(
        json.dumps({"profiles": {"demo": {"model": "model.gguf"}}}),
        encoding="utf-8",
    )
    code = _run(["fetch", "demo", "--yes"], env, _Opener([]))
    err = capsys.readouterr().err
    assert code == 2
    for field in ("repo", "revision", "licence", "files"):
        assert field in err


def test_unsafe_artifact_path_is_refused_before_download(tmp_path):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("../model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])
    with pytest.raises(TransferError, match="path"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    assert not any("/resolve/" in url for url, _auth in opener.calls)


def test_symlink_cannot_redirect_the_download(tmp_path):
    body = b"weights"
    env = _env(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    root = Path(env["A770B_DOWNLOAD_DIR"])
    (root / "sub").symlink_to(outside, target_is_directory=True)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("sub/model.gguf", body)])
    opener = _Opener([_api(), _file("/sub/model.gguf", body)])
    with pytest.raises(TransferError, match="outside"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    assert not (outside / "model.gguf").exists()


def test_interrupted_download_promotes_nothing(tmp_path):
    body = b"weights-that-stop"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body, fail_at=4)])
    with pytest.raises(TransferError, match="ended after"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    dest = Path(env["A770B_DOWNLOAD_DIR"])
    assert not (dest / "model.gguf").exists()
    assert not any(not name.startswith(".") for name in os.listdir(dest))


def test_hash_mismatch_promotes_nothing(tmp_path):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", b"wrong!!")])
    with pytest.raises(TransferError, match="sha256"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    assert not (Path(env["A770B_DOWNLOAD_DIR"]) / "model.gguf").exists()


def test_full_disk_is_refused_before_download(tmp_path):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])

    def disk_usage(_path):
        return _Usage(1)

    with pytest.raises(TransferError, match="free"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener, disk_usage=disk_usage)
    assert opener.calls == []
    assert not (Path(env["A770B_DOWNLOAD_DIR"]) / "model.gguf").exists()


def test_enospc_during_write_promotes_nothing(tmp_path):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])

    def on_write(_chunk):
        raise OSError(errno.ENOSPC, "no space")

    with pytest.raises(TransferError, match="disk filled"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener, on_write=on_write)
    dest = Path(env["A770B_DOWNLOAD_DIR"])
    assert not (dest / "model.gguf").exists()
    assert not list(dest.glob(".part.*"))


def test_existing_different_file_is_left_in_place(tmp_path, capsys):
    body = b"weights"
    env = _env(tmp_path)
    dest = Path(env["A770B_DOWNLOAD_DIR"]) / "model.gguf"
    dest.write_bytes(b"manual!")
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])
    code = model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    captured = capsys.readouterr()
    assert code == 0
    assert dest.read_bytes() == b"manual!"
    assert "left in place" in captured.out
    assert all("/resolve/" not in url for url, _auth in opener.calls)


def test_matching_file_is_not_downloaded_again(tmp_path):
    body = b"weights"
    env = _env(tmp_path)
    dest = Path(env["A770B_DOWNLOAD_DIR"]) / "model.gguf"
    dest.write_bytes(body)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    assert all("/resolve/" not in url for url, _auth in opener.calls)


def test_gated_repo_prints_the_licence_page(tmp_path, capsys):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(b'{"gated": "manual"}')])
    assert _run(["fetch", "demo"], env, opener) == 2
    assert "gated licence: https://huggingface.co/org/weights" in capsys.readouterr().out


def test_unreadable_licence_page_still_names_the_artefact_licence(tmp_path, capsys):
    body = b"weights"
    env = _env(tmp_path)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(b"not-json", status=500), _file("/model.gguf", body)])
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    assert "the licence page was not read" in capsys.readouterr().out
    assert (Path(env["A770B_DOWNLOAD_DIR"]) / "model.gguf").read_bytes() == body


def test_checkpoint_tree_uses_a_dot_directory(tmp_path):
    body = b"cfg"
    weights = b"ww"
    env = _env(tmp_path)
    _profile(
        Path(env["A770B_PROFILES_FILE"]),
        [_file_row("ckpt/config.json", body), _file_row("ckpt/model.safetensors", weights)],
    )
    opener = _Opener(
        [
            _api(),
            _file("/ckpt/config.json", body),
            _file("/ckpt/model.safetensors", weights),
        ]
    )
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    root = Path(env["A770B_DOWNLOAD_DIR"])
    assert (root / "ckpt" / "config.json").read_bytes() == body
    assert (root / "ckpt" / "model.safetensors").read_bytes() == weights
    assert not list(root.glob(".part.*"))


def test_lock_timeout_happens_before_any_open(tmp_path):
    body = b"weights"
    env = _env(tmp_path, A770B_MODELS_LOCK_TIMEOUT_S="0")
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    lock = Path(env["A770B_DATA"]) / "models.lock.flock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    opener = _Opener([_api(), _file("/model.gguf", body)])
    try:
        with pytest.raises(TransferError, match="models.lock.flock"):
            model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    finally:
        os.close(fd)
    assert opener.calls == []


def test_symlink_data_directory_is_refused(tmp_path):
    body = b"weights"
    real = tmp_path / "real-data"
    real.mkdir()
    link = tmp_path / "link-data"
    link.symlink_to(real, target_is_directory=True)
    env = _env(tmp_path, A770B_DATA=str(link))
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api()])
    with pytest.raises(TransferError, match="symlink data directory"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    assert opener.calls == []


def test_cli_usage_and_missing_artifact_do_not_download(tmp_path):
    env = _env(tmp_path)
    Path(env["A770B_PROFILES_FILE"]).write_text(
        json.dumps({"profiles": {"demo": {"model": "m.gguf"}}}),
        encoding="utf-8",
    )
    script = ROOT / "harness" / "model_transfer.py"
    base = os.environ.copy()
    base.update(env)
    usage = subprocess.run([sys.executable, "-B", str(script)], capture_output=True, text=True, env=base)
    assert usage.returncode == 2
    assert "usage:" in usage.stderr
    missing = subprocess.run(
        [sys.executable, "-B", str(script), "fetch", "demo", "--yes"],
        capture_output=True,
        text=True,
        env=base,
    )
    assert missing.returncode == 2
    assert "repo" in missing.stderr
    assert "network call" not in missing.stderr


def _pair(tmp_path: Path, body: bytes = b"same-bytes"):
    work = tmp_path / "work"
    store = tmp_path / "store"
    data = tmp_path / "data"
    for path in (work, store, data, tmp_path / "home"):
        path.mkdir()
    (work / "model.gguf").write_bytes(body)
    (store / "model.gguf").write_bytes(body)
    env = {
        "A770B_MODELS": str(work),
        "A770B_MODEL_STORE": str(store),
        "A770B_DATA": str(data),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    return work, store, env


def _out(name, env, **kwargs):
    kwargs.setdefault("mounts", [])
    kwargs.setdefault("mountinfo_text", "")
    return model_transfer.swap_out(name, env=env, **kwargs)


def test_swap_out_without_yes_removes_nothing(tmp_path, capsys):
    work, _store, env = _pair(tmp_path)
    code = _out("model.gguf", env, yes=False)
    assert code == 2
    assert "swap out model.gguf --yes" in capsys.readouterr().out
    assert (work / "model.gguf").is_file()


def test_swap_out_removes_the_working_copy_when_the_hashes_match(tmp_path):
    work, store, env = _pair(tmp_path)
    assert _out("model.gguf", env, yes=True) == 0
    assert not (work / "model.gguf").exists()
    assert (store / "model.gguf").read_bytes() == b"same-bytes"


def test_only_one_copy_is_kept(tmp_path):
    work, store, env = _pair(tmp_path)
    (store / "model.gguf").unlink()
    with pytest.raises(TransferError, match="only one copy"):
        _out("model.gguf", env, yes=True)
    assert (work / "model.gguf").is_file()


def test_same_directory_is_refused(tmp_path):
    work, _store, env = _pair(tmp_path)
    env["A770B_MODEL_STORE"] = env["A770B_MODELS"]
    with pytest.raises(TransferError, match="same directory"):
        _out("model.gguf", env, yes=True)
    assert (work / "model.gguf").is_file()


def test_nested_directories_are_refused(tmp_path):
    _work, store, env = _pair(tmp_path)
    inner = store / "inner"
    inner.mkdir()
    (inner / "model.gguf").write_bytes(b"same-bytes")
    env["A770B_MODELS"] = str(inner)
    with pytest.raises(TransferError, match="nested"):
        _out("model.gguf", env, yes=True)
    assert (inner / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_symlink_is_the_same_file_by_realpath(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    (work / "model.gguf").symlink_to(store / "model.gguf")
    with pytest.raises(TransferError, match="realpath"):
        _out("model.gguf", env, yes=True)
    assert (work / "model.gguf").is_symlink()
    assert (store / "model.gguf").is_file()


def test_hardlink_is_the_same_file_by_inode(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    os.link(store / "model.gguf", work / "model.gguf")
    with pytest.raises(TransferError, match="inode"):
        _out("model.gguf", env, yes=True)
    assert (work / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_mountinfo_file_identity_is_refused(tmp_path):
    work, store, env = _pair(tmp_path)
    left = work / "model.gguf"
    right = store / "model.gguf"
    table = (
        f"20 1 8:1 /data/model.gguf {left} rw - ext4 /dev/sda rw\n"
        f"21 1 8:1 /data/model.gguf {right} rw - ext4 /dev/sda rw\n"
        "1 0 8:2 / / rw - ext4 /dev/root rw\n"
    )
    with pytest.raises(TransferError, match=r"same file \(mountinfo\)"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert left.is_file() and right.is_file()


def test_mountinfo_parent_identity_is_refused(tmp_path):
    work, store, env = _pair(tmp_path)
    left = work / "model.gguf"
    right = store / "model.gguf"
    table = (
        f"30 1 8:9 /alone {right} rw - ext4 /dev/sdb rw\n"
        f"10 1 8:1 /one {work} rw - ext4 /dev/sda rw\n"
        f"11 1 8:1 /one {store} rw - ext4 /dev/sda rw\n"
    )
    with pytest.raises(TransferError, match=r"same parent directory \(mountinfo\)"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert left.is_file() and right.is_file()


def test_different_hashes_remove_nothing(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").write_bytes(b"working!")
    (store / "model.gguf").write_bytes(b"storage!")
    with pytest.raises(TransferError, match="differ"):
        _out("model.gguf", env, yes=True)
    assert (work / "model.gguf").read_bytes() == b"working!"
    assert (store / "model.gguf").read_bytes() == b"storage!"


def test_fresh_hash_ignores_a_cache_that_says_they_match(tmp_path):
    work, store, env = _pair(tmp_path, b"12345678")
    (work / "model.gguf").write_bytes(b"working!")
    (store / "model.gguf").write_bytes(b"storage!")
    cache = {}
    for path in (work / "model.gguf", store / "model.gguf"):
        stat = path.stat()
        cache[os.path.realpath(path)] = {
            "bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "sha256": "ab" * 32,
        }
    data = Path(env["A770B_DATA"])
    (data / "model-hashes.json").write_text(json.dumps(cache), encoding="utf-8")
    with pytest.raises(TransferError, match="differ"):
        _out("model.gguf", env, yes=True)
    assert (work / "model.gguf").is_file()


def test_matching_copies_that_differ_from_the_artifact_are_removed_with_a_warning(tmp_path, capsys):
    body = b"same-bytes"
    work, store, env = _pair(tmp_path, body)
    env["A770B_PROFILES_FILE"] = str(tmp_path / "profiles.json")
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", b"other!!")])
    assert _out("model.gguf", env, yes=True) == 0
    assert "not the artifact" in capsys.readouterr().err
    assert not (work / "model.gguf").exists()
    assert (store / "model.gguf").read_bytes() == body


def test_mark_file_refuses_a_served_model(tmp_path):
    work, _store, env = _pair(tmp_path)
    mark = Path(env["A770B_DATA"]) / "logs" / "llamacpp-a770.model"
    mark.parent.mkdir()
    mark.write_text(str(work / "model.gguf") + "\n8192\n", encoding="utf-8")
    with pytest.raises(TransferError, match="mark file"):
        _out("model.gguf", env, yes=True)
    assert (work / "model.gguf").is_file()


def test_container_mount_refuses_a_served_model(tmp_path):
    work, _store, env = _pair(tmp_path)
    with pytest.raises(TransferError, match="mounted in a container"):
        _out("model.gguf", env, yes=True, mounts=[str(work)])
    assert (work / "model.gguf").is_file()


def test_unreadable_container_mounts_refuse(tmp_path):
    work, _store, env = _pair(tmp_path)
    env["A770B_DOCKER"] = str(tmp_path / "missing-docker")
    with pytest.raises(TransferError, match="container mounts cannot be read"):
        _out("model.gguf", env, yes=True, mounts=None)
    assert (work / "model.gguf").is_file()


def test_live_strata_pid_refuses_its_model(tmp_path):
    work, _store, env = _pair(tmp_path)
    proc = subprocess.Popen(["sleep", "60"])
    try:
        started = strata_managed.process_identity(proc.pid)
        assert started
        state = Path(env["A770B_DATA"]) / "logs" / "strata-instance.json"
        state.parent.mkdir()
        state.write_text(
            json.dumps(
                {"server_pid": proc.pid, "server_start": started, "snapshot": str(work / "model.gguf")}
            ),
            encoding="utf-8",
        )
        with pytest.raises(TransferError, match="Strata"):
            _out("model.gguf", env, yes=True)
        assert (work / "model.gguf").is_file()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_dead_strata_pid_does_not_block_removal(tmp_path):
    work, _store, env = _pair(tmp_path)
    state = Path(env["A770B_DATA"]) / "logs" / "strata-instance.json"
    state.parent.mkdir()
    state.write_text(
        json.dumps({"server_pid": 2**31 - 1, "server_start": "not-live", "snapshot": str(work / "model.gguf")}),
        encoding="utf-8",
    )
    assert _out("model.gguf", env, yes=True) == 0
    assert not (work / "model.gguf").exists()


def test_live_strata_without_a_model_path_refuses(tmp_path):
    work, _store, env = _pair(tmp_path)
    proc = subprocess.Popen(["sleep", "60"])
    try:
        started = strata_managed.process_identity(proc.pid)
        state = Path(env["A770B_DATA"]) / "logs" / "strata-instance.json"
        state.parent.mkdir()
        state.write_text(
            json.dumps({"server_pid": proc.pid, "server_start": started}),
            encoding="utf-8",
        )
        with pytest.raises(TransferError, match="model path is not"):
            _out("model.gguf", env, yes=True)
        assert (work / "model.gguf").is_file()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_missing_storage_shard_removes_nothing(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    (store / "model.gguf").unlink()
    for number, folder in ((1, work), (2, work), (1, store)):
        (folder / f"weights-0000{number}-of-00002.gguf").write_bytes(b"same-bytes")
    with pytest.raises(TransferError, match="00002"):
        _out("weights-00001-of-00002.gguf", env, yes=True)
    assert (work / "weights-00001-of-00002.gguf").is_file()
    assert (work / "weights-00002-of-00002.gguf").is_file()


def test_matching_shards_are_removed_together(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    (store / "model.gguf").unlink()
    for number in (1, 2):
        name = f"weights-0000{number}-of-00002.gguf"
        (work / name).write_bytes(b"same-bytes")
        (store / name).write_bytes(b"same-bytes")
    assert _out("weights-00001-of-00002.gguf", env, yes=True) == 0
    assert not (work / "weights-00001-of-00002.gguf").exists()
    assert not (work / "weights-00002-of-00002.gguf").exists()
    assert (store / "weights-00001-of-00002.gguf").is_file()
    assert (store / "weights-00002-of-00002.gguf").is_file()


def test_removing_a_symlink_does_not_delete_its_target(tmp_path):
    work, store, env = _pair(tmp_path)
    third = tmp_path / "third.gguf"
    third.write_bytes(b"same-bytes")
    (work / "model.gguf").unlink()
    (work / "model.gguf").symlink_to(third)
    assert _out("model.gguf", env, yes=True) == 0
    assert not (work / "model.gguf").exists()
    assert third.read_bytes() == b"same-bytes"
    assert (store / "model.gguf").is_file()


def test_swap_in_accepts_a_profile_name(tmp_path):
    work, _store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    env["A770B_PROFILES_FILE"] = str(tmp_path / "profiles.json")
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", b"same-bytes")])
    assert model_transfer.swap_in("demo", env=env, mountinfo_text="") == 0
    assert (work / "model.gguf").read_bytes() == b"same-bytes"


def test_swap_in_copies_when_there_is_room(tmp_path, capsys):
    _work, store, env = _pair(tmp_path)
    (tmp_path / "work" / "model.gguf").unlink()
    code = model_transfer.swap_in("model.gguf", env=env, mountinfo_text="")
    captured = capsys.readouterr().out
    assert code == 0
    assert "source:" in captured and "destination:" in captured and "size:" in captured
    assert (tmp_path / "work" / "model.gguf").read_bytes() == (store / "model.gguf").read_bytes()
    assert (store / "model.gguf").is_file()


def test_swap_in_refuses_a_strata_config(tmp_path):
    work, store, env = _pair(tmp_path)
    (store / "run.strata.json").write_text("{}\n", encoding="utf-8")
    with pytest.raises(TransferError, match="artifact.prepare"):
        model_transfer.swap_in("run.strata.json", env=env, mountinfo_text="")
    assert not (work / "run.strata.json").exists()


def test_swap_in_does_not_overwrite_a_different_file(tmp_path, capsys):
    work, _store, env = _pair(tmp_path)
    (work / "model.gguf").write_bytes(b"manual!!")
    code = model_transfer.main(["swap", "in", "model.gguf"], env=env, mountinfo_text="")
    assert code == 2
    assert (work / "model.gguf").read_bytes() == b"manual!!"
    assert "was not overwritten" in capsys.readouterr().err


def test_swap_in_says_when_the_file_is_already_the_same_object(tmp_path, capsys):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    (work / "model.gguf").symlink_to(store / "model.gguf")
    code = model_transfer.swap_in("model.gguf", env=env, mountinfo_text="")
    assert code == 0
    assert "same file" in capsys.readouterr().out
    assert (work / "model.gguf").is_symlink()


def test_swap_in_does_not_download(tmp_path):
    _work, _store, env = _pair(tmp_path)
    (tmp_path / "store" / "model.gguf").unlink()
    with pytest.raises(TransferError, match="does not"):
        model_transfer.swap_in("model.gguf", env=env, mountinfo_text="")


def test_swap_in_copies_a_file_that_differs_from_the_artifact(tmp_path, capsys):
    work, store, env = _pair(tmp_path, b"stored!")
    (work / "model.gguf").unlink()
    env["A770B_PROFILES_FILE"] = str(tmp_path / "profiles.json")
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", b"other!!")])
    assert model_transfer.swap_in("model.gguf", env=env, mountinfo_text="") == 0
    assert "not the artifact" in capsys.readouterr().err
    assert (work / "model.gguf").read_bytes() == (store / "model.gguf").read_bytes()


def test_swap_in_interrupted_copy_leaves_no_file(tmp_path):
    work, _store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()

    def on_write(_chunk):
        raise OSError("interrupted")

    with pytest.raises(OSError, match="interrupted"):
        model_transfer.swap_in("model.gguf", env=env, mountinfo_text="", on_write=on_write)
    assert not (work / "model.gguf").exists()
    assert not list(work.glob(".part.*"))


def test_swap_in_copies_split_shards(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    (store / "model.gguf").unlink()
    for number in (1, 2):
        name = f"weights-0000{number}-of-00002.gguf"
        (store / name).write_bytes(f"shard{number}".encode())
    assert model_transfer.swap_in("weights-00001-of-00002.gguf", env=env, mountinfo_text="") == 0
    for number in (1, 2):
        name = f"weights-0000{number}-of-00002.gguf"
        assert (work / name).read_bytes() == (store / name).read_bytes()


def test_swap_in_copies_a_directory(tmp_path):
    work, store, env = _pair(tmp_path)
    folder = store / "ckpt"
    folder.mkdir()
    (folder / "config.json").write_bytes(b"cfg")
    (folder / "model.safetensors").write_bytes(b"ww")
    assert model_transfer.swap_in("ckpt", env=env, mountinfo_text="") == 0
    assert (work / "ckpt" / "config.json").read_bytes() == b"cfg"
    assert (work / "ckpt" / "model.safetensors").read_bytes() == b"ww"


def test_swap_in_refuses_when_the_disk_is_full(tmp_path):
    work, _store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()

    def disk_usage(_path):
        return _Usage(0)

    with pytest.raises(TransferError, match="free"):
        model_transfer.swap_in("model.gguf", env=env, mountinfo_text="", disk_usage=disk_usage)
    assert not (work / "model.gguf").exists()


def test_swap_out_cli_takes_the_card_lock_before_it_removes(tmp_path):
    work, _store, env = _pair(tmp_path)
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    env.update(
        A770B_PROJECT=str(ROOT),
        A770B_REFUSE="/nonexistent",
        A770B_ALLOW_NO_NVTOP="1",
        XDG_CONFIG_HOME=str(xdg),
    )
    held = os.environ.copy()
    held.update(env)
    holder = subprocess.Popen(
        ["bash", "-c", f'. "{ROOT}/harness/env.sh"; . "{ROOT}/harness/guard.sh"; card_lock; sleep 30'],
        env=held,
        cwd=ROOT,
    )
    try:
        lock = Path(env["A770B_DATA"]) / "logs" / "local-build.lock"
        ready = False
        for _ in range(50):
            if lock.exists():
                probe = subprocess.run(["bash", "-c", f'flock -n 9 9>>"{lock}"'], env=held)
                if probe.returncode != 0:
                    ready = True
                    break
            subprocess.run(["sleep", "0.05"])
        assert ready
        done = subprocess.run(
            ["bash", str(ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"), "swap", "out", "model.gguf", "--yes"],
            capture_output=True,
            text=True,
            env=held,
            cwd=ROOT,
        )
        assert done.returncode != 0
        assert "card lock" in done.stderr
        assert (work / "model.gguf").is_file()
    finally:
        holder.kill()
        holder.wait(timeout=5)


def test_swap_out_of_a_strata_config_is_refused(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "run.strata.json").write_text("{}\n", encoding="utf-8")
    (store / "run.strata.json").write_text("{}\n", encoding="utf-8")
    with pytest.raises(TransferError, match="artifact.prepare"):
        _out("run.strata.json", env, yes=True)
    assert (work / "run.strata.json").is_file()


def test_fetch_replaces_a_part_symlink_without_writing_through_it(tmp_path):
    body = b"weights"
    outside = tmp_path / "outside"
    outside.write_bytes(b"secret")
    env = _env(tmp_path)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    (root / ".part.model.gguf").symlink_to(outside)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    assert outside.read_bytes() == b"secret"
    dest = root / "model.gguf"
    assert dest.is_file() and not dest.is_symlink()
    assert dest.read_bytes() == body


def test_fetch_drops_a_part_link_without_writing_through_it(tmp_path):
    config = b"cfg-body"
    weights = b"ww-body"
    outside = tmp_path / "outside"
    outside.write_bytes(b"secret")
    env = _env(tmp_path)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    part = root / ".part.ckpt"
    part.mkdir()
    (part / "model.safetensors").symlink_to(outside)
    _profile(
        Path(env["A770B_PROFILES_FILE"]),
        [_file_row("ckpt/config.json", config), _file_row("ckpt/model.safetensors", weights)],
    )
    opener = _Opener([_api(), _file("/ckpt/config.json", config), _file("/ckpt/model.safetensors", weights)])
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    assert outside.read_bytes() == b"secret"
    published = root / "ckpt" / "model.safetensors"
    assert published.is_file() and not published.is_symlink()
    assert published.read_bytes() == weights


def test_swap_in_replaces_a_part_symlink_without_writing_through_it(tmp_path):
    work, store, env = _pair(tmp_path, b"stored!")
    outside = tmp_path / "outside"
    outside.write_bytes(b"secret")
    (work / "model.gguf").unlink()
    (work / ".part.model.gguf").symlink_to(outside)
    assert model_transfer.swap_in("model.gguf", env=env, mountinfo_text="") == 0
    assert outside.read_bytes() == b"secret"
    dest = work / "model.gguf"
    assert dest.is_file() and not dest.is_symlink()
    assert dest.read_bytes() == (store / "model.gguf").read_bytes()


def test_swap_in_drops_a_part_link_without_writing_through_it(tmp_path):
    work, store, env = _pair(tmp_path)
    outside = tmp_path / "outside"
    outside.write_bytes(b"secret")
    folder = store / "ckpt"
    folder.mkdir()
    (folder / "config.json").write_bytes(b"cfg")
    (folder / "model.safetensors").write_bytes(b"ww")
    part = work / ".part.ckpt"
    part.mkdir()
    (part / "model.safetensors").symlink_to(outside)
    assert model_transfer.swap_in("ckpt", env=env, mountinfo_text="") == 0
    assert outside.read_bytes() == b"secret"
    published = work / "ckpt" / "model.safetensors"
    assert published.is_file() and not published.is_symlink()
    assert published.read_bytes() == b"ww"


def test_interrupted_second_download_promotes_no_directory(tmp_path):
    config = b"cfg"
    weights = b"weights-that-stop"
    env = _env(tmp_path)
    _profile(
        Path(env["A770B_PROFILES_FILE"]),
        [_file_row("ckpt/config.json", config), _file_row("ckpt/model.safetensors", weights)],
    )
    opener = _Opener(
        [_api(), _file("/ckpt/config.json", config), _file("/ckpt/model.safetensors", weights, fail_at=4)]
    )
    with pytest.raises(TransferError, match="ended after"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    assert not (root / "ckpt").exists()
    assert not list(root.glob(".part.*"))


def test_interrupted_second_shard_download_promotes_nothing(tmp_path):
    first = b"aaaa"
    second = b"bbbb-stop"
    env = _env(tmp_path)
    _profile(
        Path(env["A770B_PROFILES_FILE"]),
        [
            _file_row("weights-00001-of-00002.gguf", first),
            _file_row("weights-00002-of-00002.gguf", second),
        ],
    )
    opener = _Opener(
        [
            _api(),
            _file("/weights-00001-of-00002.gguf", first),
            _file("/weights-00002-of-00002.gguf", second, fail_at=2),
        ]
    )
    with pytest.raises(TransferError, match="ended after"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    assert not (root / "weights-00001-of-00002.gguf").exists()
    assert not (root / "weights-00002-of-00002.gguf").exists()
    assert not list(root.glob(".part.*"))


def test_interrupted_second_shard_copy_promotes_nothing(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    (store / "model.gguf").unlink()
    for number in (1, 2):
        (store / f"weights-0000{number}-of-00002.gguf").write_bytes(f"shard{number}".encode())
    calls = {"n": 0}

    def on_write(_chunk):
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError("interrupted")

    with pytest.raises(OSError, match="interrupted"):
        model_transfer.swap_in("weights-00001-of-00002.gguf", env=env, mountinfo_text="", on_write=on_write)
    assert not (work / "weights-00001-of-00002.gguf").exists()
    assert not (work / "weights-00002-of-00002.gguf").exists()
    assert not list(work.glob(".part.*"))


def test_fetch_reads_HF_TOKEN_PATH(tmp_path, capsys):
    body = b"weights"
    token_file = tmp_path / "secret-token"
    token_file.write_text(TOKEN + "\n", encoding="utf-8")
    env = _env(tmp_path, HF_TOKEN_PATH=str(token_file))
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    captured = capsys.readouterr()
    assert TOKEN not in captured.out and TOKEN not in captured.err
    assert opener.calls[-1][1] == "Bearer " + TOKEN


def test_fetch_free_space_counts_files_already_present(tmp_path, capsys):
    present = b"here"
    missing = b"need-me!"
    env = _env(tmp_path)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    (root / "ckpt").mkdir()
    (root / "ckpt" / "config.json").write_bytes(present)
    _profile(
        Path(env["A770B_PROFILES_FILE"]),
        [_file_row("ckpt/config.json", present), _file_row("ckpt/model.safetensors", missing)],
    )
    opener = _Opener([_api(), _file("/ckpt/model.safetensors", missing)])

    def disk_usage(_path):
        return _Usage(len(missing))

    code = model_transfer.fetch_profile("demo", yes=False, env=env, opener=opener, disk_usage=disk_usage)
    assert code == 2
    assert "are free" not in capsys.readouterr().out
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener, disk_usage=disk_usage) == 0
    assert (root / "ckpt" / "model.safetensors").read_bytes() == missing


def test_two_nfs_majors_of_one_source_are_one_object(tmp_path):
    work, store, env = _pair(tmp_path)
    left = work / "model.gguf"
    right = store / "model.gguf"
    table = (
        f"22 1 0:40 /export/models {work} rw - nfs nas:/vol rw\n"
        f"23 1 0:99 /export/models {store} rw - nfs nas:/vol rw\n"
    )
    with pytest.raises(TransferError, match=r"same file \(mountinfo\)"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert left.is_file() and right.is_file()


def test_symlinked_working_directory_uses_the_target_mount(tmp_path):
    real_work = tmp_path / "real-work"
    real_store = tmp_path / "real-store"
    data = tmp_path / "data"
    for path in (real_work, real_store, data, tmp_path / "home"):
        path.mkdir()
    (real_work / "model.gguf").write_bytes(b"same-bytes")
    (real_store / "model.gguf").write_bytes(b"same-bytes")
    link = tmp_path / "link-work"
    link.symlink_to(real_work, target_is_directory=True)
    env = {
        "A770B_MODELS": str(link),
        "A770B_MODEL_STORE": str(real_store),
        "A770B_DATA": str(data),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    table = (
        f"22 1 0:40 /export/models {real_work} rw - nfs nas:/vol rw\n"
        f"23 1 0:99 /export/models {real_store} rw - nfs nas:/vol rw\n"
    )
    with pytest.raises(TransferError, match="mountinfo"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert (real_work / "model.gguf").is_file()
    assert (link / "model.gguf").is_file()


def _live_strata(env, payload: dict):
    proc = subprocess.Popen(["sleep", "60"])
    started = strata_managed.process_identity(proc.pid)
    assert started
    state = Path(env["A770B_DATA"]) / "logs" / "strata-instance.json"
    state.parent.mkdir(exist_ok=True)
    body = {"server_pid": proc.pid, "server_start": started}
    body.update(payload)
    state.write_text(json.dumps(body), encoding="utf-8")
    return proc


def test_live_strata_reads_draft_assets_outside_the_config_path(tmp_path):
    work, _store, env = _pair(tmp_path)
    exe = tmp_path / "bin" / "engine"
    exe.parent.mkdir()
    exe.write_bytes(b"bin")
    cwd = tmp_path / "run"
    tok = tmp_path / "tokenizer"
    cwd.mkdir()
    tok.mkdir()
    snapshot = tmp_path / "outside" / "config.json"
    snapshot.parent.mkdir()
    config = tmp_path / "other" / "source.json"
    config.parent.mkdir()
    config.write_text("{}\n", encoding="utf-8")
    model = str(work / "model.gguf")
    snapshot.write_text(
        json.dumps(
            {
                "exe": str(exe),
                "cwd": str(cwd),
                "tokenizer": str(tok),
                "args": ["--draft-model", model],
                "draft_asset_sha256": {model: "ab" * 32},
            }
        ),
        encoding="utf-8",
    )
    proc = _live_strata(env, {"snapshot": str(snapshot), "config": str(config)})
    try:
        with pytest.raises(TransferError, match="Strata"):
            _out("model.gguf", env, yes=True)
        assert (work / "model.gguf").is_file()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_unreadable_strata_snapshot_refuses_every_swap_out(tmp_path):
    work, _store, env = _pair(tmp_path)
    snapshot = tmp_path / "outside" / "config.json"
    snapshot.parent.mkdir()
    snapshot.write_bytes(b"not-json")
    proc = _live_strata(env, {"snapshot": str(snapshot), "config": str(tmp_path / "other" / "source.json")})
    try:
        with pytest.raises(TransferError, match="snapshot"):
            _out("model.gguf", env, yes=True)
        assert (work / "model.gguf").is_file()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_swap_in_existing_directory_names_differences_and_copies_missing(tmp_path):
    work, store, env = _pair(tmp_path)
    folder = store / "ckpt"
    folder.mkdir()
    (folder / "config.json").write_bytes(b"cfg")
    (folder / "model.safetensors").write_bytes(b"ww")
    (folder / "new.bin").write_bytes(b"new")
    dest = work / "ckpt"
    dest.mkdir()
    (dest / "config.json").write_bytes(b"cfg")
    (dest / "model.safetensors").write_bytes(b"manual")
    with pytest.raises(TransferError, match="model.safetensors") as caught:
        model_transfer.swap_in("ckpt", env=env, mountinfo_text="")
    text = str(caught.value)
    assert "new.bin" in text
    assert (dest / "model.safetensors").read_bytes() == b"manual"
    assert (dest / "new.bin").read_bytes() == b"new"
    assert (dest / "config.json").read_bytes() == b"cfg"
    assert not list(work.glob(".part.*"))


def test_swap_in_requires_every_shard(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    (store / "model.gguf").unlink()
    (store / "weights-00001-of-00002.gguf").write_bytes(b"only-one")
    with pytest.raises(TransferError, match="00002"):
        model_transfer.swap_in("weights-00001-of-00002.gguf", env=env, mountinfo_text="")
    assert not (work / "weights-00001-of-00002.gguf").exists()
    assert (store / "weights-00001-of-00002.gguf").is_file()


def test_swap_in_free_space_counts_a_shard_already_present(tmp_path):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    (store / "model.gguf").unlink()
    first = b"aaaa"
    second = b"bbbb"
    (store / "weights-00001-of-00002.gguf").write_bytes(first)
    (store / "weights-00002-of-00002.gguf").write_bytes(second)
    (work / "weights-00002-of-00002.gguf").write_bytes(second)

    def disk_usage(_path):
        return _Usage(len(first))

    assert (
        model_transfer.swap_in(
            "weights-00001-of-00002.gguf", env=env, mountinfo_text="", disk_usage=disk_usage
        )
        == 0
    )
    assert (work / "weights-00001-of-00002.gguf").read_bytes() == first
    assert (work / "weights-00002-of-00002.gguf").read_bytes() == second


def test_failed_removal_reports_what_remains(tmp_path, monkeypatch):
    work, store, env = _pair(tmp_path)
    (work / "model.gguf").unlink()
    (store / "model.gguf").unlink()
    for folder in (work, store):
        ckpt = folder / "ckpt"
        ckpt.mkdir()
        (ckpt / "config.json").write_bytes(b"same-bytes")
        (ckpt / "a.bin").write_bytes(b"same-bytes")
        (ckpt / "b.bin").write_bytes(b"same-bytes")
    real_unlink = os.unlink

    def guarded(path, *, dir_fd=None):
        if str(path).endswith("b.bin"):
            raise OSError(errno.EPERM, "denied", path)
        real_unlink(path, dir_fd=dir_fd) if dir_fd is not None else real_unlink(path)

    monkeypatch.setattr(os, "unlink", guarded)
    with pytest.raises(TransferError, match="still present") as caught:
        _out("ckpt", env, yes=True)
    text = str(caught.value)
    assert "b.bin" in text
    assert "run swap out again" in text
    assert not (work / "ckpt" / "a.bin").exists()
    assert (work / "ckpt" / "b.bin").is_file()
    assert (store / "ckpt" / "b.bin").is_file()


def test_file_mount_does_not_block_a_sibling(tmp_path):
    work, _store, env = _pair(tmp_path)
    sibling = work / "other.gguf"
    sibling.write_bytes(b"nope")
    assert _out("model.gguf", env, yes=True, mounts=[str(sibling)]) == 0
    assert not (work / "model.gguf").exists()
    assert sibling.is_file()


def test_directory_mount_does_not_block_its_parent(tmp_path):
    work, _store, env = _pair(tmp_path)
    nested = work / "nested"
    nested.mkdir()
    (nested / "other.txt").write_text("x", encoding="utf-8")
    assert _out("model.gguf", env, yes=True, mounts=[str(nested)]) == 0
    assert not (work / "model.gguf").exists()
    assert nested.is_dir()


def test_unstatable_mount_refuses_swap_out(tmp_path):
    work, _store, env = _pair(tmp_path)
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    mount = blocked / "bound"
    mount.write_bytes(b"x")
    blocked.chmod(0)
    try:
        with pytest.raises(TransferError, match="cannot tell"):
            _out("model.gguf", env, yes=True, mounts=[str(mount)])
        assert (work / "model.gguf").is_file()
    finally:
        blocked.chmod(0o755)


def _nested_pair(tmp_path):
    """Working directory `A/models` and a store that can be a nested export of `A`."""
    pool = tmp_path / "A"
    work = pool / "models"
    store = tmp_path / "store"
    data = tmp_path / "data"
    for path in (work, store, data, tmp_path / "home"):
        path.mkdir(parents=True)
    (work / "model.gguf").write_bytes(b"same-bytes")
    (store / "model.gguf").write_bytes(b"same-bytes")
    env = {
        "A770B_MODELS": str(work),
        "A770B_MODEL_STORE": str(store),
        "A770B_DATA": str(data),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    return pool, work, store, env


def test_nested_nfs_exports_are_one_directory(tmp_path):
    pool, work, store, env = _nested_pair(tmp_path)
    table = (
        f"40 1 0:40 / {pool} rw - nfs nas:/pool rw\n"
        f"41 1 0:99 / {store} rw - nfs nas:/pool/models rw\n"
    )
    with pytest.raises(TransferError, match="mountinfo"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert (work / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_nfs_and_nfs4_of_one_export_are_one_directory(tmp_path):
    work, store, env = _pair(tmp_path)
    table = (
        f"22 1 0:40 / {work} rw - nfs nas:/vol rw\n"
        f"23 1 0:99 / {store} rw - nfs4 nas:/vol rw\n"
    )
    with pytest.raises(TransferError, match="mountinfo"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert (work / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_nested_nfs_export_matches_nfs4(tmp_path):
    pool, work, store, env = _nested_pair(tmp_path)
    table = (
        f"40 1 0:40 / {pool} rw - nfs nas:/pool rw\n"
        f"41 1 0:99 / {store} rw - nfs4 nas:/pool/models rw\n"
    )
    with pytest.raises(TransferError, match="mountinfo"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert (work / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_cifs_host_and_share_case_is_one_directory(tmp_path):
    work, store, env = _pair(tmp_path)
    table = (
        f"22 1 0:40 / {work} rw - cifs //NAS/Pool rw\n"
        f"23 1 0:99 / {store} rw - cifs //nas/pool rw\n"
    )
    with pytest.raises(TransferError, match="mountinfo"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert (work / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_nfs_export_path_case_is_not_folded(tmp_path):
    work, store, env = _pair(tmp_path)
    table = (
        f"22 1 0:40 / {work} rw - nfs nas:/Pool rw\n"
        f"23 1 0:99 / {store} rw - nfs nas:/pool rw\n"
    )
    assert _out("model.gguf", env, yes=True, mountinfo_text=table) == 0
    assert not (work / "model.gguf").exists()
    assert (store / "model.gguf").is_file()


def test_cifs_path_under_the_share_is_one_directory(tmp_path):
    work, store, env = _pair(tmp_path)
    table = (
        f"22 1 0:40 / {work} rw - cifs //nas/Share/Models rw\n"
        f"23 1 0:99 / {store} rw - cifs //nas/share/models rw\n"
    )
    with pytest.raises(TransferError, match="mountinfo"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert (work / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_cifs_path_under_the_mount_is_folded(tmp_path):
    work, store, env = _pair(tmp_path)
    table = (
        f"22 1 0:40 /Models {work} rw - cifs //nas/share rw\n"
        f"23 1 0:99 /models {store} rw - smb3 //NAS/Share rw\n"
    )
    with pytest.raises(TransferError, match="mountinfo"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert (work / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_nested_cifs_and_smb3_exports_are_one_directory(tmp_path):
    pool, work, store, env = _nested_pair(tmp_path)
    table = (
        f"40 1 0:40 / {pool} rw - cifs //nas/pool rw\n"
        f"41 1 0:99 / {store} rw - smb3 //nas/pool/models rw\n"
    )
    with pytest.raises(TransferError, match="mountinfo"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert (work / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_unparsed_nfs_source_refuses_and_names_findmnt(tmp_path):
    work, store, env = _pair(tmp_path)
    table = (
        f"22 1 0:40 / {work} rw - nfs nas-no-export rw\n"
        f"23 1 0:99 / {store} rw - nfs nas:/vol rw\n"
    )
    with pytest.raises(TransferError, match="findmnt"):
        _out("model.gguf", env, yes=True, mountinfo_text=table)
    assert (work / "model.gguf").is_file()
    assert (store / "model.gguf").is_file()


def test_live_strata_watches_an_absolute_model_outside_cwd(tmp_path):
    work, _store, env = _pair(tmp_path)
    cwd = tmp_path / "run"
    cwd.mkdir()
    snapshot = tmp_path / "snap.json"
    model = str(work / "model.gguf")
    assert os.path.commonpath([str(cwd), model]) != str(cwd)
    snapshot.write_text(
        json.dumps({"cwd": str(cwd), "args": [f"--model={model}"]}),
        encoding="utf-8",
    )
    proc = _live_strata(env, {"snapshot": str(snapshot)})
    try:
        with pytest.raises(TransferError, match="Strata"):
            _out("model.gguf", env, yes=True)
        assert (work / "model.gguf").is_file()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_live_strata_watches_a_separate_native_argument(tmp_path):
    work, _store, env = _pair(tmp_path)
    cwd = tmp_path / "run"
    cwd.mkdir()
    snapshot = tmp_path / "snap.json"
    model = str(work / "model.gguf")
    snapshot.write_text(
        json.dumps({"cwd": str(cwd), "args": ["--native", model]}),
        encoding="utf-8",
    )
    proc = _live_strata(env, {"snapshot": str(snapshot)})
    try:
        with pytest.raises(TransferError, match="Strata"):
            _out("model.gguf", env, yes=True)
        assert (work / "model.gguf").is_file()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_missing_strata_snapshot_names_the_path(tmp_path):
    work, _store, env = _pair(tmp_path)
    missing = tmp_path / "outside" / "gone.json"
    proc = _live_strata(env, {"snapshot": str(missing)})
    try:
        with pytest.raises(TransferError, match="is missing") as caught:
            _out("model.gguf", env, yes=True)
        assert str(missing) in str(caught.value)
        assert (work / "model.gguf").is_file()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_missing_strata_config_names_the_path(tmp_path):
    work, _store, env = _pair(tmp_path)
    snapshot = tmp_path / "snap.json"
    cwd = tmp_path / "run"
    cwd.mkdir()
    snapshot.write_text(json.dumps({"cwd": str(cwd), "args": []}), encoding="utf-8")
    missing = tmp_path / "outside" / "config.json"
    proc = _live_strata(env, {"snapshot": str(snapshot), "config": str(missing)})
    try:
        with pytest.raises(TransferError, match="is missing") as caught:
            _out("model.gguf", env, yes=True)
        assert str(missing) in str(caught.value)
        assert "config" in str(caught.value)
        assert (work / "model.gguf").is_file()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def _dir_profile(env, config: bytes, weights: bytes) -> None:
    _profile(
        Path(env["A770B_PROFILES_FILE"]),
        [_file_row("ckpt/config.json", config), _file_row("ckpt/model.safetensors", weights)],
    )


def test_fetch_does_not_publish_a_stale_part_file(tmp_path):
    config = b"cfg-body"
    weights = b"ww-body"
    env = _env(tmp_path)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    part = root / ".part.ckpt"
    part.mkdir()
    (part / "evil.bin").write_bytes(b"unverified")
    outside = tmp_path / "outside-secret"
    outside.write_bytes(b"secret")
    (part / "linked.bin").symlink_to(outside)
    _dir_profile(env, config, weights)
    opener = _Opener([_api(), _file("/ckpt/config.json", config), _file("/ckpt/model.safetensors", weights)])
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    published = root / "ckpt"
    assert (published / "config.json").read_bytes() == config
    assert (published / "model.safetensors").read_bytes() == weights
    assert not (published / "evil.bin").exists()
    assert not (published / "linked.bin").exists()
    assert outside.read_bytes() == b"secret"
    assert not list(root.glob(".part.*"))


def test_swap_in_does_not_publish_a_stale_part_file(tmp_path):
    work, store, env = _pair(tmp_path)
    folder = store / "ckpt"
    folder.mkdir()
    (folder / "config.json").write_bytes(b"cfg")
    (folder / "model.safetensors").write_bytes(b"ww")
    part = work / ".part.ckpt"
    part.mkdir()
    (part / "evil.bin").write_bytes(b"unverified")
    outside = tmp_path / "outside-secret"
    outside.write_bytes(b"secret")
    (part / "linked.bin").symlink_to(outside, target_is_directory=False)
    kept = tmp_path / "kept-dir"
    kept.mkdir()
    (kept / "keep.txt").write_bytes(b"keep")
    (work / ".part.elsewhere").symlink_to(kept, target_is_directory=True)
    assert model_transfer.swap_in("ckpt", env=env, mountinfo_text="") == 0
    published = work / "ckpt"
    assert (published / "config.json").read_bytes() == b"cfg"
    assert (published / "model.safetensors").read_bytes() == b"ww"
    assert not (published / "evil.bin").exists()
    assert not (published / "linked.bin").exists()
    assert outside.read_bytes() == b"secret"
    assert (kept / "keep.txt").read_bytes() == b"keep"
    assert not (work / ".part.ckpt").exists()
    assert (work / ".part.elsewhere").is_symlink()


def test_fetch_refuses_a_file_that_is_not_in_the_manifest(tmp_path, monkeypatch):
    config = b"cfg-body"
    weights = b"ww-body"
    env = _env(tmp_path)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    _dir_profile(env, config, weights)
    opener = _Opener([_api(), _file("/ckpt/config.json", config), _file("/ckpt/model.safetensors", weights)])
    real = model_transfer._download_file

    def plant(row, root_dir, temp, opener_arg, token, on_write):
        real(row, root_dir, temp, opener_arg, token, on_write)
        Path(temp).parent.joinpath("evil.bin").write_bytes(b"unverified")

    monkeypatch.setattr(model_transfer, "_download_file", plant)
    with pytest.raises(TransferError, match="not in the manifest"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    assert not (root / "ckpt").exists()
    assert not (root / "ckpt" / "evil.bin").exists()


def test_fetch_partial_refuses_a_file_that_is_not_in_the_manifest(tmp_path, monkeypatch):
    config = b"cfg-body"
    weights = b"ww-body"
    env = _env(tmp_path)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    (root / "ckpt").mkdir()
    (root / "ckpt" / "config.json").write_bytes(config)
    _dir_profile(env, config, weights)
    opener = _Opener([_api(), _file("/ckpt/model.safetensors", weights)])
    real = model_transfer._download_file

    def plant(row, root_dir, temp, opener_arg, token, on_write):
        real(row, root_dir, temp, opener_arg, token, on_write)
        Path(temp).parent.joinpath("evil.bin").write_bytes(b"unverified")

    monkeypatch.setattr(model_transfer, "_download_file", plant)
    with pytest.raises(TransferError, match="not in the manifest"):
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    assert not (root / "ckpt" / "evil.bin").exists()
    assert not (root / "ckpt" / "model.safetensors").exists()
    assert (root / "ckpt" / "config.json").read_bytes() == config


def test_swap_in_partial_refuses_a_file_that_is_not_in_the_manifest(tmp_path, monkeypatch):
    work, store, env = _pair(tmp_path)
    folder = store / "ckpt"
    folder.mkdir()
    (folder / "config.json").write_bytes(b"cfg")
    (folder / "model.safetensors").write_bytes(b"ww")
    dest = work / "ckpt"
    dest.mkdir()
    (dest / "config.json").write_bytes(b"cfg")
    real = model_transfer._copy_verified

    def plant(src, target, on_write, root):
        real(src, target, on_write, root)
        Path(target).parent.joinpath("evil.bin").write_bytes(b"unverified")

    monkeypatch.setattr(model_transfer, "_copy_verified", plant)
    with pytest.raises(TransferError, match="not in the manifest"):
        model_transfer.swap_in("ckpt", env=env, mountinfo_text="")
    assert not (dest / "evil.bin").exists()
    assert not (dest / "model.safetensors").exists()
    assert (dest / "config.json").read_bytes() == b"cfg"


def test_fetch_refuses_to_complete_a_symlinked_layout(tmp_path):
    config = b"cfg-body"
    weights = b"ww-body"
    env = _env(tmp_path)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    layout = root / "real-ckpt"
    layout.mkdir()
    (layout / "config.json").write_bytes(config)
    (root / "ckpt").symlink_to(layout, target_is_directory=True)
    _dir_profile(env, config, weights)
    opener = _Opener([_api(), _file("/ckpt/model.safetensors", weights)])
    with pytest.raises(TransferError, match="symlink") as caught:
        model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener)
    text = str(caught.value)
    assert "Remove that link" in text
    assert "fetch again" in text
    assert not (layout / "model.safetensors").exists()
    assert (root / "ckpt").is_symlink()


def _hash_calls(monkeypatch):
    calls = []
    real = model_transfer.engine_evidence._sha256_file

    def counting(path):
        calls.append(os.path.abspath(path))
        return real(path)

    monkeypatch.setattr(model_transfer.engine_evidence, "_sha256_file", counting)
    return calls


def test_swap_in_hashes_an_existing_destination_once(tmp_path, monkeypatch):
    work, _store, env = _pair(tmp_path)
    calls = _hash_calls(monkeypatch)
    assert model_transfer.swap_in("model.gguf", env=env, mountinfo_text="") == 0
    dest = os.path.abspath(work / "model.gguf")
    assert calls.count(dest) == 1


def test_fetch_hashes_an_existing_destination_once(tmp_path, monkeypatch):
    body = b"weights"
    env = _env(tmp_path)
    root = Path(env["A770B_DOWNLOAD_DIR"])
    (root / "model.gguf").write_bytes(body)
    _profile(Path(env["A770B_PROFILES_FILE"]), [_file_row("model.gguf", body)])
    opener = _Opener([_api(), _file("/model.gguf", body)])
    calls = _hash_calls(monkeypatch)
    assert model_transfer.fetch_profile("demo", yes=True, env=env, opener=opener) == 0
    dest = os.path.abspath(root / "model.gguf")
    assert calls.count(dest) == 1
