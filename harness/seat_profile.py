#!/usr/bin/env python3
"""Read and write the seat-profile file without following a symlink.

The file is one profile name. A symlink is replaced or removed as a directory
entry, so the write never lands on the symlink's target.
"""

import os
import re
import stat
import sys

TOKEN = re.compile(r"^[a-z][a-z0-9-]*$")


def config_dir():
    """The a770-builder config directory. A relative XDG_CONFIG_HOME is ignored."""
    home = os.environ.get("HOME") or ""
    raw = os.environ.get("XDG_CONFIG_HOME") or ""
    base = raw if raw.startswith("/") else os.path.join(home, ".config")
    return os.path.join(base, "a770-builder")


def seat_path():
    return os.path.join(config_dir(), "seat-profile")


def read_lock():
    """One stdout line: MISSING, OK <name>, or ERROR <reason>. Always exit 0."""
    path = seat_path()
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "MISSING"
    if stat.S_ISLNK(info.st_mode):
        return "ERROR seat-profile is a symlink"
    if not stat.S_ISREG(info.st_mode):
        return "ERROR seat-profile is not a regular file"
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError:
        return "ERROR seat-profile could not be read"
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        text = handle.read()
    if text.endswith("\n"):
        text = text[:-1]
    if not TOKEN.fullmatch(text):
        return "ERROR seat-profile must be one profile name"
    return "OK " + text


def _replace(path, body):
    """Write body to a new file in the same directory, then rename it over path."""
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = os.path.join(directory, ".seat-profile.%s.tmp" % os.getpid())
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, flags, 0o600)
    try:
        os.write(fd, body)
        os.fsync(fd)
    finally:
        os.close(fd)
    # rename replaces a symlink entry. It does not open or write the target.
    os.replace(tmp, path)


def write_lock(name):
    if not TOKEN.fullmatch(name):
        raise SystemExit("refusing to write a profile name that is not a single token")
    try:
        _replace(seat_path(), (name + "\n").encode("utf-8"))
    except OSError as exc:
        raise SystemExit("could not write the seat lock (%s)" % exc.errno)


def clear_lock():
    """Remove the seat-profile entry. A symlink is removed; its target is not."""
    try:
        os.unlink(seat_path())
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SystemExit("could not clear the seat lock (%s)" % exc.errno)


def main(argv):
    if len(argv) == 1 and argv[0] == "read":
        print(read_lock())
        return 0
    if len(argv) == 2 and argv[0] == "write":
        write_lock(argv[1])
        return 0
    if len(argv) == 1 and argv[0] == "clear":
        clear_lock()
        return 0
    print("usage: seat_profile.py read | write <profile> | clear", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
