#!/usr/bin/env python3
"""Print what a machine needs before anything is installed.

Read-only: version queries, file reads, and the engine plan that builds nothing.
A missing tool or card is a line in the plan. Nothing is written or downloaded.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import cards
import engine_build
import engine_state
import model_resolve
import opencode_pin

# env.sh refuses an older uv: that release still trusts a compromised root.
UV_MIN = (0, 13, 4)
# A plan must not hang on a stuck tool.
_QUERY_TIMEOUT_S = 5
# docs/src/prerequisites.md: "first add Docker's apt repository".
_DEBIAN_DOCKER_REPO = "first add Docker's apt repository (docs/src/prerequisites.md)"
# Printed for families that are shown Fedora's package names.
_FEDORA_NAMES_NOTE = (
    "The package names shown are Fedora's and may differ on this distribution."
)
# docs/src/prerequisites.md points at the uv installation page.
_UV_NEXT = "Next: follow the uv installation page in docs/src/prerequisites.md"

# Package names are the ones docs/src/prerequisites.md lists for these tools.
# buildx is not named there; the plugin package name is used, and it is only printed.
_FEDORA_PACKAGES = {
    "python3": ("python3",),
    "bwrap": ("bubblewrap",),
    "socat": ("socat",),
    "curl": ("curl",),
    "git": ("git-core",),
    "flock": ("util-linux-core",),
    "timeout": ("coreutils",),
    "setpriv": ("util-linux",),
    "nvtop": ("nvtop",),
    "docker": ("moby-engine", "docker-cli"),
    "docker compose": ("docker-compose",),
    "docker buildx": ("docker-buildx",),
}
_DEBIAN_PACKAGES = {
    "python3": ("python3",),
    "bwrap": ("bubblewrap",),
    "socat": ("socat",),
    "curl": ("curl",),
    "git": ("git",),
    "flock": ("util-linux",),
    "timeout": ("coreutils",),
    "setpriv": ("util-linux",),
    "nvtop": ("nvtop",),
    "docker": ("docker-ce", "docker-ce-cli"),
    "docker compose": ("docker-compose-plugin",),
    "docker buildx": ("docker-buildx-plugin",),
}
_TOOL_ARGV = (
    ("python3", ("python3", "--version")),
    ("bwrap", ("bwrap", "--version")),
    ("socat", ("socat", "-V")),
    ("uv", ("uv", "--version")),
    ("curl", ("curl", "--version")),
    ("git", ("git", "--version")),
    ("flock", ("flock", "--version")),
    ("timeout", ("timeout", "--version")),
    ("setpriv", ("setpriv", "--version")),
    ("nvtop", ("nvtop", "--version")),
    ("docker", ("docker", "--version")),
    ("docker compose", ("docker", "compose", "version")),
    ("docker buildx", ("docker", "buildx", "version")),
)
_VALUE_FLAGS = {
    "--engines": "engines",
    "--models": "models",
    "--store": "store",
    "--download-dir": "download_dir",
    "--refuse": "refuse",
    "--seat-repo": "seat_repo",
}
_PATH_LIST_FLAGS = {"--models", "--store", "--refuse"}
_PATH_ONE_FLAGS = {"--download-dir", "--seat-repo"}
_ASSIGN_LINE_RE = re.compile(r"^(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_UV_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_OS_RELEASE = "SETUP_PLAN_OS_RELEASE"
_PCI_ROOT = "SETUP_PLAN_PCI_ROOT"
_DRI = "SETUP_PLAN_DRI"


class PlanError(Exception):
    """A bad flag. The message names that flag."""

    def __init__(self, flag: str, detail: str):
        self.flag = flag
        super().__init__(f"{flag}: {detail}")


def uv_min_text() -> str:
    return ".".join(str(part) for part in UV_MIN)


def _config_home() -> str:
    raw = os.environ.get("XDG_CONFIG_HOME", "")
    if raw.startswith("/"):
        return raw
    return os.path.join(os.environ["HOME"], ".config")


def _data_home() -> str:
    raw = os.environ.get("XDG_DATA_HOME", "")
    if raw.startswith("/"):
        return raw
    return os.path.join(os.environ["HOME"], ".local", "share")


def _unquote(raw: str) -> str:
    """One matching quote pair (including shell '\\'' escapes), then a leading ~. The env file is not sourced."""
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        if text[0] == "'":
            text = text[1:-1].replace("'\\''", "'")
        else:
            text = text[1:-1]
    if text == "~":
        return os.environ["HOME"]
    if text.startswith("~/"):
        return os.path.join(os.environ["HOME"], text[2:])
    return text


def _strip_comment(line: str) -> str:
    out = []
    quote = ""
    escaped = False
    for ch in line:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if quote == "'":
            if ch == "'":
                quote = ""
            out.append(ch)
            continue
        if quote == '"':
            if ch == "\\":
                escaped = True
            elif ch == '"':
                quote = ""
            out.append(ch)
            continue
        if ch == "\\":
            escaped = True
            out.append(ch)
            continue
        if ch in "\"'":
            quote = ch
            out.append(ch)
            continue
        if ch == "#":
            break
        out.append(ch)
    return "".join(out).strip()


def _expand_tilde_str(text: str, home: str) -> str:
    if not home:
        return text
    if text == "~":
        return home
    if text.startswith("~/"):
        return os.path.join(home, text[2:])
    return text


def _expand_var_token(
    text: str,
    i: int,
    vars_map: dict[str, str],
    depth: int = 0,
    *,
    expand_tilde: bool = True,
) -> tuple[str, int]:
    """Expand one $VAR or ${VAR...} token starting at index i; return (value, next_index)."""
    n = len(text)
    if i + 1 < n and text[i + 1] == "{":
        j = i + 2
        brace_depth = 1
        while j < n and brace_depth > 0:
            if text[j] == "$" and j + 1 < n and text[j + 1] == "{":
                brace_depth += 1
                j += 2
                continue
            if text[j] == "}":
                brace_depth -= 1
                if brace_depth == 0:
                    break
            j += 1
        if brace_depth != 0:
            return text[i:], n
        inner = text[i + 2 : j]
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(?:(:-|-)([\s\S]*))?$", inner)
        if not m:
            return text[i : j + 1], j + 1
        var_name, op, default_expr = m.group(1), m.group(2), m.group(3)
        if op is None:
            val = vars_map.get(var_name, "")
            return (val if val else text[i : j + 1]), j + 1
        if op == ":-":
            val = vars_map.get(var_name, "")
            if val:
                return val, j + 1
        else:
            if var_name in vars_map:
                return vars_map[var_name], j + 1
        expanded_def = _expand_plain_str(
            default_expr or "", vars_map, depth + 1, expand_tilde=expand_tilde,
        )
        if expand_tilde:
            expanded_def = _expand_tilde_str(expanded_def, vars_map.get("HOME", ""))
        return expanded_def, j + 1
    m_bare = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)", text[i + 1 :])
    if m_bare:
        var_name = m_bare.group(1)
        val = vars_map.get(var_name, "")
        return (val if val else ("$" + var_name)), i + 1 + len(var_name)
    return "$", i + 1


