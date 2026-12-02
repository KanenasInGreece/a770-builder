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
  compose_override.py --resolve-json [--backend NAME] [--image-options JSON] [--user-set-vars LIST]
  compose_override.py --signature [--entrypoint EP] [--backend NAME] [--image-options JSON] -- <argv...>
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

IMAGE_OPTION_ENV_ALLOWLIST = frozenset({"GGML_VK_DISABLE_COOPMAT"})
IMAGE_OPTIONS_KEYS = frozenset({"env", "unset"})
BACKEND_ENV_DEFAULTS = {"vulkan": {"GGML_VK_DISABLE_COOPMAT": "1"}}


def _has_shell_unsafe_chars(text: str) -> bool:
    """Return True when text contains a NUL byte or an unpaired surrogate code point."""
    return any(c == "\0" or "\ud800" <= c <= "\udfff" for c in text)


def _loads_no_dup(raw: str) -> object:
    """Parse JSON while rejecting duplicate object keys."""

    def _pairs_hook(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate JSON key {k!r}")
            out[k] = v
        return out

    return json.loads(raw, object_pairs_hook=_pairs_hook)


def image_options_errors(opts: object) -> list[str]:
    """Validate an image_options dict and return exact error strings, empty if valid."""
    errors: list[str] = []
    if not isinstance(opts, dict):
        return ["image_options must be an object"]
    for kk in opts.keys():
        if kk not in IMAGE_OPTIONS_KEYS:
            errors.append(f"image_options: unknown key {kk}")
    env_val = opts.get("env")
    unset_val = opts.get("unset")
    has_env = False
    has_unset = False
    if "env" in opts:
        if not isinstance(env_val, dict):
            errors.append("image_options.env must be an object")
        else:
            has_env = len(env_val) > 0
            for ek, ev in env_val.items():
                if not isinstance(ek, str) or ek not in IMAGE_OPTION_ENV_ALLOWLIST:
                    errors.append(f"image_options.env key {ek!r} is not allowlisted")
                if not isinstance(ev, str) or _has_shell_unsafe_chars(ev):
                    errors.append(
                        f"image_options.env[{ek!r}] must be a string without NUL or surrogate characters"
                    )
    if "unset" in opts:
        if not isinstance(unset_val, list):
            errors.append("image_options.unset must be a list")
        else:
            has_unset = len(unset_val) > 0
            seen_unset: set[str] = set()
            for item in unset_val:
                if not isinstance(item, str) or item not in IMAGE_OPTION_ENV_ALLOWLIST:
                    errors.append(f"image_options.unset key {item!r} is not allowlisted")
                elif item in seen_unset:
                    errors.append(f"image_options.unset contains duplicate key {item!r}")
                else:
                    seen_unset.add(item)
    if isinstance(env_val, dict) and isinstance(unset_val, list):
        env_keys = {k for k in env_val if isinstance(k, str)}
        unset_keys = {k for k in unset_val if isinstance(k, str)}
        for key in sorted(env_keys & unset_keys):
            errors.append(f"image_options: key {key!r} cannot appear in both env and unset")
    if not has_env and not has_unset:
        errors.append("image_options must include a non-empty env or unset")
    return errors


def parse_image_options(raw) -> tuple[dict[str, str], list[str]]:
    """Parse and validate allow-listed image_options into (env_map, unset_list)."""
    if raw is None or raw == "":
        return {}, []
    if isinstance(raw, str):
        try:
            obj = _loads_no_dup(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid image_options JSON: {exc}") from exc
    elif isinstance(raw, dict):
        obj = raw
    else:
        raise ValueError("image_options must be a JSON string or object")

    errs = image_options_errors(obj)
    if errs:
        raise ValueError(errs[0])

    env_map = dict(sorted((obj.get("env") or {}).items()))
    unset_list = list(obj.get("unset") or [])
    return env_map, unset_list


def parse_user_set_vars(raw) -> set[str]:
    """Split A770B_USER_SET_VARS on whitespace, commas, or colons, retaining allow-listed keys."""
    if raw is None:
        return set()
    if isinstance(raw, str):
        tokens = re.split(r"[\s,:]+", raw.strip())
    elif isinstance(raw, (set, frozenset, list, tuple)):
        tokens = []
        for item in raw:
            if not isinstance(item, str):
                raise ValueError("user_set_vars entries must be strings")
            tokens.extend(re.split(r"[\s,:]+", item.strip()))
    else:
        raise ValueError("user_set_vars must be a string or sequence of strings")
    return {tok for tok in tokens if tok in IMAGE_OPTION_ENV_ALLOWLIST}


def resolve_image_options(
    image_options=None,
    *,
    backend: str = "",
    user_set_vars=None,
    environ=None,
) -> tuple[dict[str, str], list[str]]:
    """Resolve effective container env and unset keys using explicit user > row > backend default.

    Explicit user overrides apply only to keys relevant to this backend's defaults or present
    in the row's image_options so Vulkan-only defaults never leak into other backends.
    """
    env_src = os.environ if environ is None else environ
    defaults = BACKEND_ENV_DEFAULTS.get(backend or "", {})
    effective_env = dict(defaults)
    unset_set: set[str] = set()

    row_env, row_unset = parse_image_options(image_options)
    for key, val in row_env.items():
        effective_env[key] = val
        unset_set.discard(key)
    for key in row_unset:
        effective_env.pop(key, None)
        unset_set.add(key)

    relevant = set(defaults) | set(row_env) | set(row_unset)
    for key in parse_user_set_vars(user_set_vars) & relevant:
        val = env_src.get(key)
        if isinstance(val, str) and val != "":
            if _has_shell_unsafe_chars(val):
                raise ValueError(f"user env {key!r} holds NUL or surrogate characters")
            effective_env[key] = val
            unset_set.discard(key)

    return dict(sorted(effective_env.items())), sorted(unset_set)


def wrap_entrypoint(entrypoint, unset_vars) -> list[str]:
    """Normalize entrypoint and prepend `env -u KEY` when unset_vars is non-empty."""
    if entrypoint is None or entrypoint == "":
        ep_list: list[str] = []
    elif isinstance(entrypoint, (list, tuple)):
        ep_list = []
        for part in entrypoint:
            if not isinstance(part, str) or not part or _has_shell_unsafe_chars(part):
                raise ValueError("entrypoint entries must be non-empty safe strings")
            ep_list.append(part)
    elif isinstance(entrypoint, str):
        if _has_shell_unsafe_chars(entrypoint):
            raise ValueError("entrypoint holds NUL or surrogate characters")
        ep_list = entrypoint.split()
    else:
        raise ValueError("entrypoint must be a string or list of strings")

    unset_list = list(unset_vars or [])
    if not unset_list:
        return ep_list

    seen: set[str] = set()
    clean_unset: list[str] = []
    for key in unset_list:
        if not isinstance(key, str) or key not in IMAGE_OPTION_ENV_ALLOWLIST:
            raise ValueError(f"unset key {key!r} is not allowlisted")
        if key in seen:
            raise ValueError(f"duplicate unset key {key!r}")
        seen.add(key)
        clean_unset.append(key)

    if not ep_list:
        raise ValueError("cannot apply image_options.unset without an explicit entrypoint")

    wrapped = ["env"]
    for key in clean_unset:
        wrapped.extend(["-u", key])
    wrapped.extend(ep_list)
    return wrapped


def argv_signature(entrypoint, argv, environment=None) -> str:
    """Compute SHA-256 hex digest of canonical JSON over entrypoint, argv, and environment."""
    if entrypoint is None:
        ep_s = ""
    elif isinstance(entrypoint, (list, tuple)):
        ep_s = " ".join(str(part) for part in entrypoint)
    else:
        ep_s = str(entrypoint)
    payload = json.dumps(
        {
            "entrypoint": ep_s,
            "argv": [str(word) for word in argv],
            "environment": sorted(
                (str(key), str(val)) for key, val in (environment or {}).items()
            ),
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _escape(word):
    """Compose interpolates $ in a compose file and reads $$ as one literal $."""
    return str(word).replace("$", "$$")


def _unescape(word):
    """The word Compose passes on. A lone $ would be interpolated, so such a file is refused."""
    word = str(word)
    if "$" in word.replace("$$", ""):
        raise ValueError("services.llama holds an unescaped $")
    return word.replace("$$", "$")


def _parse_service_entrypoint(service: dict) -> list[str]:
    """Return unescaped entrypoint words from a services.llama dict."""
    entrypoint = service.get("entrypoint", None)
    if entrypoint is None:
        return []
    if isinstance(entrypoint, list):
        return [_unescape(part) for part in entrypoint]
    if isinstance(entrypoint, str):
        return _unescape(entrypoint).split()
    raise ValueError("services.llama.entrypoint is not a string or a list")


def _parse_service_environment(service: dict) -> dict[str, str]:
    """Return unescaped environment mapping from a services.llama dict."""
    env_raw = service.get("environment")
    if env_raw is None:
        return {}
    if not isinstance(env_raw, dict):
        raise ValueError("services.llama.environment is not an object")
    env_map: dict[str, str] = {}
    for key, val in env_raw.items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise ValueError("services.llama.environment entries must be strings")
        env_map[key] = _unescape(val)
    return env_map


def extract_applied_image_options(service) -> dict | None:
    """Extract allow-listed environment overrides and leading `env -u` unsets from services.llama."""
    if not isinstance(service, dict):
        raise ValueError("services.llama is not an object")
    env_raw = _parse_service_environment(service)
    env_out = {
        key: val for key, val in env_raw.items() if key in IMAGE_OPTION_ENV_ALLOWLIST
    }

    ep_parts = _parse_service_entrypoint(service)
    unset_out: list[str] = []
    if len(ep_parts) >= 3 and ep_parts[0] == "env":
        idx = 1
        while idx + 1 < len(ep_parts) and ep_parts[idx] == "-u":
            key = ep_parts[idx + 1]
            if key in IMAGE_OPTION_ENV_ALLOWLIST and key not in unset_out:
                unset_out.append(key)
            idx += 2

    out: dict = {}
    if env_out:
        out["env"] = dict(sorted(env_out.items()))
    if unset_out:
        out["unset"] = sorted(unset_out)
    return out or None


def llama_service_signature(service):
    """The argv and environment signature of one override services.llama object."""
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
    env_map = _parse_service_environment(service)
    return argv_signature(
        entrypoint_s,
        [_unescape(word) for word in command],
        environment=env_map,
    )


def override(
    argv,
    entrypoint=None,
    pull_policy=None,
    labels=None,
    environment=None,
    unset_vars=None,
):
    """The compose override document for an argv list, optional env, and optional unsets."""
    env_clean: dict[str, str] = {}
    if environment:
        if not isinstance(environment, dict):
            raise ValueError("environment must be a mapping")
        for key, val in environment.items():
            if not isinstance(key, str) or key not in IMAGE_OPTION_ENV_ALLOWLIST:
                raise ValueError(f"environment key {key!r} is not allowlisted")
            if not isinstance(val, str) or _has_shell_unsafe_chars(val):
                raise ValueError(
                    f"environment[{key!r}] must be a string without NUL or surrogate characters"
                )
            env_clean[key] = val

    wrapped_ep = wrap_entrypoint(entrypoint, unset_vars)
    overlap = set(env_clean) & set(unset_vars or [])
    if overlap:
        raise ValueError(
            f"keys cannot appear in both environment and unset_vars: {', '.join(sorted(overlap))}"
        )

    svc = {}
    if wrapped_ep:
        svc["entrypoint"] = [_escape(part) for part in wrapped_ep]
    if pull_policy:
        svc["pull_policy"] = pull_policy
    if labels:
        svc["labels"] = {key: _escape(value) for key, value in labels.items()}
    if env_clean:
        svc["environment"] = {key: _escape(val) for key, val in sorted(env_clean.items())}
    svc["command"] = [_escape(word) for word in argv]
    return {"services": {"llama": svc}}


def _resolve_cli_options(args) -> tuple[dict[str, str], list[str]]:
    """Resolve effective env and unset list from CLI flags and explicit overlays."""
    has_resolution_inputs = bool(
        args.backend or args.image_options is not None or args.user_set_vars is not None
    )
    if has_resolution_inputs:
        eff_env, eff_unset = resolve_image_options(
            args.image_options,
            backend=args.backend or "",
            user_set_vars=args.user_set_vars,
        )
    else:
        eff_env, eff_unset = {}, []

    explicit_env: dict[str, str] = {}
    for item in args.env:
        if "=" not in item:
            raise ValueError(f"invalid --env {item!r} (expected KEY=VALUE)")
        key, val = item.split("=", 1)
        if key not in IMAGE_OPTION_ENV_ALLOWLIST:
            raise ValueError(f"--env key {key!r} is not allowlisted")
        if _has_shell_unsafe_chars(val):
            raise ValueError(f"--env {key!r} holds NUL or surrogate characters")
        explicit_env[key] = val

    explicit_unset: list[str] = []
    for key in args.unset:
        if key not in IMAGE_OPTION_ENV_ALLOWLIST:
            raise ValueError(f"--unset key {key!r} is not allowlisted")
        if key not in explicit_unset:
            explicit_unset.append(key)

    overlap = set(explicit_env) & set(explicit_unset)
    if overlap:
        raise ValueError(
            f"keys cannot be passed to both --env and --unset: {', '.join(sorted(overlap))}"
        )

    unset_set = set(eff_unset)
    for key, val in explicit_env.items():
        eff_env[key] = val
        unset_set.discard(key)
    for key in explicit_unset:
        eff_env.pop(key, None)
        unset_set.add(key)

    return dict(sorted(eff_env.items())), sorted(unset_set)


def _atomic_write_json(out_path: Path, payload: dict) -> None:
    """Write JSON document atomically via a temporary file in the target directory."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + out_path.name + ".",
        suffix=".tmp",
        dir=str(out_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, out_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main(argv):
    parser = argparse.ArgumentParser(prog="compose_override.py")
    parser.add_argument("--out", default=None, help="the override file to write")
    parser.add_argument("--entrypoint", default=None, help="the container entrypoint")
    parser.add_argument("--pull-policy", default=None, help="compose service pull_policy (e.g. never)")
    parser.add_argument("--label", action="append", default=[], help="container label KEY=VALUE")
    parser.add_argument("--env", action="append", default=[], help="allow-listed container env KEY=VALUE")
    parser.add_argument("--unset", action="append", default=[], help="allow-listed container env KEY to unset")
    parser.add_argument("--image-options", default=None, help="row image_options JSON string")
    parser.add_argument("--backend", default="", help="served backend name for env defaults")
    parser.add_argument("--user-set-vars", default=None, help="allow-listed user-set env var names")
    parser.add_argument("--resolve-json", action="store_true", help="print resolved env/unset JSON and exit")
    parser.add_argument("--signature", action="store_true", help="print effective argv+env SHA-256 and exit")
    parser.add_argument("argv", nargs=argparse.REMAINDER, help="the llama-server argv, after --")
    args = parser.parse_args(argv[1:])

    if args.resolve_json and args.signature:
        print("compose_override.py: --resolve-json and --signature are mutually exclusive", file=sys.stderr)
        return 2

    try:
        eff_env, eff_unset = _resolve_cli_options(args)
    except ValueError as exc:
        print(f"compose_override.py: {exc}", file=sys.stderr)
        return 2

    if args.resolve_json:
        print(json.dumps({"env": eff_env, "unset": eff_unset}, sort_keys=True))
        return 0

    words = args.argv
    if words and words[0] == "--":
        words = words[1:]
    if not words:
        print("compose_override.py: refusing an empty argv", file=sys.stderr)
        return 2

    ep = args.entrypoint.split() if (args.entrypoint and args.entrypoint.strip()) else None

    if args.signature:
        try:
            wrapped = wrap_entrypoint(ep, eff_unset)
        except ValueError as exc:
            print(f"compose_override.py: {exc}", file=sys.stderr)
            return 2
        print(argv_signature(wrapped, words, environment=eff_env))
        return 0

    if not args.out:
        print("compose_override.py: --out is required", file=sys.stderr)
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

    try:
        doc = override(
            words,
            entrypoint=ep,
            pull_policy=args.pull_policy,
            labels=labels or None,
            environment=eff_env or None,
            unset_vars=eff_unset or None,
        )
    except ValueError as exc:
        print(f"compose_override.py: {exc}", file=sys.stderr)
        return 2

    _atomic_write_json(Path(args.out), doc)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
