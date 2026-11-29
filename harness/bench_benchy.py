#!/usr/bin/env python3
"""bench_benchy.py — llama-benchy without its fixed limit on a request.

llama-benchy opens its HTTP session with a one-hour total timeout and has no option for it. This runs
its own entry point with that session's limit taken from A770B_BENCH_HTTP_MAX_TIME (seconds); unset or
0 is no limit. bench_http.sh runs it inside llama-benchy's environment, with llama-benchy's arguments.
It refuses to run when llama-benchy no longer builds its one timeout where the replacement reaches it.
A770B_BENCH_KEY_FILE names the server's key file: --api-key is added to sys.argv here, not to the command line.
"""
import os
import re
import sys
from pathlib import Path

import aiohttp
from llama_benchy import __main__ as benchy
from llama_benchy import runner


def refuse_unless_replaceable():
    """The replacement covers one `aiohttp.ClientTimeout(` in runner.py. Anything else would keep a limit."""
    package = Path(runner.__file__).parent
    uses = [(path.relative_to(package).as_posix(), found)
            for path in sorted(package.rglob("*.py"))
            for found in re.findall(r"[\w.]*ClientTimeout\(", path.read_text(encoding="utf-8"))]
    if getattr(runner, "aiohttp", None) is not aiohttp or uses != [("runner.py", "aiohttp.ClientTimeout(")]:
        sys.exit(f"⛔ bench_benchy.py: llama-benchy changed how it sets its request timeout ({uses}); "
                 "its limit cannot be lifted, so nothing was run")


class _Aiohttp:
    """aiohttp as llama-benchy's runner sees it, with the session limit replaced."""

    def __getattr__(self, name):
        return getattr(aiohttp, name)

    @staticmethod
    def ClientTimeout(**_fixed):
        return aiohttp.ClientTimeout(total=LIMIT)


raw = os.environ.get("A770B_BENCH_HTTP_MAX_TIME") or "0"
if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", raw):
    sys.exit(f"⛔ A770B_BENCH_HTTP_MAX_TIME must be a number (got {raw!r}); leave it unset for no limit")
LIMIT = float(raw) or None
refuse_unless_replaceable()
runner.aiohttp = _Aiohttp()
key_file = os.environ.get("A770B_BENCH_KEY_FILE")
if key_file:
    with open(key_file, encoding="utf-8") as handle:
        sys.argv += ["--api-key", handle.readline().strip()]
benchy.main()