def _expand_plain_str(
    text: str,
    vars_map: dict[str, str],
    depth: int = 0,
    *,
    expand_tilde: bool = True,
) -> str:
    if depth > 16 or not text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "$":
            out.append(text[i])
            i += 1
            continue
        piece, i = _expand_var_token(
            text, i, vars_map, depth, expand_tilde=expand_tilde,
        )
        out.append(piece)
    return "".join(out)


def _eval_shell_rhs(rhs_clean: str, scope: dict[str, str]) -> str:
    """Evaluate a validated assignment RHS with bash-like quoting, var, and tilde rules."""
    out: list[str] = []
    quote = ""
    at_tilde_pos = True
    i = 0
    n = len(rhs_clean)
    home = scope.get("HOME") or os.environ.get("HOME", "")
    while i < n:
        ch = rhs_clean[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                out.append(ch)
            i += 1
            continue
        if quote == '"':
            if ch == "\\":
                if i + 1 < n and rhs_clean[i + 1] in ('"', "\\", "$", "`"):
                    out.append(rhs_clean[i + 1])
                    i += 2
                else:
                    out.append("\\")
                    i += 1
                continue
            if ch == '"':
                quote = ""
                i += 1
                continue
            if ch == "$":
                piece, i = _expand_var_token(rhs_clean, i, scope, expand_tilde=False)
                out.append(piece)
                continue
            out.append(ch)
            i += 1
            continue
        if ch == "\\":
            if i + 1 < n:
                out.append(rhs_clean[i + 1])
                i += 2
            else:
                i += 1
            at_tilde_pos = False
            continue
        if ch in ("'", '"'):
            quote = ch
            at_tilde_pos = False
            i += 1
            continue
        if ch == "~" and at_tilde_pos and (i + 1 == n or rhs_clean[i + 1] in ("/", ":")):
            if home:
                if i + 1 < n and rhs_clean[i + 1] == "/":
                    out.append("" if home == "/" else home.rstrip("/"))
                else:
                    out.append(home)
            else:
                out.append("~")
            at_tilde_pos = False
            i += 1
            continue
        if ch == "$":
            piece, i = _expand_var_token(rhs_clean, i, scope, expand_tilde=True)
            out.append(piece)
            at_tilde_pos = False
            continue
        if ch == ":":
            out.append(":")
            at_tilde_pos = True
            i += 1
            continue
        out.append(ch)
        at_tilde_pos = False
        i += 1
    return "".join(out)


def _parse_env_line(line: str, scope: dict[str, str]) -> tuple[str | None, str | None, str | None]:
    """Parse one builder.env line as (name, value, error) without executing shell code."""
    stripped = line.lstrip(" \t")
    if not stripped or stripped.startswith("#"):
        return None, None, None
    match = _ASSIGN_LINE_RE.match(stripped)
    if not match:
        return None, None, "not a plain or export assignment"
    name, rhs = match.group(1), match.group(2)
    quote = ""
    escaped = False
    space_start: int | None = None
    end_idx = len(rhs)
    i = 0
    n = len(rhs)
    while i < n:
        ch = rhs[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if quote == "'":
            if ch == "'":
                quote = ""
            i += 1
            continue
        if quote == '"':
            if ch == "\\":
                escaped = True
            elif ch == '"':
                quote = ""
            elif ch == "$" and i + 1 < n and rhs[i + 1] == "(":
                return None, None, "command substitution '$(' is not supported"
            i += 1
            continue
        if ch in (" ", "\t"):
            if space_start is None:
                space_start = i
            i += 1
            continue
        if space_start is not None:
            if ch == "#":
                end_idx = space_start
                break
            return None, None, "unquoted whitespace in assignment"
        if ch == "\\":
            escaped = True
        elif ch in ("'", '"'):
            quote = ch
        elif ch in (";", "&", "|"):
            return None, None, f"unquoted {ch!r} in assignment"
        elif ch == "$" and i + 1 < n and rhs[i + 1] == "(":
            return None, None, "unquoted '$(' in assignment"
        i += 1
    else:
        if space_start is not None:
            end_idx = space_start
    if quote:
        return None, None, "unterminated quote in assignment"
    if escaped:
        return None, None, "trailing backslash in assignment"
    return name, _eval_shell_rhs(rhs[:end_idx], scope), None


def _read_env_file(
    path: Path,
    scope: dict[str, str] | None = None,
) -> tuple[bool, list[str], dict[str, str], list[str]]:
    """Read one env file, expanding earlier assignments in scope and collecting syntax errors."""
    if not path.is_file():
        return False, [], {}, []
    active_scope = scope if scope is not None else dict(os.environ)
    names: list[str] = []
    values: dict[str, str] = {}
    errors: list[str] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True, [], {}, []
    for lineno, line in enumerate(text.splitlines(), 1):
        name, value, err = _parse_env_line(line, active_scope)
        if err is not None:
            errors.append(
                f"{path}:{lineno}: unsupported builder.env line ({err}); rewrite as a plain or export assignment"
            )
            continue
        if name is not None and value is not None:
            if name not in names:
                names.append(name)
            values[name] = value
            active_scope[name] = value
    return True, names, values, errors


def _read_env_keys(path: Path) -> tuple[bool, list[str], dict[str, str]]:
    """Return exists, key names, and parsed values used only to resolve paths."""
    ex, names, values, _errors = _read_env_file(path)
    return ex, names, values


def _env_or_file(name: str, files: list[dict[str, str]], default: str | None) -> str | None:
    """Environment wins, then the later builder.env file; empty uses default like bash :=."""
    if name in os.environ:
        return os.environ[name] or default
    found = None
    for values in files:
        if name in values:
            found = values[name]
    if found is not None:
        return found or default
    return default


def _os_release() -> dict[str, str]:
    # Tests point SETUP_PLAN_OS_RELEASE at a fake file. Unset reads the host file.
    path = os.environ.get(_OS_RELEASE) or "/etc/os-release"
    info: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return info
    for line in text.splitlines():
        body = _strip_comment(line)
        if "=" not in body:
            continue
        key, raw = body.split("=", 1)
        info[key.strip()] = _unquote(raw)
    return info


def _os_ids(info: dict[str, str]) -> set[str]:
    names = {info.get("ID", "").lower()}
    names.update(part.lower() for part in info.get("ID_LIKE", "").split())
    names.discard("")
    return names


def _family(info: dict[str, str]) -> str:
    names = _os_ids(info)
    # CentOS-like and Oracle Linux ids often also say fedora. They are not that package set.
    if names & {"rhel", "centos", "ol"}:
        return "rhel"
    if "fedora" in names:
        return "fedora"
    if names & {"debian", "ubuntu"}:
        return "debian"
    return "other"


def _version_line(
    argv: tuple[str, ...],
    env: dict[str, str] | None = None,
    *,
    first_with_version: bool = False,
) -> tuple[bool, str | None]:
    """A version query only. The return code says whether that query succeeded."""
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=_QUERY_TIMEOUT_S,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, None
    text = proc.stdout or proc.stderr or ""
    line = ""
    for row in text.splitlines():
        stripped = row.strip()
        if not stripped:
            continue
        # socat -V prints a banner, then the version on a later line.
        if first_with_version and _UV_RE.search(stripped) is None:
            continue
        line = stripped[:200]
        break
    return proc.returncode == 0, line or None


def _probe_tools() -> dict[str, dict]:
    found: dict[str, dict] = {}
    docker = shutil.which("docker")
    for name, argv in _TOOL_ARGV:
        if name.startswith("docker") and docker is None:
            found[name] = {"present": False, "version": None}
            continue
        binary = argv[0]
        if shutil.which(binary) is None:
            found[name] = {"present": False, "version": None}
            continue
        ok, version = _version_line(argv, first_with_version=(name == "socat"))
        # compose and buildx are plugins: a failed version query means that plugin is absent.
        if name.startswith("docker ") and not ok:
            found[name] = {"present": False, "version": None}
            continue
        row = {"present": True, "version": version}
        if name == "uv":
            parsed = _UV_RE.search(version or "")
            got = tuple(int(part) for part in parsed.groups()) if parsed else None
            row["meets_minimum"] = got is not None and got >= UV_MIN
        found[name] = row
    return found


def _package_commands(info: dict[str, str], tools: dict[str, dict]) -> list[str]:
    family = _family(info)
    table = _FEDORA_PACKAGES if family == "fedora" else _DEBIAN_PACKAGES if family == "debian" else None
    missing = [name for name, row in tools.items() if not row["present"] and name != "uv"]
    packages: list[str] = []
    if table is None:
        for name in missing:
            packages.extend(_FEDORA_PACKAGES.get(name, (name,)))
    else:
        for name in missing:
            packages.extend(table.get(name, (name,)))
    ordered: list[str] = []
    for package in packages:
        if package not in ordered and not (family == "rhel" and package == "moby-engine"):
            ordered.append(package)
    lines = ["These commands are printed, never executed."]
    if ordered and family == "fedora":
        lines.append("sudo dnf install " + " ".join(ordered))
    elif ordered and family == "debian":
        if any(package.startswith("docker-") for package in ordered):
            lines.append(_DEBIAN_DOCKER_REPO)
        lines.append("sudo apt install " + " ".join(ordered))
    elif ordered and family == "rhel":
        lines.append(" ".join(ordered))
        lines.append(_FEDORA_NAMES_NOTE)
    elif ordered:
        lines.append(" ".join(ordered))
        lines.append(_FEDORA_NAMES_NOTE)
    uv = tools.get("uv") or {"present": False}
    if not uv.get("present") or uv.get("meets_minimum") is False:
        lines.append(f"uv {uv_min_text()} or newer is not a distribution package")
        lines.append(_UV_NEXT)
    return lines


def _group_id(name: str) -> str | None:
    try:
        proc = subprocess.run(
            ["getent", "group", name],
            capture_output=True,
            text=True,
            timeout=_QUERY_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    parts = proc.stdout.strip().split(":")
    if len(parts) >= 3 and parts[2]:
        return parts[2]
    return None


def _dri(root: str) -> dict:
    cards_found: list[str] = []
    renders: list[str] = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return {"path": root, "found": False, "cards": [], "renders": []}
    for name in names:
        if re.fullmatch(r"card\d+", name):
            cards_found.append(name)
        elif re.fullmatch(r"renderD\d+", name):
            renders.append(name)
    return {"path": root, "found": True, "cards": cards_found, "renders": renders}


def _pci_id(pci_root: Path, bdf: str) -> str | None:
    vendor = cards._hex_file(pci_root / bdf / "vendor")
    device_id = cards._hex_file(pci_root / bdf / "device")
    if vendor is None or device_id is None:
        return None
    return f"{vendor:04x}:{device_id:04x}"


def _row_for_pci(rows: dict, pci: str) -> str | None:
    want = pci.lower()
    for card_id, row in rows.items():
        if isinstance(row, dict) and str(row.get("pci") or "").lower() == want:
            return str(card_id)
    return None


def _propose_sentence() -> str:
    """The one next step cards.py prints for a PCI id it does not know."""
    text = cards._unverified_message({"unverified": ["0000:ff:00.0"]}, None, None)
    mark = "Next: python3 harness/cards.py propose"
    start = text.find(mark)
    if start < 0:
        return ""
    return text[start:].strip()


def _expand_env_vars(
    value: str,
    data_dir: str = "",
    extra: dict[str, str] | None = None,
) -> str:
    """Expand $VAR, ${VAR}, ${VAR:-default}, and ${VAR-default} without invoking a shell."""
    if not value:
        return value
    vars_map: dict[str, str] = dict(os.environ)
    if data_dir:
        vars_map["A770B_DATA"] = data_dir
    if extra:
        for key, val in extra.items():
            if val:
                vars_map[key] = val
    return _expand_plain_str(value, vars_map, expand_tilde=True)


def _is_resolved_abs_path(value: str) -> bool:
    """True when value is an absolute path with no unexpanded $ variables."""
    return bool(value) and "$" not in value and os.path.isabs(value)


def _load_per_mode_files(
    project: str,
    user_path: Path,
    project_values: dict[str, str],
    user_values: dict[str, str],
    scope: dict[str, str] | None = None,
    env_errors: list[str] | None = None,
) -> list[tuple[Path, bool, dict[str, str]]]:
    mode = _env_or_file("A770B_CARD_MODE", [project_values, user_values], "display") or "display"
    if mode not in ("display", "inference"):
        return []
    out: list[tuple[Path, bool, dict[str, str]]] = []
    for path in (
        Path(project) / "config" / f"builder.{mode}.env",
        user_path.parent / f"builder.{mode}.env",
    ):
        ex, _ks, vals, errs = _read_env_file(path, scope=scope)
        if env_errors is not None and errs:
            env_errors.extend(errs)
        out.append((path, ex or os.path.lexists(path), vals))
    return out


def _load_builder_env_chain(
    project: str,
    user_path: Path,
    project_path: Path,
) -> dict:
    """Load builder.env and active builder.<mode>.env in env.sh order with shared variable scope."""
    scope: dict[str, str] = dict(os.environ)
    scope.setdefault("A770B_PROJECT", project)
    caller_snapshot = {
        k: v
        for k, v in os.environ.items()
        if k.startswith("A770B_") or k == "GGML_VK_DISABLE_COOPMAT"
    }
    env_errors: list[str] = []
    project_exists, project_keys, project_values, p_errs = _read_env_file(project_path, scope=scope)
    env_errors.extend(p_errs)
    user_exists, user_keys, user_values, u_errs = _read_env_file(user_path, scope=scope)
    env_errors.extend(u_errs)
    scope.update(caller_snapshot)
    per_mode_files = _load_per_mode_files(
        project,
        user_path,
        project_values,
        user_values,
        scope=scope,
        env_errors=env_errors,
    )
    return {
        "project_exists": project_exists,
        "project_keys": project_keys,
        "project_values": project_values,
        "user_exists": user_exists,
        "user_keys": user_keys,
        "user_values": user_values,
        "per_mode_files": per_mode_files,
        "env_errors": env_errors,
    }


def _resolve_data_dir(
    project_values: dict[str, str],
    user_values: dict[str, str],
    per_mode_dicts: list[dict[str, str]] | None = None,
) -> str:
    raw = _env_or_file(
        "A770B_DATA",
        [project_values, user_values, *(per_mode_dicts or [])],
        os.path.join(os.environ["HOME"], "local-ai"),
    )
    if not raw:
        return ""
    return _expand_env_vars(raw)


def _resolve_uv_cache_dir(
    data_dir: str,
    project_values: dict[str, str],
    user_values: dict[str, str],
    per_mode_dicts: list[dict[str, str]] | None = None,
) -> str:
    default = os.path.join(data_dir, "seat-cache", "uv") if data_dir else ""
    raw = _env_or_file(
        "A770B_UV_CACHE",
        [project_values, user_values, *(per_mode_dicts or [])],
        default,
    )
    if not raw:
        return ""
    return _expand_env_vars(raw, data_dir)


def _named_card(rows: dict, files: list[dict[str, str]]) -> str:
    """Environment, then the builder.env files. Only this key's value is named."""
    value = _env_or_file("A770B_CARD", files, "") or ""
    if not value:
        return "not set"
    known = "known row" if value in rows else "not a known row"
    return f"set to {value} ({known})"


def _card(project: str, files: list[dict[str, str]]) -> dict:
    pci_root = os.environ.get(_PCI_ROOT) or "/sys/bus/pci/devices"
    try:
        found = cards.detect_discrete_arc(pci_root, None)
    except OSError as exc:
        found = {"devices": [], "unverified": [], "error": str(exc)}
    try:
        loaded = cards.load_card_set(
            cards.shipped_cards_path(project), config_home=_config_home(),
        )
        rows = loaded.cards
        shipped_ids = loaded.shipped_ids
        overlay_error = None
    except cards.CardsError as exc:
        rows = {}
        shipped_ids = frozenset()
        overlay_error = str(exc)
    matches = []
    unmatched: list[str] = []
    verified_unknown = False
    root = Path(pci_root)
    for device in found.get("devices") or []:
        pci = str(device.get("pci") or "").lower()
        card_id = _row_for_pci(rows, pci)
        bdf = str(device.get("bdf") or "")
        if card_id:
            matches.append({
                "id": card_id,
                "bdf": bdf,
                "pci": pci,
                "vram_gib": device.get("vram_gib"),
                "size_unverified": False,
            })
        else:
            verified_unknown = True
            if bdf:
                unmatched.append(bdf)
    unverified_unknown = False
    for bdf in found.get("unverified") or []:
        pci = _pci_id(root, bdf)
        card_id = _row_for_pci(rows, pci) if pci else None
        if card_id:
            matches.append({
                "id": card_id,
                "bdf": bdf,
                "pci": pci,
                "vram_gib": None,
                "size_unverified": True,
            })
        else:
            unverified_unknown = True
            unmatched.append(bdf)
    dri = _dri(os.environ.get(_DRI) or "/dev/dri")
    gap = None
    if unmatched:
        gap = "no discrete Arc card row matches " + ", ".join(unmatched) + "."
    elif not matches:
        gap = f"no discrete Arc card under {pci_root}."
    effective_card = _env_or_file("A770B_CARD", files, "") or ""
    effective_role = _env_or_file("A770B_CARD_ROLE", files, "") or ""
    next_line = None
    if found.get("unverified"):
        message = cards._unverified_message(
            found,
            None,
            pci_root,
            nvtop_note="setup did not read nvtop.",
            cards_map=rows if overlay_error is None else None,
            selected_card=effective_card,
            selected_role=effective_role,
        )
        next_line = message or None
    if verified_unknown and not unverified_unknown:
        propose = _propose_sentence()
        next_line = f"{next_line} {propose}".strip() if next_line else propose or None
    role_sentence = cards.named_card_refusal(
        project,
        effective_card,
        effective_role,
        cards_file=os.environ.get("A770B_CARDS_FILE") or None,
        config_home=_config_home(),
    )
    if role_sentence:
        gap = f"{gap} {role_sentence}" if gap else role_sentence
    return {
        "matches": matches,
        "unverified": list(found.get("unverified") or []),
        "overlay_error": overlay_error,
        "gap": gap,
        "next": next_line,
        "named_card": _named_card(rows, files),
        "dri": dri,
        "groups": {"render": _group_id("render"), "video": _group_id("video")},
    }


def _catalog_path() -> Path:
    raw = os.environ.get("A770B_ENGINES_FILE")
    if raw:
        return Path(raw)
    project = os.environ.get("A770B_PROJECT") or str(Path(__file__).resolve().parents[1])
    return Path(project) / "config" / "engines.json"


def _catalog_recipes() -> tuple[dict[str, dict], str | None]:
    path = _catalog_path()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {}, f"config/engines.json could not be read ({exc})"
    recipes = doc.get("recipes") if isinstance(doc, dict) else None
    if not isinstance(recipes, dict):
        return {}, "config/engines.json has no recipes object"
    clean = {str(name): rec for name, rec in recipes.items() if isinstance(rec, dict)}
    return clean, None


def _size_line(value) -> str | None:
    if isinstance(value, bool) or value in (None, ""):
        return "size: not known"
    if isinstance(value, (int, float)) and value > 0:
        return None
    return "size: not known"


def _engine_reports(names: list[str], recipes: dict[str, dict], data: str, project: str) -> list[dict]:
    summary = None
    list_error = None
    try:
        summary = engine_build.list_engines(
            project_root=project, data_dir=data, env=os.environ,
        )
    except (engine_build.EngineBuildError, engine_state.EngineStateError, OSError) as exc:
        list_error = str(exc)
    reports = []
    for name in names:
        rec = recipes.get(name) or {}
        plan_text = ""
        plan_error = None
        out = io.StringIO()
        err = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                engine_build.run_build(
                    name,
                    plan_only=True,
                    project_root=project,
                    data_dir=data,
                    env=os.environ,
                )
            plan_text = out.getvalue().rstrip()
            extra = err.getvalue().strip()
            if extra:
                plan_text = (plan_text + "\n" + extra).strip()
        except (engine_build.EngineBuildError, engine_state.EngineStateError, OSError) as exc:
            plan_error = str(exc)
        list_text = None
        if summary is not None:
            one = dict(summary)
            one["recipes"] = {
                key: value for key, value in summary["recipes"].items() if key == name
            }
            if one["recipes"]:
                list_text = engine_build._format_list_human(one)
        reports.append({
            "name": name,
            "plan": plan_text,
            "plan_error": plan_error,
            "list": list_text,
            "list_error": list_error,
            "size": _size_line(rec.get("estimated_size_gb")),
        })
    return reports


# The binary creates these when they are missing. Measured on a version query.
_OPENCODE_PROBE_PLACES = (
    "HOME",
    "TMPDIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
)


def _opencode_probe_env(scratch: str) -> dict[str, str]:
    """Throwaway homes for the probe. A770B_OPENCODE_HOME stays the real install path."""
    env = dict(os.environ)
    for name in _OPENCODE_PROBE_PLACES:
        env[name] = scratch
    return env


def _drop_plain_dir_under(root: str, path: str) -> None:
    """Remove path when it is a real directory under root."""
    if not root or not path:
        return
    if os.path.islink(path) or not os.path.isdir(path):
        return
    if any(part == ".." for part in path.split("/")):
        return
    prefix = root.rstrip("/") + "/"
    if path.startswith(prefix):
        shutil.rmtree(path)


def _opencode_version(binary: str) -> tuple[bool, str | None]:
    """Run the version probe where the binary cannot write the caller's homes."""
    given = os.environ.get("A770B_SETUP_PLAN_SCRATCH", "")
    if given.startswith("/") and os.path.isdir(given) and not os.path.islink(given):
        return _version_line((binary, "--version"), _opencode_probe_env(given))
    parent = tempfile.mkdtemp(prefix="setup-plan-")
    scratch = tempfile.mkdtemp(prefix="opencode.", dir=parent)
    try:
        return _version_line((binary, "--version"), _opencode_probe_env(scratch))
    finally:
        _drop_plain_dir_under(parent, scratch)
        _drop_plain_dir_under(os.path.dirname(parent), parent)


def _opencode_release(url: str) -> str:
    for part in url.split("/"):
        if part.startswith("v") and part[1:2].isdigit():
            return part[1:]
    return ""


def _opencode(files: list[dict[str, str]] | None = None, data_dir: str = "") -> dict:
    row = opencode_pin.asset(os.uname().sysname.lower(), os.uname().machine)
    env_files = files or []
    explicit = _env_or_file("A770B_OPENCODE_BIN", env_files, "") or ""
    if explicit:
        explicit = _expand_env_vars(explicit, data_dir)
    opencode_home = _env_or_file("A770B_OPENCODE_HOME", env_files, "") or ""
    if opencode_home:
        opencode_home = _expand_env_vars(opencode_home, data_dir)
    binary = None
    if explicit:
        candidate = os.path.join(explicit, "opencode")
        if os.path.isfile(candidate):
            binary = candidate
    else:
        binary = shutil.which("opencode")
    version = None
    selected = False
    if binary and os.access(binary, os.X_OK):
        _ok, version = _opencode_version(binary)
        match = _UV_RE.search(version or "")
        selected = bool(match and match.group(1) == "1")
    install = "local-build.sh setup-opencode --yes"
    pin = None
    if row is not None:
        name, sha, url = row
        release = _opencode_release(url)
        dest = opencode_home
        if not dest:
            dest = os.path.join(_data_home(), "a770-builder", "opencode", release or "pinned")
        pin = {
            "name": name,
            "url": url,
            "sha256": sha,
            "size": "size: not known",
            "destination": dest,
        }
    if not explicit and not selected:
        dest = (
            pin["destination"]
            if pin is not None
            else (
                opencode_home
                or os.path.join(_data_home(), "a770-builder", "opencode", "1.19.6")
            )
        )
        fallback = os.path.join(dest, "opencode")
        if os.path.isfile(fallback) and os.access(fallback, os.X_OK):
            _ok, fb_version = _opencode_version(fallback)
            match = _UV_RE.search(fb_version or "")
            if match and match.group(1) == "1":
                selected = True
                version = fb_version
    if selected:
        state = "OpenCode 1 is already selected; nothing would be downloaded"
    elif row is None:
        state = "OpenCode 1 is not selected; this machine has no upstream tarball"
    else:
        state = "OpenCode 1 is not selected"
    return {"state": state, "version": version, "install_command": install, "pin": pin}


def _exists(path: str) -> bool:
    if not path:
        return False
    return os.path.exists(path)


def _path_rows(value: str | None) -> list[dict]:
    rows = []
    for part in model_resolve.split_dirs(value):
        rows.append({"path": part, "exists": _exists(part), "absolute": os.path.isabs(part)})
    return rows


def _edit_target_for(
    key: str,
    user_path: Path,
    mode_files: list[tuple[Path, bool, dict[str, str]]],
) -> Path:
    """Return the per-mode file when it sets key empty (shadowing user_path), else user_path."""
    blocker: Path | None = None
    for path, _ex, vals in mode_files:
        if key in vals:
            blocker = path if vals[key] == "" else None
    return blocker if blocker is not None else user_path


def _install(
    user_exists: bool,
    user_values: dict[str, str],
    project_exists: bool,
    project_values: dict[str, str],
    per_mode_files: list[tuple[Path, bool, dict[str, str]]] | None = None,
    *,
    user_path: Path | None = None,
) -> tuple[str, str]:
    existing_dicts: list[dict[str, str]] = []
    if project_exists:
        existing_dicts.append(project_values)
    if user_exists:
        existing_dicts.append(user_values)
    for _p, ex, vals in per_mode_files or []:
        if ex:
            existing_dicts.append(vals)
    if not existing_dicts:
        return "NEW", "setup --apply --yes will write A770B_SWITCH=ask on a new install"
    eff_switch = _env_or_file("A770B_SWITCH", existing_dicts, "") or ""
    if not eff_switch:
        switch_target = (
            _edit_target_for("A770B_SWITCH", user_path, per_mode_files or [])
            if user_path is not None
            else Path(_config_home()) / "a770-builder" / "builder.env"
        )
        return (
            "UPGRADED",
            "A770B_SWITCH is not set, so a different loaded model is replaced without asking; "
            "setup --apply --yes will not write A770B_SWITCH=ask over an upgraded host "
            f"(a new user can add A770B_SWITCH=ask to {switch_target})",
        )
    return (
        "UPGRADED",
        "A770B_SWITCH is already set; setup --apply --yes will not write A770B_SWITCH=ask",
    )


def _single_builder_card(project: str, card_info: dict, effective_role: str) -> tuple[str | None, str | None]:
    """Return (auto_card_id, remaining_note) for the detected discrete Arc card."""
    matches = card_info.get("matches") or []
    if len(matches) != 1 or card_info.get("gap"):
        return None, None
    card_id = matches[0]["id"]
    try:
        loaded = cards.load_card_set(
            cards.shipped_cards_path(project),
            config_home=_config_home(),
        )
        row = loaded.cards.get(card_id) or {}
        role = effective_role or str(row.get("role") or "builder")
    except cards.CardsError:
        role = effective_role or "builder"
    if role != "builder":
        return None, f"set A770B_CARD={card_id} and A770B_CARD_ROLE=builder in builder.env (detected card has role '{role}')"
    return card_id, None


def plan_builder_env_changes(
    parsed: dict,
    card_info: dict,
    *,
    project: str,
    user_path: Path,
    project_path: Path,
    user_exists: bool,
    project_exists: bool,
    user_values: dict[str, str],
    project_values: dict[str, str],
    per_mode_files: list[tuple[Path, bool, dict[str, str]]],
) -> dict:
    """Compute the exact builder.env key additions and kept/blocked notes for plan and apply."""
    any_mode_exists = any(ex for _p, ex, _v in per_mode_files)
    new_install = not (user_exists or project_exists or any_mode_exists)
    all_files_order: list[tuple[Path, dict[str, str]]] = [
        (project_path, project_values),
        (user_path, user_values),
    ] + [(p, v) for p, _ex, v in per_mode_files]
    after_user: list[tuple[Path, dict[str, str]]] = [(p, v) for p, _ex, v in per_mode_files]

    def _file_key_state(key: str) -> tuple[str, Path | None, str]:
        last_hit: tuple[Path, str] | None = None
        for src_path, vals in all_files_order:
            if key in vals:
                last_hit = (src_path, vals[key])
        after_hit: tuple[Path, str] | None = None
        for src_path, vals in after_user:
            if key in vals:
                after_hit = (src_path, vals[key])
        if last_hit is not None and last_hit[1] != "":
            return "set", last_hit[0], last_hit[1]
        if after_hit is not None:
            return "blocked_empty", after_hit[0], ""
        return "unset", None, ""

    eff_role = _env_or_file("A770B_CARD_ROLE", [v for _, v in all_files_order], "") or ""
    auto_card, card_role_note = _single_builder_card(project, card_info, eff_role)

    candidates: list[tuple[str, str, bool]] = [("A770B_PROJECT", project, False)]
    if new_install:
        candidates.append(("A770B_SWITCH", "ask", False))
    if auto_card:
        candidates.append(("A770B_CARD", auto_card, False))
    if parsed["models_flag"]:
        candidates.append(("A770B_MODELS", ":".join(parsed["models"]), True))
    if parsed["store_flag"]:
        candidates.append(("A770B_MODEL_STORE", ":".join(parsed["store"]), True))

    skipped_default_download_env = False
    if parsed["download_flag"]:
        candidates.append(("A770B_DOWNLOAD_DIR", parsed["download_dir"] or "", True))
    elif parsed["models_flag"]:
        models_state = _file_key_state("A770B_MODELS")[0]
        env_models = os.environ.get("A770B_MODELS", "")
        env_models_excludes = bool(env_models) and (
            parsed["models"][0] not in model_resolve.split_dirs(env_models)
        )
        if models_state == "unset":
            if env_models_excludes:
                skipped_default_download_env = _file_key_state("A770B_DOWNLOAD_DIR")[0] == "unset"
            else:
                candidates.append(("A770B_DOWNLOAD_DIR", parsed["models"][0], False))

    if parsed["refuse_flag"]:
        candidates.append(("A770B_REFUSE", ":".join(parsed["refuse"]), True))
    if parsed["seat_flag"]:
        candidates.append(("A770B_SEAT", parsed["seat_repo"] or "", True))

    added_pairs: list[tuple[str, str]] = []
    kept_flags: list[tuple[str, Path]] = []
    blocked_empty: list[tuple[str, Path]] = []
    for key, val, from_flag in candidates:
        state, src_path, existing_val = _file_key_state(key)
        if state == "set":
            if from_flag and existing_val != val and src_path is not None:
                kept_flags.append((key, src_path))
        elif state == "blocked_empty":
            if src_path is not None:
                blocked_empty.append((key, src_path))
        else:
            added_pairs.append((key, val))

    return {
        "added_pairs": added_pairs,
        "kept_flags": kept_flags,
        "blocked_empty": blocked_empty,
        "skipped_default_download_env": skipped_default_download_env,
        "new_install": new_install,
        "auto_card": auto_card,
        "card_role_note": card_role_note,
    }


def _actions(
    install: str,
    choices: dict,
    opencode_selected: bool,
    env_plan: dict,
    *,
    compose_plan: dict,
    engine_plan: dict,
) -> list[dict]:
    write_items = [
        "A770B_SWITCH=ask" if key == "A770B_SWITCH" else key
        for key, _val in env_plan["added_pairs"]
    ]
    notes: list[str] = []
    if install != "NEW":
        notes.append("A770B_SWITCH left as it is")
    for key, src_path in env_plan["kept_flags"]:
        notes.append(f"keep existing {key} in {src_path}")
    for key, blocker in env_plan["blocked_empty"]:
        notes.append(f"edit {blocker} for {key}")
    if env_plan["skipped_default_download_env"]:
        notes.append("skip default A770B_DOWNLOAD_DIR (A770B_MODELS set in environment)")
    if write_items and notes:
        step1_text = f"write builder.env keys ({', '.join(write_items)}); {'; '.join(notes)}"
    elif write_items:
        step1_text = f"write builder.env keys ({', '.join(write_items)})"
    elif notes:
        step1_text = f"keep builder.env unchanged ({'; '.join(notes)})"
    else:
        step1_text = "keep builder.env unchanged"

    if not choices["engines_preselected"]:
        step2_text = "skip compose env files (no engines chosen)"
    elif not compose_plan["needed"]:
        step2_text = "skip compose env files (chosen engines use no compose env file)"
    else:
        c_parts: list[str] = []
        if compose_plan["to_create"]:
            create_text = "create " + ", ".join(compose_plan["to_create"])
            if compose_plan["needs_by_path"]:
                create_text += " and the vLLM by-path directory"
            c_parts.append(create_text)
        if compose_plan["existing"]:
            c_parts.append("keep existing " + ", ".join(compose_plan["existing"]))
            if compose_plan["needs_by_path"] and not compose_plan["to_create"]:
                c_parts.append("configure the vLLM by-path directory")
        step2_text = "; ".join(c_parts)

    if not choices["engines_preselected"]:
        step3_text = (
            "skip engines (none chosen; no engine is preselected). "
            "Images are built on this host from public bases; this project publishes no images"
        )
    else:
        e_parts: list[str] = []
        if engine_plan["to_build"]:
            e_parts.append("build or pull " + ", ".join(engine_plan["to_build"]))
        if engine_plan["kept"]:
            e_parts.append(
                "keep existing " + ", ".join(engine_plan["kept"]) + " from engines.lock.json"
            )
        if engine_plan["byo"]:
            e_parts.append("leave bring-your-own " + ", ".join(engine_plan["byo"]) + " manual")
        step3_text = "; ".join(e_parts) if e_parts else "skip engines"
        if engine_plan["to_build"]:
            step3_text += (
                ". Images are built on this host from public bases; "
                "this project publishes no images"
            )

    opencode = "install OpenCode with local-build.sh setup-opencode --yes"
    if opencode_selected:
        opencode += " (already selected; that command would download nothing)"
    steps = [
        ("writing", step1_text),
        ("writing", step2_text),
        ("downloading/building", step3_text),
        ("downloading/building", opencode),
        ("downloading/building", "warm the cache with bash harness/warm_cache.sh"),
        ("writing", "write the manifest"),
    ]
    return [{"n": index, "kind": kind, "text": text} for index, (kind, text) in enumerate(steps, 1)]


def _apply_command(parsed: dict) -> str:
    parts = ["local-build.sh", "setup", "--apply", "--yes"]
    if parsed["engines_preselected"]:
        parts.extend(["--engines", ",".join(parsed["engines"])])
    if parsed["models_flag"]:
        parts.extend(["--models", ":".join(parsed["models"])])
    if parsed["store_flag"]:
        parts.extend(["--store", ":".join(parsed["store"])])
    if parsed["download_flag"]:
        parts.extend(["--download-dir", parsed["download_dir"] or ""])
    if parsed["refuse_flag"]:
        parts.extend(["--refuse", ":".join(parsed["refuse"])])
    if parsed["seat_flag"]:
        parts.extend(["--seat-repo", parsed["seat_repo"] or ""])
    if parsed["json"]:
        parts.append("--json")
    return " ".join(shlex.quote(part) for part in parts)


def build_plan(parsed: dict) -> dict:
    project = os.environ.get("A770B_PROJECT") or str(Path(__file__).resolve().parents[1])
    info = _os_release()
    user_path = Path(_config_home()) / "a770-builder" / "builder.env"
    project_path = Path(project) / "config" / "builder.env"
    chain = _load_builder_env_chain(project, user_path, project_path)
    user_exists = chain["user_exists"]
    user_keys = chain["user_keys"]
    user_values = chain["user_values"]
    project_exists = chain["project_exists"]
    project_keys = chain["project_keys"]
    project_values = chain["project_values"]
    per_mode_files = chain["per_mode_files"]
    mode_values = [vals for _p, _ex, vals in per_mode_files if vals]
    files = [project_values, user_values, *mode_values]
    data_raw = _resolve_data_dir(project_values, user_values, mode_values)
    data = data_raw if _is_resolved_abs_path(data_raw) else ""
    if parsed["models_flag"]:
        models_value = ":".join(parsed["models"])
    else:
        models_value = _env_or_file(
            "A770B_MODELS", files, os.path.join(os.environ["HOME"], "LLM", "tested"),
        )
    if parsed["store_flag"]:
        store_value = ":".join(parsed["store"])
    else:
        store_value = _env_or_file("A770B_MODEL_STORE", files, "")
    if parsed["download_flag"]:
        download = parsed["download_dir"]
    else:
        download = _env_or_file("A770B_DOWNLOAD_DIR", files, None) or None
    if parsed["refuse_flag"]:
        refuse_value = ":".join(parsed["refuse"])
    else:
        refuse_raw = _env_or_file("A770B_REFUSE", files, "")
        refuse_value = _expand_env_vars(refuse_raw, data) if refuse_raw else ""
    if parsed["seat_flag"]:
        seat = parsed["seat_repo"]
    else:
        seat_raw = _env_or_file("A770B_SEAT", files, os.path.join(data, "seat") if data else None)
        seat = _expand_env_vars(seat_raw, data) if seat_raw else None
    install, switch = _install(
        user_exists or os.path.lexists(user_path),
        user_values,
        project_exists or os.path.lexists(project_path),
        project_values,
        per_mode_files,
        user_path=user_path,
    )
    recipes, catalog_error = _catalog_recipes()
    if parsed["engines_preselected"]:
        engine_names = list(parsed["engines"])
    else:
        engine_names = list(recipes)
    lock_path = os.path.join(data, "engines.lock.json") if data else ""
    engines = _engine_reports(engine_names, recipes, data, project) if not catalog_error else []
    opencode = _opencode(files, data)
    tools = _probe_tools()
    card = _card(project, files)
    choices = {
        "engines": engine_names,
        "engines_preselected": parsed["engines_preselected"],
        "models": model_resolve.split_dirs(models_value),
        "store": model_resolve.split_dirs(store_value),
        "download_dir": download or None,
        "refuse": model_resolve.split_dirs(refuse_value),
        "seat_repo": seat or None,
        "models_flag": parsed["models_flag"],
        "store_flag": parsed["store_flag"],
        "download_flag": parsed["download_flag"],
        "refuse_flag": parsed["refuse_flag"],
        "seat_flag": parsed["seat_flag"],
    }
    # The command text needs the flag marks, which are not part of the printed choices.
    command_input = dict(parsed)
    command_input["engines"] = engine_names
    unchanged = (
        "nothing was changed; run: " + _apply_command(command_input)
    )
    env_plan = plan_builder_env_changes(
        parsed,
        card,
        project=project,
        user_path=user_path,
        project_path=project_path,
        user_exists=user_exists or os.path.lexists(user_path),
        project_exists=project_exists or os.path.lexists(project_path),
        user_values=user_values,
        project_values=project_values,
        per_mode_files=per_mode_files,
    )
    import setup_apply

    compose_plan = setup_apply.plan_compose_actions(
        parsed["engines_preselected"],
        engine_names,
        recipes,
        project,
        data,
    )
    engine_plan = setup_apply.plan_engine_actions(
        parsed["engines_preselected"],
        engine_names,
        recipes,
        data,
    )
    actions = _actions(
        install,
        {
            **choices,
            "engines_preselected": parsed["engines_preselected"],
        },
        opencode["state"].startswith("OpenCode 1 is already selected"),
        env_plan,
        compose_plan=compose_plan,
        engine_plan=engine_plan,
    )
    choices_out = {
        key: value for key, value in choices.items()
        if key not in (
            "models_flag", "store_flag", "download_flag", "refuse_flag", "seat_flag",
        )
    }
    choices_out["unchanged"] = unchanged
    return {
        "host": {
            "id": info.get("ID") or "unknown",
            "version": info.get("VERSION_ID") or "unknown",
            "kernel": os.uname().release,
            "root": os.geteuid() == 0,
        },
        "tools": tools,
        "card": card,
        "config": {
            "user_builder_env": {"path": str(user_path), "exists": user_exists, "keys": user_keys},
            "project_builder_env": {
                "path": str(project_path), "exists": project_exists, "keys": project_keys,
            },
            "engines_lock": {"path": lock_path, "exists": _exists(lock_path)},
            "seat_repo": {"path": seat or "", "exists": _exists(seat or "")},
            "model_directories": {
                "models": _path_rows(models_value),
                "store": _path_rows(store_value),
            },
            "download_dir": download or None,
            "refuse": _path_rows(refuse_value),
            "install": install,
            "switch": switch,
            "catalog_error": catalog_error,
            "env_errors": chain["env_errors"],
        },
        "engines": engines,
        "models": {
            "note": (
                "profiled models are suggestions and are not downloaded here. "
                "local-build.sh models lists them. "
                "local-build.sh fetch <profile> without --yes prints its plan."
            ),
            "commands": [
                "local-build.sh models",
                "local-build.sh fetch <profile>",
            ],
        },
        "opencode": opencode,
        "choices": choices_out,
        "actions": actions,
        "package_commands": _package_commands(info, tools),
    }


def _render(plan: dict, *, include_unchanged: bool = True) -> str:
    host = plan["host"]
    lines = [
        "setup plan",
        "host:",
        f"  distribution: {host['id']}",
        f"  version: {host['version']}",
        f"  kernel: {host['kernel']}",
        f"  root: {'yes' if host['root'] else 'no'}",
        "card:",
    ]
    card = plan["card"]
    if card["matches"]:
        for match in card["matches"]:
            if match.get("size_unverified"):
                lines.append(
                    f"  row: {match['id']} pci {match['pci']} bdf {match['bdf']} "
                    "size unverified"
                )
            else:
                lines.append(
                    f"  row: {match['id']} pci {match['pci']} bdf {match['bdf']} "
                    f"vram_gib {match['vram_gib']}"
                )
    if card["gap"]:
        lines.append(f"  {card['gap']}")
    if card.get("next"):
        lines.append(f"  {card['next']}")
    lines.append(f"  A770B_CARD: {card['named_card']}")
    if card["unverified"]:
        lines.append("  unverified: " + ", ".join(card["unverified"]))
    if card["overlay_error"]:
        lines.append(f"  overlay: {card['overlay_error']}")
    dri = card["dri"]
    lines.append(
        "  dri cards: " + (", ".join(dri["cards"]) if dri["cards"] else "none")
        + f" ({dri['path']})"
    )
    lines.append(
        "  dri renders: " + (", ".join(dri["renders"]) if dri["renders"] else "none")
    )
    for name, gid in card["groups"].items():
        lines.append(f"  group {name}: {gid if gid else 'missing'}")
    lines.append("tools:")
    for name, row in plan["tools"].items():
        if not row["present"]:
            lines.append(f"  {name}: missing")
            continue
        extra = ""
        if name == "uv" and row.get("meets_minimum") is False:
            extra = f" (needs >= {uv_min_text()})"
        version = row["version"] if row["version"] else "version not reported"
        lines.append(f"  {name}: present {version}{extra}")
    config = plan["config"]
    lines.append("config:")
    for label, key in (
        ("user builder.env", "user_builder_env"),
        ("project builder.env", "project_builder_env"),
    ):
        row = config[key]
        state = "present" if row["exists"] else "absent"
        keys = ", ".join(row["keys"]) if row["keys"] else "none"
        lines.append(f"  {label}: {state} {row['path']}")
        lines.append(f"  keys: {keys}")
    lock = config["engines_lock"]
    lines.append(
        f"  engines.lock.json: {'present' if lock['exists'] else 'absent'} {lock['path']}"
    )
    seat = config["seat_repo"]
    lines.append(f"  seat repo: {'present' if seat['exists'] else 'absent'} {seat['path']}")
    lines.append("  model directories:")
    for row in config["model_directories"]["models"]:
        lines.append(f"    models: {'present' if row['exists'] else 'absent'} {row['path']}")
    if not config["model_directories"]["models"]:
        lines.append("    models: none")
    for row in config["model_directories"]["store"]:
        lines.append(f"    store: {'present' if row['exists'] else 'absent'} {row['path']}")
    if not config["model_directories"]["store"]:
        lines.append("    store: none")
    lines.append(f"  install: {config['install']}")
    lines.append(f"  {config['switch']}")
    for env_err in config.get("env_errors") or []:
        lines.append(f"  gap: {env_err}")
    opencode = plan["opencode"]
    lines.append("opencode:")
    lines.append(f"  state: {opencode['state']}")
    if opencode["version"]:
        lines.append(f"  version: {opencode['version']}")
    lines.append(f"  install: {opencode['install_command']}")
    pin = opencode["pin"]
    if pin and not opencode["state"].startswith("OpenCode 1 is already selected"):
        lines.append(f"  would download: {pin['name']}")
        lines.append(f"  from: {pin['url']}")
        lines.append(f"  sha256: {pin['sha256']}")
        lines.append(f"  {pin['size']}")
        lines.append(f"  destination: {pin['destination']}")
    lines.append("engines:")
    lines.append(
        "  This project publishes no images. Images are built on this host from public bases."
    )
    if plan["config"]["catalog_error"]:
        lines.append(f"  {plan['config']['catalog_error']}")
    elif plan["choices"]["engines_preselected"]:
        lines.append("  chosen: " + ", ".join(plan["choices"]["engines"]))
    else:
        lines.append(
            "  none preselected. Choices: " + ", ".join(plan["choices"]["engines"])
        )
    header = None
    for report in plan["engines"]:
        listed = (report.get("list") or "").splitlines()
        if listed and listed[0].startswith("Engines (data="):
            header = listed[0]
            break
    if header:
        lines.append(f"  {header}")
    for report in plan["engines"]:
        lines.append(f"  recipe: {report['name']}")
        if report["size"]:
            lines.append(f"    {report['size']}")
        if report["plan"]:
            for row in report["plan"].splitlines():
                lines.append(f"    {row}")
        if report["plan_error"]:
            lines.append(f"    plan error: {report['plan_error']}")
        listed = (report.get("list") or "").splitlines()
        if listed and listed[0].startswith("Engines (data="):
            listed = listed[1:]
        for row in listed:
            lines.append(f"    {row}")
        if report["list_error"]:
            lines.append(f"    list error: {report['list_error']}")
    lines.append("models:")
    lines.append(f"  {plan['models']['note']}")
    for command in plan["models"]["commands"]:
        lines.append(f"  {command}")
    lines.append("package commands:")
    lines.extend(f"  {line}" for line in plan["package_commands"])
    lines.append("actions:")
    for action in plan["actions"]:
        lines.append(f"  {action['n']}. {action['kind']}: {action['text']}")
    if include_unchanged:
        lines.append(plan["choices"]["unchanged"])
    return "\n".join(lines) + "\n"


def _known_engines() -> tuple[set[str], str | None]:
    recipes, error = _catalog_recipes()
    return set(recipes), error


def _parse(argv: list[str]) -> dict:
    parsed = {
        "plan": False,
        "apply": False,
        "yes": False,
        "json": False,
        "engines": [],
        "engines_preselected": False,
        "models": [],
        "models_flag": False,
        "store": [],
        "store_flag": False,
        "download_dir": None,
        "download_flag": False,
        "refuse": [],
        "refuse_flag": False,
        "seat_repo": None,
        "seat_flag": False,
    }
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("--plan", "--apply", "--yes", "--json"):
            if arg == "--plan":
                parsed["plan"] = True
            elif arg == "--apply":
                parsed["apply"] = True
            elif arg == "--yes":
                parsed["yes"] = True
            else:
                parsed["json"] = True
            index += 1
            continue
        if arg not in _VALUE_FLAGS:
            raise PlanError(arg, "unknown flag" if arg.startswith("--") else "unknown argument")
        already = {
            "--engines": parsed["engines_preselected"],
            "--models": parsed["models_flag"],
            "--store": parsed["store_flag"],
            "--download-dir": parsed["download_flag"],
            "--refuse": parsed["refuse_flag"],
            "--seat-repo": parsed["seat_flag"],
        }
        if already[arg]:
            raise PlanError(arg, "repeated")
        if index + 1 >= len(argv) or argv[index + 1].startswith("--") or argv[index + 1] == "":
            raise PlanError(arg, "empty value")
        value = argv[index + 1]
        index += 2
        if arg == "--engines":
            names, error = _known_engines()
            if error:
                raise PlanError(arg, error)
            parts = [part.strip() for part in value.split(",")]
            if not parts or any(part == "" for part in parts):
                raise PlanError(arg, "empty value")
            for part in parts:
                if part not in names:
                    raise PlanError(arg, f"{part} is not in config/engines.json")
            chosen: list[str] = []
            for part in parts:
                if part not in chosen:
                    chosen.append(part)
            parsed["engines"] = chosen
            parsed["engines_preselected"] = True
            continue
        if arg in _PATH_LIST_FLAGS:
            paths = model_resolve.split_dirs(value)
            if not paths:
                raise PlanError(arg, "empty value")
            for path in paths:
                if not os.path.isabs(path):
                    raise PlanError(arg, f"path must be absolute: {path}")
            if arg == "--models":
                parsed["models"] = paths
                parsed["models_flag"] = True
            elif arg == "--store":
                parsed["store"] = paths
                parsed["store_flag"] = True
            else:
                parsed["refuse"] = paths
                parsed["refuse_flag"] = True
            continue
        if ":" in value or not os.path.isabs(value):
            if not os.path.isabs(value):
                raise PlanError(arg, f"path must be absolute: {value}")
            raise PlanError(arg, "path must be one absolute path")
        if arg == "--download-dir":
            parsed["download_dir"] = value
            parsed["download_flag"] = True
        else:
            parsed["seat_repo"] = value
            parsed["seat_flag"] = True
    if parsed["plan"] and parsed["apply"]:
        raise PlanError("--plan", "cannot be combined with --apply")
    if parsed["yes"] and not parsed["apply"]:
        raise PlanError("--yes", "requires --apply")
    return parsed


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    try:
        parsed = _parse(argv)
    except PlanError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if parsed["apply"]:
        import setup_apply

        return setup_apply.run(parsed)
    plan = build_plan(parsed)
    if parsed["json"]:
        print(json.dumps(plan, indent=2))
    else:
        sys.stdout.write(_render(plan))
    return 0


if __name__ == "__main__":
    sys.exit(main())
