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
APPLY_LINE = (
    "setup --apply is not built in this release; setup --plan prints what it would do"
)
_KEY_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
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
    """One matching quote pair, then a leading ~. The env file is not sourced."""
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    if text == "~":
        return os.environ["HOME"]
    if text.startswith("~/"):
        return os.path.join(os.environ["HOME"], text[2:])
    return text


def _strip_comment(line: str) -> str:
    out = []
    quote = ""
    for ch in line:
        if quote:
            if ch == quote:
                quote = ""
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


def _read_env_keys(path: Path) -> tuple[bool, list[str], dict[str, str]]:
    """Return exists, key names, and values used only to resolve paths."""
    if not path.is_file():
        return False, [], {}
    names: list[str] = []
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True, [], {}
    for line in text.splitlines():
        body = _strip_comment(line)
        if not body:
            continue
        match = _KEY_RE.match(body)
        if not match:
            continue
        name, raw = match.group(1), match.group(2)
        if name not in names:
            names.append(name)
        values[name] = _unquote(raw)
    return True, names, values


def _env_or_file(name: str, files: list[dict[str, str]], default: str | None) -> str | None:
    """Environment wins, then the later builder.env file, then the default."""
    if name in os.environ:
        return os.environ.get(name) or ""
    found = None
    for values in files:
        if name in values:
            found = values[name]
    if found is not None:
        return found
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
    text = cards._unverified_message({"unverified": ["0000:ff:00.0"]}, [], None)
    mark = "Next: python3 harness/cards.py propose"
    start = text.find(mark)
    if start < 0:
        return ""
    return text[start:].strip()


def _set_card_line(card_id: str, bdf: str, role: str) -> str:
    """Same shape as the detector's line for a row it already knows."""
    if role != "builder":
        return f"Next: set A770B_CARD={card_id} for {bdf} and A770B_CARD_ROLE=builder."
    return f"Next: set A770B_CARD={card_id} for {bdf}."


def _drop_propose(message: str) -> str:
    mark = "Next: python3 harness/cards.py propose"
    start = message.find(mark)
    if start < 0:
        return message
    return message[:start].rstrip()


def _card_role(rows: dict, card_id: str) -> str:
    row = rows.get(card_id)
    if isinstance(row, dict):
        return str(row.get("role") or "builder")
    return "builder"


def _named_card(rows: dict, user_values: dict[str, str]) -> str:
    """Environment, then the user builder.env. Only this key's value is named."""
    if "A770B_CARD" in os.environ:
        value = os.environ.get("A770B_CARD") or ""
    elif "A770B_CARD" in user_values:
        value = user_values.get("A770B_CARD") or ""
    else:
        value = ""
    if not value:
        return "not set"
    known = "known row" if value in rows else "not a known row"
    return f"set to {value} ({known})"


