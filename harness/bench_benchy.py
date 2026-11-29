#!/usr/bin/env python3
"""bench_benchy.py — llama-benchy without its fixed limit on a request.

llama-benchy opens its HTTP session with a one-hour total timeout and has no option for it. This runs
its own entry point with that session's limit taken from A770B_BENCH_HTTP_MAX_TIME (seconds); unset or
0 is no limit. bench_http.sh runs it inside llama-benchy's environment, with llama-benchy's arguments.
"""
import os

import aiohttp
from llama_benchy import __main__ as benchy
from llama_benchy import runner


class _Aiohttp:
    """aiohttp as llama-benchy's runner sees it, with the session limit replaced."""

    def __getattr__(self, name):
        return getattr(aiohttp, name)

    @staticmethod
    def ClientTimeout(**_fixed):
        return aiohttp.ClientTimeout(total=float(os.environ.get("A770B_BENCH_HTTP_MAX_TIME") or 0) or None)


runner.aiohttp = _Aiohttp()
benchy.main()
