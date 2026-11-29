#!/usr/bin/env python3
"""sglang_launch.py — start SGLang inside its container with the server key, off every command line.

  python3 sglang_launch.py -m sglang.launch_server <flags…>

The key is the first line of /run/a770b/api.key, the read-only mount of the operator's key file. A container's
command line is readable by every user of the host, so --api-key is added to sys.argv inside the interpreter, which
leaves /proc/<pid>/cmdline as it was. SGLang may print its arguments, so this process stays in front of the server:
the server is its child, and both output streams are copied through with the key replaced.

A770B_SGLANG_KEY_FILE names another key file, for the tests.
"""

import os
import re
import runpy
import selectors
import signal
import subprocess
import sys
import time

MODULE = "sglang.launch_server"
KEY_FILE = "/run/a770b/api.key"
HIDDEN = b"[api key redacted]"
# After the server has exited, a process it left behind may still hold the pipes. The container must still end.
DRAIN_QUIET_S = 2.0
DRAIN_MOST_S = 10.0
LINE_MOST = 1 << 16


def fail(message):
    sys.stderr.write(f"⛔ sglang_launch: {message}\n")
    sys.exit(2)


def read_key():
    path = os.environ.get("A770B_SGLANG_KEY_FILE") or KEY_FILE
    try:
        with open(path, encoding="ascii") as handle:
            key = handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        fail(f"cannot read the key file {path}; SGLang is not started without a key")
    # Redaction matches the exact bytes, so the key has no character a log would escape, and is long enough that
    # replacing it does not eat ordinary words.
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,}", key):
        fail(f"the first line of {path} is not a key of 8 or more plain characters; SGLang is not started")
    return key


def names_a_key_flag(word):
    """A key flag of SGLang's, or any shortening of one: argparse takes an unambiguous prefix for the whole flag."""
    name = word.split("=", 1)[0]
    if name.startswith(("--api-", "--admin-api-")):
        return True
    return len(name) > 2 and any(flag.startswith(name) for flag in ("--api-key", "--admin-api-key"))


def check_args(argv):
    if argv[:2] != ["-m", MODULE]:
        fail(f"expected -m {MODULE}")
    if any(names_a_key_flag(word) for word in argv):
        fail("the harness owns the API key; remove the key flag from the profile or the extra flags")


def serve(argv):
    """The server itself, in this interpreter."""
    key = read_key()
    sys.argv = [argv[1], *argv[2:], "--api-key", key]
    sys.path[0] = os.getcwd()  # what `python3 -m` puts there
    runpy.run_module(argv[1], run_name="__main__", alter_sys=True)


def write_all(fd, data):
    view = memoryview(data)
    while view:
        try:
            view = view[os.write(fd, view):]
        except OSError:
            return


class Stream:
    """One output stream. A key split between two reads is still whole when it is replaced."""

    def __init__(self, source, target, key):
        self.source, self.target, self.key = source, target, key
        self.held = b""

    def feed(self, data):
        self.held += data
        cut = max(self.held.rfind(b"\n"), self.held.rfind(b"\r")) + 1
        if cut:
            write_all(self.target, self.held[:cut].replace(self.key, HIDDEN))
            self.held = self.held[cut:]
        elif len(self.held) > LINE_MOST:
            clean = self.held.replace(self.key, HIDDEN)
            keep = len(self.key) - 1
            write_all(self.target, clean[:-keep])
            self.held = clean[-keep:]

    def close(self):
        write_all(self.target, self.held.replace(self.key, HIDDEN))
        self.held = b""


def supervise(argv):
    """Run the server as a child and copy its output with the key replaced. Returns the server's status."""
    key = read_key().encode("ascii")
    child = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--child", *argv],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env={**os.environ, "PYTHONUNBUFFERED": "1"})
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT, signal.SIGUSR1, signal.SIGUSR2):
        signal.signal(number, lambda got, _frame: child.send_signal(got))
    selector = selectors.DefaultSelector()
    for pipe, target in ((child.stdout, 1), (child.stderr, 2)):
        selector.register(pipe.fileno(), selectors.EVENT_READ, Stream(pipe.fileno(), target, key))
    exited = quiet = None
    while selector.get_map():
        ready = selector.select(0.2)
        for event, _mask in ready:
            data = os.read(event.fd, 65536)
            if data:
                event.data.feed(data)
            else:
                event.data.close()
                selector.unregister(event.fd)
        if child.poll() is None:
            continue
        now = time.monotonic()
        exited = exited or now
        quiet = None if ready else (quiet or now)
        if now - exited > DRAIN_MOST_S or (quiet and now - quiet > DRAIN_QUIET_S):
            break
    for event in list(selector.get_map().values()):
        event.data.close()
    status = child.wait()
    return 128 - status if status < 0 else status


def main(argv):
    if argv[:1] == ["--child"]:
        check_args(argv[1:])
        serve(argv[1:])
        return 0
    check_args(argv)
    return supervise(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
