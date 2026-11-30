#!/usr/bin/env python3
"""sglang_key_check.py — is the SGLang server that is answering actually closed to a caller without the key?

  sglang_key_check.py <host> <port> <key-file>

The harness does not build SGLang, so it asks the running server instead of trusting that the build honours
--api-key. Exit 0: it does. Exit 1: it does not, or that could not be established; one line says what was seen.
The key is read from the file and never printed or put on a command line.
"""

import json
import os
import sys
import urllib.error
import urllib.request

WAIT_S = 30.0
REFUSED = (401, 403)


def call(base, path, body=None, token=None):
    """(status, body). Status 0 is no HTTP answer."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data=data, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=WAIT_S) as response:
            return response.status, response.read(1 << 20)
    except urllib.error.HTTPError as error:
        return error.code, error.read(1 << 20)
    except (OSError, ValueError):
        return 0, b""


def on_a_command_line(key, proc="/proc"):
    """The pid of a process whose command line, which any user can read, carries the key; else None."""
    for entry in os.listdir(proc):
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(proc, entry, "cmdline"), "rb") as handle:
                if key in handle.read():
                    return int(entry)
        except OSError:
            continue
    return None


def verdict(host, port, key, proc="/proc"):
    """None when the server is closed, else what was seen."""
    base = f"http://{host}:{port}"
    chat = {"model": "local-builder", "messages": [{"role": "user", "content": "x"}], "max_tokens": 1}
    for token, who in ((None, "without a key"), ("not-" + "the-key", "with a wrong key")):
        status, _ = call(base, "/v1/chat/completions", chat, token)
        if status not in REFUSED:
            return f"POST /v1/chat/completions {who} answered {status}, not 401"
    status, _ = call(base, "/generate", {"text": "x", "sampling_params": {"max_new_tokens": 1}})
    if status not in (*REFUSED, 404, 405):
        return f"POST /generate without a key answered {status}"
    for path in ("/server_info", "/get_server_info"):
        _, body = call(base, path)
        if key.encode() in body:
            return f"GET {path} hands the key to a caller who has none"
    status, _ = call(base, "/v1/models", token=key)
    if status != 200:
        return f"GET /v1/models with the key answered {status}"
    pid = on_a_command_line(key.encode(), proc)
    if pid is not None:
        return f"the key is on the command line of process {pid}"
    return None


def main(argv):
    if len(argv) != 3:
        sys.stderr.write("usage: sglang_key_check.py <host> <port> <key-file>\n")
        return 1
    host, port, key_file = argv
    try:
        with open(key_file, encoding="ascii") as handle:
            key = handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        key = ""
    if not key:
        print("the key file cannot be read")
        return 1
    seen = verdict(host, port, key)
    if seen:
        print(seen)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