def _card(project: str, user_values: dict[str, str]) -> dict:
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
            unmatched.append(bdf)
    dri = _dri(os.environ.get(_DRI) or "/dev/dri")
    gap = None
    if unmatched:
        gap = "no discrete Arc card row matches " + ", ".join(unmatched) + "."
    elif not matches:
        gap = f"no discrete Arc card under {pci_root}."
    next_line = None
    unverified_unknown = False
    if found.get("unverified"):
        message = cards._unverified_message(found, [], pci_root)
        local_lines = []
        for bdf in found.get("unverified") or []:
            pci = _pci_id(root, bdf)
            card_id = _row_for_pci(rows, pci) if pci else None
            if card_id and card_id not in shipped_ids:
                local_lines.append(_set_card_line(card_id, bdf, _card_role(rows, card_id)))
            elif not card_id:
                unverified_unknown = True
        # The detector reads shipped rows only. A local row still gets its set line.
        if not unverified_unknown:
            message = _drop_propose(message)
        if local_lines:
            message = (message + " " + " ".join(local_lines)).strip()
        next_line = message or None
    if verified_unknown and not unverified_unknown:
        propose = _propose_sentence()
        next_line = f"{next_line} {propose}".strip() if next_line else propose or None
    return {
        "matches": matches,
        "unverified": list(found.get("unverified") or []),
        "overlay_error": overlay_error,
        "gap": gap,
        "next": next_line,
        "named_card": _named_card(rows, user_values),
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


def _opencode() -> dict:
    row = opencode_pin.asset(os.uname().sysname.lower(), os.uname().machine)
    explicit = os.environ.get("A770B_OPENCODE_BIN", "")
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
        dest = os.environ.get("A770B_OPENCODE_HOME")
        if not dest:
            dest = os.path.join(_data_home(), "a770-builder", "opencode", release or "pinned")
        pin = {
            "name": name,
            "url": url,
            "sha256": sha,
            "size": "size: not known",
            "destination": dest,
        }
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


def _install(user_exists: bool, user_keys: list[str], project_exists: bool, project_keys: list[str]):
    files = []
    if user_exists:
        files.append(user_keys)
    if project_exists:
        files.append(project_keys)
    if not files:
        return "NEW", "a later apply will write A770B_SWITCH=ask on a new install"
    if any("A770B_SWITCH" not in keys for keys in files):
        return (
            "UPGRADED",
            "a later apply will not write A770B_SWITCH=ask over an upgraded host",
        )
    return (
        "UPGRADED",
        "A770B_SWITCH is already set; a later apply will not write A770B_SWITCH=ask",
    )


def _actions(install: str, choices: dict, opencode_selected: bool) -> list[dict]:
    if choices["engines_preselected"]:
        chosen = ", ".join(choices["engines"]) or "none"
    else:
        chosen = "none chosen; no engine is preselected"
    written = ["A770B_SWITCH=ask" if install == "NEW" else "A770B_SWITCH left as it is"]
    # A value already in the environment is not a request to write the key.
    if choices["models_flag"]:
        written.append("A770B_MODELS")
    if choices["store_flag"]:
        written.append("A770B_MODEL_STORE")
    if choices["download_flag"]:
        written.append("A770B_DOWNLOAD_DIR")
    if choices["refuse_flag"]:
        written.append("A770B_REFUSE")
    if choices["seat_flag"]:
        written.append("A770B_SEAT")
    opencode = "install OpenCode with local-build.sh setup-opencode --yes"
    if opencode_selected:
        opencode += " (already selected; that command would download nothing)"
    steps = [
        ("writing", "write builder.env keys (" + ", ".join(written) + ")"),
        ("writing", "create the compose env files and the by-path directory"),
        (
            "downloading/building",
            "build or pull the chosen engines (" + chosen + "). "
            "Images are built on this host from public bases; this project publishes no images",
        ),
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
    user_exists, user_keys, user_values = _read_env_keys(user_path)
    project_exists, project_keys, project_values = _read_env_keys(project_path)
    files = [project_values, user_values]
    data = _env_or_file("A770B_DATA", files, os.path.join(os.environ["HOME"], "local-ai")) or ""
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
        refuse_value = _env_or_file("A770B_REFUSE", files, "")
    if parsed["seat_flag"]:
        seat = parsed["seat_repo"]
    else:
        seat = _env_or_file("A770B_SEAT", files, os.path.join(data, "seat") if data else None)
    install, switch = _install(user_exists, user_keys, project_exists, project_keys)
    recipes, catalog_error = _catalog_recipes()
    if parsed["engines_preselected"]:
        engine_names = list(parsed["engines"])
    else:
        engine_names = list(recipes)
    lock_path = os.path.join(data, "engines.lock.json") if data else ""
    engines = _engine_reports(engine_names, recipes, data, project) if not catalog_error else []
    opencode = _opencode()
    tools = _probe_tools()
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
        "nothing was changed; not available in this release: " + _apply_command(command_input)
    )
    actions = _actions(install, {
        **choices,
        "engines_preselected": parsed["engines_preselected"],
    }, opencode["state"].startswith("OpenCode 1 is already selected"))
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
        "card": _card(project, user_values),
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


def _render(plan: dict) -> str:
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
    lines.append(plan["choices"]["unchanged"])
    return "\n".join(lines) + "\n"


def _known_engines() -> tuple[set[str], str | None]:
    recipes, error = _catalog_recipes()
    return set(recipes), error


def _parse(argv: list[str]) -> dict:
    if any(arg == "--apply" or arg.startswith("--apply=") for arg in argv):
        print(APPLY_LINE, file=sys.stderr)
        raise SystemExit(2)
    parsed = {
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
        if arg in ("--plan", "--json"):
            if arg == "--json":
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
    return parsed


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    try:
        parsed = _parse(argv)
    except PlanError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    plan = build_plan(parsed)
    if parsed["json"]:
        print(json.dumps(plan, indent=2))
    else:
        sys.stdout.write(_render(plan))
    return 0


if __name__ == "__main__":
    sys.exit(main())
