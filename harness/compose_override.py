#!/usr/bin/env python3
"""compose_override.py — write the runtime compose override that carries one profile's llama-server argv.

The tracked compose file is the ENVELOPE only (image, devices, groups, mounts, port, entrypoint); it never bakes a
model or a context, because a model written into YAML would be a second registry beside config/registry/.
harness/serve_compose.sh builds the argv from the registry (the same fields the host server reads) and this helper
writes it into a small override file that is merged over the envelope with a second `-f`.

The output is JSON, which is valid YAML, so there is no YAML emitter and no quoting bug: an `extra` word such as
--chat-template-kwargs '{"reasoning_effort":"low"}' round-trips exactly, where a hand-built YAML list would have to
re-quote it. The file lives under $A770B_DATA/logs and is gitignored by its location, not by the repository.

Usage:
  compose_override.py --out FILE -- <argv...>
"""

import argparse
import hashlib
import json
import sys


def argv_signature(entrypoint, argv):
    """sha256 hex of the entrypoint string, then each argv word, joined by NUL.

    An empty entrypoint is an empty first field. It is not omitted.
    """
    fields = ["" if entrypoint is None else str(entrypoint)]
    fields.extend(str(word) for word in argv)
    return hashlib.sha256(b"\0".join(field.encode() for field in fields)).hexdigest()


def _escape(word):
    """Compose interpolates $ in a compose file and reads $$ as one literal $."""
    return str(word).replace("$", "$$")


def _unescape(word):
    """The word Compose passes on. A lone $ would be interpolated, so such a file is refused."""
    word = str(word)
    if "$" in word.replace("$$", ""):
        raise ValueError("services.llama holds an unescaped $")
    return word.replace("$$", "$")


def llama_service_signature(service):
    """The argv signature of one override services.llama object, over the words the container receives.

    A missing entrypoint is empty. command is the argv word list.
    """
    if not isinstance(service, dict):
        raise ValueError("services.llama is not an object")
    entrypoint = service.get("entrypoint", None)
    if entrypoint is None:
        entrypoint_s = ""
    elif isinstance(entrypoint, list):
        entrypoint_s = " ".join(_unescape(part) for part in entrypoint)
    elif isinstance(entrypoint, str):
        entrypoint_s = _unescape(entrypoint)
    else:
        raise ValueError("services.llama.entrypoint is not a string or a list")
    command = service.get("command")
    if not isinstance(command, list):
        raise ValueError("services.llama.command is not a list")
    return argv_signature(entrypoint_s, [_unescape(word) for word in command])


def override(argv, entrypoint=None, pull_policy=None, labels=None):
    """The compose override document for an argv list. Every word and label value arrives literally."""
    svc = {}
    if entrypoint:
        ep = list(entrypoint) if isinstance(entrypoint, (list, tuple)) else entrypoint.split()
        if ep:
            svc["entrypoint"] = [_escape(part) for part in ep]
    if pull_policy:
        svc["pull_policy"] = pull_policy
    if labels:
        svc["labels"] = {key: _escape(value) for key, value in labels.items()}
    svc["command"] = [_escape(word) for word in argv]
    return {"services": {"llama": svc}}


def main(argv):
    parser = argparse.ArgumentParser(prog="compose_override.py")
    parser.add_argument("--out", required=True, help="the override file to write")
    parser.add_argument("--entrypoint", default=None, help="the container entrypoint")
    parser.add_argument("--pull-policy", default=None, help="compose service pull_policy (e.g. never)")
    parser.add_argument("--label", action="append", default=[], help="container label KEY=VALUE")
    parser.add_argument("argv", nargs=argparse.REMAINDER, help="the llama-server argv, after --")
    args = parser.parse_args(argv[1:])
    words = args.argv
    if words and words[0] == "--":
        words = words[1:]
    if not words:
        print("compose_override.py: refusing an empty argv", file=sys.stderr)
        return 2
    labels = {}
    for item in args.label:
        if "=" not in item:
            print(f"compose_override.py: invalid --label {item!r} (expected KEY=VALUE)", file=sys.stderr)
            return 2
        k, v = item.split("=", 1)
        if not k:
            print(f"compose_override.py: empty label key in {item!r}", file=sys.stderr)
            return 2
        labels[k] = v
    ep = args.entrypoint.split() if (args.entrypoint and args.entrypoint.strip()) else None
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(override(words, entrypoint=ep, pull_policy=args.pull_policy, labels=labels or None), fh, indent=2)
        fh.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
