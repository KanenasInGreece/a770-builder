#!/usr/bin/env python3
"""The one reader of config/cards.json and the optional local card overlay.

Shipped card ids keep the shipped record. The overlay is
${XDG_CONFIG_HOME:-~/.config}/a770-builder/cards.local.json, untrusted input.
A770B_CARDS_FILE, when set, is the shell's whole card file and is not merged;
vram.py does not read that variable. This command also detects a discrete Arc
device and prints a cap proposal. It writes nothing.
"""

import argparse
import copy
import errno
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path

# A local card id has to be a registry file name: a letter, then letters, digits, hyphens.
CARD_ID_RE = re.compile(r"[a-z][a-z0-9-]*\Z")
PCI_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{4}\Z")
# The overlay is a few card records. A larger file is refused so the cap path
# does not parse an unbounded document.
LOCAL_OVERLAY_MAX_BYTES = 65536
LOCAL_OVERLAY_MAX_CARDS = 32
# A card field is a short token pasted into a shell assignment. A longer value is refused.
LOCAL_FIELD_MAX_CHARS = 256
LOCAL_CARD_KEYS = frozenset({
    "pci", "vram_gib", "gpu_match", "vk_device_select", "oneapi_selector",
    "role", "generation", "xmx",
})
LOCAL_REQUIRED_KEYS = frozenset({
    "pci", "vram_gib", "gpu_match", "vk_device_select", "oneapi_selector",
})
LOCAL_ROLES = frozenset({"builder", "encoder"})

# Discrete Arc: Intel VGA (0x0300) or other display (0x0380). The low byte is
# the programming interface and is not part of the class test.
PCI_VENDOR_INTEL = 0x8086
PCI_CLASS_MASK = 0xFFFF00
PCI_CLASS_VGA = 0x030000
PCI_CLASS_DISPLAY = 0x038000
INTEGRATED_GRAPHICS_BDF = "0000:00:02.0"
# Tile and drm nodes sit a few directories under the PCI device.
SYSFS_WALK_MAX_DEPTH = 6
VRAM_SOURCE_MEM_INFO = "mem_info_vram_total"
VRAM_SOURCE_NVTOP = "nvtop"
# A lone nvtop row with no bus id is used only when it is the only Intel-named row.
_INTEL_NVTOP_NAME = re.compile(r"(?:intel|(?<![a-z])arc(?![a-z]))")

# Cap proposal for a card that is not shipped. Each name is one term of the formula.
HEADROOM_FLOOR_GIB = Decimal("0.7")
HEADROOM_FRACTION = Decimal("0.10")
PROPOSAL_STEP_GIB = Decimal("0.1")
GIB = Decimal(1024 ** 3)

SHELL_FIELDS = (
    ("_a770b_row_vk", "vk_device_select"),
    ("_a770b_row_gpu", "gpu_match"),
    ("_a770b_row_vram", "vram_gib"),
    ("_a770b_row_oneapi", "oneapi_selector"),
)


class CardsError(Exception):
    """The local overlay cannot be used. The message names the file and the fix."""


class CardSet:
    """Shipped cards plus any local cards whose ids are not shipped."""

    def __init__(self, cards, shipped_ids, local_path):
        self.cards = cards
        self.shipped_ids = frozenset(shipped_ids)
        self.local_path = local_path

    def document(self):
        return {"schema": 1, "cards": self.cards}


def shipped_cards_path(project) -> Path:
    return Path(project) / "config" / "cards.json"


def local_cards_path(config_home=None) -> Path:
    """The overlay path. config_home set, else an absolute XDG_CONFIG_HOME, else ~/.config.

    A relative XDG_CONFIG_HOME is unset, as the XDG base dir spec requires an absolute path.
    """
    if config_home is None:
        raw = os.environ.get("XDG_CONFIG_HOME") or ""
        if raw and Path(raw).is_absolute():
            config_home = raw
        else:
            config_home = str(Path.home() / ".config")
    return Path(config_home) / "a770-builder" / "cards.local.json"


def _loose_cards(path) -> tuple[dict, Exception | None]:
    """The shipped file, parsed as it is today. A read failure leaves no cards."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {}, exc
    cards = data.get("cards", {}) if isinstance(data, dict) else {}
    if not isinstance(cards, dict):
        return {}, None
    return cards, None


def _reject(path, problem, fix) -> None:
    raise CardsError(f"{path}: {problem}. Fix: {fix}.")


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise CardsError(key)
        out[key] = value
    return out


def _field_text(path, card, key, value) -> str:
    if not isinstance(value, str) or not value:
        _reject(path, f"card {card!r} field {key} must be a non-empty string",
                f"set {key} to a short string")
    if len(value) > LOCAL_FIELD_MAX_CHARS:
        _reject(path, f"card {card!r} field {key} is longer than {LOCAL_FIELD_MAX_CHARS} characters",
                f"shorten {key}")
    if any(ord(char) < 32 or char == "\x7f" for char in value):
        _reject(path, f"card {card!r} field {key} contains a control character",
                f"remove the control character from {key}")
    return value


def _validate_local(path, data, shipped: dict) -> dict:
    """Return local cards that are safe to add. A shipped id is not returned."""
    if not isinstance(data, dict):
        _reject(path, "the file is not a JSON object",
                'write {"schema": 1, "cards": {...}}, or delete the file')
    extra = set(data) - {"schema", "cards"}
    if extra:
        _reject(path, f"unknown top-level key {sorted(extra)[0]!r}",
                'keep only "schema" and "cards"')
    if data.get("schema") != 1:
        _reject(path, "schema must be 1", 'set "schema" to 1')
    raw = data.get("cards")
    if not isinstance(raw, dict):
        _reject(path, '"cards" must be an object', 'set "cards" to an object of card ids')
    if len(raw) > LOCAL_OVERLAY_MAX_CARDS:
        _reject(path, f'"cards" has more than {LOCAL_OVERLAY_MAX_CARDS} entries',
                "keep only the cards in this machine")
    shipped_pci = {}
    shipped_match = {}
    for sid, row in shipped.items():
        if isinstance(row, dict):
            pci = row.get("pci")
            if isinstance(pci, str):
                shipped_pci[pci.lower()] = sid
            match = row.get("gpu_match")
            if isinstance(match, str) and match:
                shipped_match[match] = sid
    accepted = {}
    seen_pci = {}
    seen_match = {}
    for card, row in raw.items():
        if not isinstance(card, str) or not CARD_ID_RE.fullmatch(card):
            _reject(path, f"card id {card!r} is not a card id",
                    "use lower-case letters, digits and hyphens, starting with a letter")
        if card in shipped:
            # The shipped record wins whole. Local fields are not merged in.
            continue
        if not isinstance(row, dict):
            _reject(path, f"card {card!r} must be an object", f"set {card} to an object of fields")
        unknown = set(row) - LOCAL_CARD_KEYS
        if unknown:
            _reject(path, f"card {card!r} has unknown field {sorted(unknown)[0]!r}",
                    "remove it; the fields are " + ", ".join(sorted(LOCAL_CARD_KEYS)))
        missing = LOCAL_REQUIRED_KEYS - set(row)
        if missing:
            _reject(path, f"card {card!r} is missing {sorted(missing)[0]}",
                    f"add {sorted(missing)[0]}")
        pci = _field_text(path, card, "pci", row["pci"]).lower()
        if not PCI_RE.fullmatch(pci):
            _reject(path, f"card {card!r} pci {row['pci']!r} is not vendor:device",
                    "set pci to four hex digits, a colon, and four hex digits")
        if pci in shipped_pci:
            other = shipped_pci[pci]
            _reject(
                path,
                f"card {card!r} reuses PCI {pci} of shipped card {other!r}",
                f"remove {card!r}. A second id on that PCI would set a different "
                "vram_gib for the same device and weaken the VRAM cap check",
            )
        if pci in seen_pci:
            _reject(path, f"card {card!r} reuses PCI {pci} of local card {seen_pci[pci]!r}",
                    f"keep only one local card on PCI {pci}")
        match = _field_text(path, card, "gpu_match", row["gpu_match"])
        if match in shipped_match:
            other = shipped_match[match]
            _reject(
                path,
                f"card {card!r} reuses gpu_match {match!r} of shipped card {other!r}",
                f"remove {card!r} or set a different gpu_match. The same match selects "
                "the shipped device, so a different vram_gib would weaken the percentage fallback",
            )
        if match in seen_match:
            _reject(path, f"card {card!r} reuses gpu_match {match!r} of local card {seen_match[match]!r}",
                    "keep a gpu_match that names one card")
        vram = row["vram_gib"]
        if isinstance(vram, bool) or not isinstance(vram, (int, float)):
            _reject(path, f"card {card!r} vram_gib must be a positive number",
                    "set vram_gib to the card's dedicated GiB")
        try:
            as_float = float(vram)
        except (OverflowError, ValueError):
            _reject(path, f"card {card!r} vram_gib must be a finite number",
                    "set vram_gib to the card's dedicated GiB")
        if as_float == float("inf"):
            _reject(path, f"card {card!r} vram_gib must be a finite number",
                    "set vram_gib to the card's dedicated GiB")
        if not (as_float > 0):
            _reject(path, f"card {card!r} vram_gib must be a positive number",
                    "set vram_gib to the card's dedicated GiB")
        try:
            stored_vram = int(vram) if isinstance(vram, int) or as_float.is_integer() else as_float
        except OverflowError:
            _reject(path, f"card {card!r} vram_gib must be a finite number",
                    "set vram_gib to the card's dedicated GiB")
        role = row.get("role", "builder")
        if role not in LOCAL_ROLES:
            _reject(path, f"card {card!r} role {role!r} is not builder or encoder",
                    'set role to "builder" or "encoder"')
        vk = _field_text(path, card, "vk_device_select", row["vk_device_select"])
        if vk.lower() != f"{pci}!":
            _reject(
                path,
                f"card {card!r} vk_device_select {vk!r} is not {pci}!",
                f"set vk_device_select to {pci}! so this card cannot bind a shipped device",
            )
        oneapi = _field_text(path, card, "oneapi_selector", row["oneapi_selector"])
        for shipped_id, other in shipped_pci.items():
            if shipped_id in oneapi.lower():
                _reject(
                    path,
                    f"card {card!r} oneapi_selector {oneapi!r} names shipped PCI {shipped_id} of {other!r}",
                    "set oneapi_selector to a value that does not contain a shipped PCI id",
                )
        if "generation" in row:
            _field_text(path, card, "generation", row["generation"])
        if "xmx" in row:
            xmx = row["xmx"]
            if not isinstance(xmx, list) or not xmx or not all(isinstance(item, str) and item for item in xmx):
                _reject(path, f"card {card!r} xmx must be a non-empty list of strings",
                        "set xmx to a list of format names, or remove it")
        cleaned = {
            "pci": pci,
            "vram_gib": stored_vram,
            "gpu_match": match,
            "vk_device_select": vk,
            "oneapi_selector": oneapi,
            "role": role,
        }
        if "generation" in row:
            cleaned["generation"] = row["generation"]
        if "xmx" in row:
            cleaned["xmx"] = list(row["xmx"])
        accepted[card] = cleaned
        seen_pci[pci] = card
        seen_match[match] = card
    return accepted


def _read_local_bytes(path: Path) -> bytes:
    """Read a regular overlay file. O_NOFOLLOW refuses a symlink swapped in before the read."""
    if path.is_symlink():
        _reject(path, "the overlay is a symlink", "replace it with a regular JSON file")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            _reject(path, "the overlay is a symlink", "replace it with a regular JSON file")
        _reject(path, f"cannot read the overlay ({exc.strerror})",
                "restore a readable JSON file, or delete it")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            _reject(path, "the overlay is not a regular file",
                    "replace it with a regular JSON file, or delete it")
        blob = bytearray()
        while len(blob) <= LOCAL_OVERLAY_MAX_BYTES:
            chunk = os.read(fd, LOCAL_OVERLAY_MAX_BYTES + 1 - len(blob))
            if not chunk:
                break
            blob += chunk
    except OSError as exc:
        _reject(path, f"cannot read the overlay ({exc.strerror})",
                "restore a readable JSON file, or delete it")
    finally:
        os.close(fd)
    return bytes(blob)


def _read_local(path: Path, shipped: dict) -> dict:
    blob = _read_local_bytes(path)
    if len(blob) > LOCAL_OVERLAY_MAX_BYTES:
        _reject(path, f"the overlay is larger than {LOCAL_OVERLAY_MAX_BYTES} bytes",
                "keep only card records, or delete the file")
    try:
        text = blob.decode("utf-8")
    except UnicodeError:
        _reject(path, "the overlay is not UTF-8", "write the file as UTF-8 JSON, or delete it")
    try:
        data = json.loads(text, object_pairs_hook=_pairs)
    except CardsError as exc:
        _reject(path, f"duplicate key {exc.args[0]!r}", "keep each key once")
    except json.JSONDecodeError as exc:
        _reject(path, f"not valid JSON ({exc.msg})",
                'write {"schema": 1, "cards": {...}}, or delete the file')
    return _validate_local(path, data, shipped)


def load_card_set(shipped_file, *, include_local=True, local_file=None, config_home=None) -> CardSet:
    """Shipped cards, plus the overlay unless include_local is false.

    local_file, when set, is the overlay path and XDG_CONFIG_HOME is not read.
    A missing overlay is not an error. A malformed one raises CardsError.
    An unreadable shipped file yields no cards and does not apply the overlay.
    """
    shipped, err = _loose_cards(shipped_file)
    if err is not None:
        return CardSet({}, frozenset(), None)
    if not include_local:
        return CardSet(shipped, set(shipped), None)
    path = Path(local_file) if local_file is not None else local_cards_path(config_home)
    if not path.exists() and not path.is_symlink():
        return CardSet(shipped, set(shipped), None)
    extra = _read_local(path, shipped)
    merged = copy.deepcopy(shipped)
    for card in sorted(extra):
        merged[card] = extra[card]
    return CardSet(merged, set(shipped), path)


def known_ids(shipped_file, *, include_local=True, config_home=None) -> set[str]:
    return set(load_card_set(shipped_file, include_local=include_local, config_home=config_home).cards)


def merged_document(project, *, config_home=None, local_file=None) -> dict:
    """The cards document qualify copies into its scratch tree."""
    found = load_card_set(shipped_cards_path(project), config_home=config_home, local_file=local_file)
    return found.document()


def _builder_names(cards: dict) -> list[str]:
    names = []
    for card, row in cards.items():
        role = "builder"
        if isinstance(row, dict):
            role = row.get("role", "builder")
        if role == "builder":
            names.append(card)
    return sorted(names)


def non_builder_role_message(card: str, role: str, known: str) -> str:
    """The sentence env.sh prints when the named card is not a builder.

    The caller adds the stop mark. The text stays here so setup and the shell
    cannot drift apart.
    """
    return (
        f"A770B_CARD '{card}' has role '{role}' "
        f"(must be a card with role 'builder': {known})"
    )


def named_card_refusal(project, card, role_override, cards_file=None, config_home=None) -> str | None:
    """Sentence when `card` is a known row whose effective role is not builder.

    An empty name, an unknown id, or an unreadable cards file returns None.
    Those cases keep today's plan and apply behaviour.
    """
    if not card:
        return None
    if cards_file:
        try:
            data = json.loads(Path(cards_file).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        raw = data.get("cards", {}) if isinstance(data, dict) else {}
        cards = raw if isinstance(raw, dict) else {}
    else:
        try:
            cards = load_card_set(shipped_cards_path(project), config_home=config_home).cards
        except CardsError:
            return None
    row = cards.get(card)
    if not isinstance(row, dict):
        return None
    role = role_override or row.get("role", "builder")
    if role == "builder":
        return None
    return non_builder_role_message(card, str(role), ", ".join(_builder_names(cards)))


def _shell_lines(path, card, command, role_override, cards: dict) -> int:
    """Print the shell assignments env.sh evals. Exit 2 leaves them unset."""
    known = ", ".join(_builder_names(cards))
    if card not in cards:
        if command != "doctor":
            print(f"⛔ A770B_CARD '{card}' is not known (must be one of: {known})", file=sys.stderr)
        return 2
    row = cards[card] if isinstance(cards[card], dict) else {}
    role = role_override or row.get("role", "builder")
    if role != "builder":
        if command != "doctor":
            print(f"⛔ {non_builder_role_message(card, role, known)}", file=sys.stderr)
        return 2
    for name, key in SHELL_FIELDS:
        value = str(row.get(key) or "")
        if any(char == "\0" or "\ud800" <= char <= "\udfff" for char in value):
            print(
                f"⛔ cards file {path}: {card}.{key} holds a NUL character or an unpaired surrogate",
                file=sys.stderr,
            )
            return 2
        print(f"{name}={shlex.quote(value)}")
    return 0


def shell_row(project, card, command, role_override, cards_file=None, config_home=None) -> int:
    """env.sh's card lookup. --cards-file replaces the merge, as A770B_CARDS_FILE does today."""
    if cards_file:
        try:
            data = json.loads(Path(cards_file).read_text(encoding="utf-8"))
        except Exception as exc:
            if command != "doctor":
                print(f"⛔ cannot read cards file {cards_file}: {exc}", file=sys.stderr)
            return 2
        cards = data.get("cards", {}) if isinstance(data, dict) else {}
        if not isinstance(cards, dict):
            cards = {}
        return _shell_lines(cards_file, card, command, role_override, cards)
    path = shipped_cards_path(project)
    # Probe the shipped file with the same reader env.sh used, so a missing or
    # invalid file still prints "cannot read cards file" rather than "not known".
    try:
        json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:
        if command != "doctor":
            print(f"⛔ cannot read cards file {path}: {exc}", file=sys.stderr)
        return 2
    try:
        found = load_card_set(path, config_home=config_home)
    except CardsError as exc:
        if command != "doctor":
            print(f"⛔ {exc}", file=sys.stderr)
        return 2
    return _shell_lines(path, card, command, role_override, found.cards)


def builder_names(project, cards_file=None, config_home=None) -> str:
    """One stdout line: builder ids, or error:<message>. A bad --cards-file stays an empty line."""
    if cards_file:
        try:
            data = json.loads(Path(cards_file).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return ""
        cards = data.get("cards", {}) if isinstance(data, dict) else {}
        if not isinstance(cards, dict):
            return ""
        return ", ".join(_builder_names(cards))
    try:
        found = load_card_set(shipped_cards_path(project), config_home=config_home)
    except CardsError as exc:
        return f"error:{exc}"
    return ", ".join(_builder_names(found.cards))


def accepts_builder(project, card, role_override, cards_file=None, config_home=None) -> bool:
    if cards_file:
        try:
            data = json.loads(Path(cards_file).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
        cards = data.get("cards", {}) if isinstance(data, dict) else {}
    else:
        try:
            cards = load_card_set(shipped_cards_path(project), config_home=config_home).cards
        except CardsError:
            return False
    if not isinstance(cards, dict) or card not in cards or not isinstance(cards[card], dict):
        return False
    role = role_override or cards[card].get("role", "builder")
    return role == "builder"


def _hex_file(path: Path):
    try:
        return int(path.read_text(encoding="ascii").strip(), 16)
    except (OSError, ValueError):
        return None


def _mem_info_bytes(device: Path):
    """Sum of mem_info_vram_total at the shallowest depth it appears, or None."""
    found = []
    root = device.resolve()
    for dirpath, dirnames, filenames in os.walk(device, followlinks=False):
        current = Path(dirpath)
        try:
            depth = len(current.resolve().relative_to(root).parts)
        except ValueError:
            dirnames.clear()
            continue
        if depth > SYSFS_WALK_MAX_DEPTH:
            dirnames.clear()
            continue
        dirnames[:] = [name for name in dirnames if not (current / name).is_symlink()]
        if "mem_info_vram_total" not in filenames:
            continue
        path = current / "mem_info_vram_total"
        if path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="ascii").strip()
            found.append((depth, int(text)))
        except (OSError, ValueError):
            continue
    if not found:
        return None
    shallow = min(depth for depth, _size in found)
    return sum(size for depth, size in found if depth == shallow)


def _nvtop_names_intel(device: dict) -> bool:
    """True when the nvtop name is an Intel device. A family token alone is not required."""
    name = device.get("device_name")
    if not isinstance(name, str) or not name:
        return False
    return _INTEL_NVTOP_NAME.search(name.lower()) is not None


def _nvtop_total(device: dict):
    raw = device.get("mem_total")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _nvtop_bdf(device: dict):
    for key in ("bdf", "pci_bdf", "bus_id"):
        value = device.get(key)
        if isinstance(value, str) and value:
            return value.lower()
    return None


def detect_discrete_arc(pci_root, nvtop_devices=None) -> dict:
    """Read-only discrete Arc devices under a sysfs pci/devices tree.

    The size is mem_info_vram_total, else nvtop mem_total. The PCI BAR is not read
    and is not a size. Without either size the device stays unverified. A nvtop
    row with no bus id is used only when it is the only Intel-named row and no
    Intel display device sits at the integrated address. No sudo.
    """
    root = Path(pci_root)
    devices = list(nvtop_devices or [])
    used_nvtop = set()
    verified = []
    unverified = []
    integrated_display = False
    try:
        names = sorted(os.listdir(root))
    except OSError:
        names = []
    pending = []
    for name in names:
        if name.lower() == INTEGRATED_GRAPHICS_BDF:
            # The integrated device is not a discrete card. Its class is recorded
            # so a lone nvtop row is not treated as this card's size.
            vendor = _hex_file((root / name) / "vendor")
            class_code = _hex_file((root / name) / "class")
            if vendor == PCI_VENDOR_INTEL and class_code is not None:
                masked = class_code & PCI_CLASS_MASK
                if masked in (PCI_CLASS_VGA, PCI_CLASS_DISPLAY):
                    integrated_display = True
            continue
        device = root / name
        vendor = _hex_file(device / "vendor")
        class_code = _hex_file(device / "class")
        device_id = _hex_file(device / "device")
        if vendor != PCI_VENDOR_INTEL or device_id is None or class_code is None:
            continue
        masked = class_code & PCI_CLASS_MASK
        if masked not in (PCI_CLASS_VGA, PCI_CLASS_DISPLAY):
            continue
        pci = f"{vendor:04x}:{device_id:04x}"
        mem_info = _mem_info_bytes(device)
        if mem_info is not None and mem_info <= 0:
            continue
        if mem_info:
            verified.append({
                "bdf": name, "pci": pci, "vram_bytes": mem_info,
                "vram_source": VRAM_SOURCE_MEM_INFO,
            })
            continue
        matched = None
        for index, item in enumerate(devices):
            if not isinstance(item, dict):
                continue
            if _nvtop_bdf(item) == name.lower() and _nvtop_total(item):
                matched = index
                break
        if matched is not None:
            used_nvtop.add(matched)
            verified.append({
                "bdf": name, "pci": pci, "vram_bytes": _nvtop_total(devices[matched]),
                "vram_source": VRAM_SOURCE_NVTOP,
            })
            continue
        pending.append({"bdf": name, "pci": pci})
    leftover = [
        index for index, item in enumerate(devices)
        if index not in used_nvtop and isinstance(item, dict) and _nvtop_total(item)
        and _nvtop_bdf(item) is None
    ]
    # A row with no bus id is used only when it is the only Intel-named row
    # among every nvtop row. Another Intel row must not supply this card's size.
    # An Intel display device at the integrated address blocks that fallback:
    # nvtop often omits the bus id, so the leftover row would be a guess.
    intel_rows = [
        index for index, item in enumerate(devices)
        if isinstance(item, dict) and _nvtop_names_intel(item)
    ]
    lone_index = leftover[0] if len(leftover) == 1 else None
    would_lone = not used_nvtop and len(pending) == 1 and intel_rows == [lone_index]
    if would_lone and not integrated_display:
        item = pending[0]
        verified.append({
            "bdf": item["bdf"], "pci": item["pci"],
            "vram_bytes": _nvtop_total(devices[lone_index]),
            "vram_source": VRAM_SOURCE_NVTOP,
        })
    else:
        unverified.extend(item["bdf"] for item in pending)
    verified.sort(key=lambda item: item["bdf"])
    for item in verified:
        gib = Decimal(item["vram_bytes"]) / GIB
        text = format(gib, "f").rstrip("0").rstrip(".")
        item["vram_gib"] = text
    return {
        "devices": verified,
        "unverified": unverified,
        "integrated_display": integrated_display,
        "lone_row_blocked": bool(would_lone and integrated_display),
    }


def _gib(value, label) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise CardsError(f"{label} must be a number. Fix: pass a GiB quantity.")
    try:
        number = Decimal(str(value))
    except Exception as exc:
        raise CardsError(f"{label} must be a number. Fix: pass a GiB quantity.") from exc
    if not number.is_finite():
        raise CardsError(f"{label} must be finite. Fix: pass a measured GiB quantity.")
    return number


def headroom_gib(total_gib) -> Decimal:
    """max(HEADROOM_FLOOR_GIB, HEADROOM_FRACTION * total). Both terms are named above."""
    total = _gib(total_gib, "total_gib")
    return max(HEADROOM_FLOOR_GIB, HEADROOM_FRACTION * total)


def propose_cap_gib(total_gib, idle_gib, mode, display_reserve_gib=None) -> dict:
    """The local-card cap. inference omits the display reserve. Nothing is written.

    cap = floor_step(total - idle - display_reserve - headroom)
    headroom = max(HEADROOM_FLOOR_GIB, HEADROOM_FRACTION * total)
    floor_step floors to PROPOSAL_STEP_GIB.
    """
    if mode not in ("inference", "display"):
        raise CardsError("mode must be inference or display. Fix: pass one of those.")
    total = _gib(total_gib, "total_gib")
    idle = _gib(idle_gib, "idle_gib")
    if total <= 0:
        raise CardsError("total_gib must be positive. Fix: pass the card's dedicated GiB.")
    if idle < 0:
        raise CardsError("idle_gib must be zero or positive. Fix: measure idle with the server down.")
    if mode == "display":
        if display_reserve_gib is None:
            raise CardsError(
                "display mode needs display_reserve_gib. Fix: pass the GiB the display keeps."
            )
        reserve = _gib(display_reserve_gib, "display_reserve_gib")
        if reserve < 0:
            raise CardsError("display_reserve_gib must be zero or positive. Fix: pass a measured reserve.")
    else:
        reserve = Decimal(0)
        if display_reserve_gib is not None:
            given = _gib(display_reserve_gib, "display_reserve_gib")
            if given != 0:
                raise CardsError(
                    "display_reserve_gib is only a term of the display formula. "
                    "Fix: use --mode display, or omit the reserve. Zero is not a reserve."
                )
    headroom = max(HEADROOM_FLOOR_GIB, HEADROOM_FRACTION * total)
    raw = total - idle - reserve - headroom
    if raw <= 0:
        parts = f"total_gib {total} - idle_gib {idle}"
        if mode == "display":
            parts += f" - display_reserve_gib {reserve}"
        parts += f" - headroom_gib {headroom}"
        raise CardsError(
            f"the proposal is not positive ({parts}). "
            "Fix: measure again, or free idle memory."
        )
    steps = (raw / PROPOSAL_STEP_GIB).to_integral_value(rounding=ROUND_FLOOR)
    cap = steps * PROPOSAL_STEP_GIB
    if cap <= 0:
        raise CardsError(
            "the proposal floors to zero. Fix: measure again, or free idle memory."
        )
    return {
        "mode": mode,
        "total_gib": total,
        "idle_gib": idle,
        "display_reserve_gib": reserve if mode == "display" else None,
        "headroom_floor_gib": HEADROOM_FLOOR_GIB,
        "headroom_fraction": HEADROOM_FRACTION,
        "headroom_gib": headroom,
        "proposal_step_gib": PROPOSAL_STEP_GIB,
        "cap_gib": cap,
    }


def _format_gib(number: Decimal) -> str:
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _print_proposal(terms: dict) -> None:
    order = (
        "mode", "total_gib", "idle_gib", "display_reserve_gib",
        "headroom_floor_gib", "headroom_fraction", "headroom_gib",
        "proposal_step_gib", "cap_gib",
    )
    for key in order:
        value = terms[key]
        if value is None:
            continue
        text = value if isinstance(value, str) else _format_gib(value)
        print(f"{key}: {text}")


def _shipped_ids(project) -> set[str]:
    cards, _err = _loose_cards(shipped_cards_path(project))
    return set(cards)


def _nvtop_gap(devices) -> str:
    """Name the nvtop fields a size would need. An empty snapshot has neither."""
    rows = [item for item in devices if isinstance(item, dict)]
    if not rows:
        return "nvtop supplied no rows, so there is no bus id and no mem_total."
    parts = []
    if not any(_nvtop_bdf(item) for item in rows):
        parts.append("nvtop rows have no bus id.")
    if not any(_nvtop_total(item) for item in rows):
        parts.append("nvtop rows have no mem_total.")
    return " ".join(parts)


def _shipped_roles() -> dict[str, str]:
    """Card id to the role filed in config/cards.json. A missing role is builder."""
    path = Path(__file__).resolve().parents[1] / "config" / "cards.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    rows = doc.get("cards") if isinstance(doc, dict) else None
    if not isinstance(rows, dict):
        return {}
    found = {}
    for card_id, row in rows.items():
        if isinstance(row, dict):
            found[str(card_id)] = str(row.get("role") or "builder")
    return found


def _shipped_pci_to_card() -> dict[str, str]:
    """PCI id to card id from the shipped cards file. A local overlay is not consulted."""
    path = Path(__file__).resolve().parents[1] / "config" / "cards.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    rows = doc.get("cards") if isinstance(doc, dict) else None
    if not isinstance(rows, dict):
        return {}
    found = {}
    for card_id, row in rows.items():
        if isinstance(row, dict) and isinstance(row.get("pci"), str) and row["pci"]:
            found[row["pci"].lower()] = str(card_id)
    return found


def _unverified_message(
    found,
    nvtop_devices,
    pci_root=None,
    *,
    nvtop_note: str | None = None,
    cards_map: dict | None = None,
    selected_card: str = "",
    selected_role: str = "",
) -> str:
    """Say which size input is missing and the next command.

    A device whose PCI id is a known card already has a measured cap, so the
    next command is to set A770B_CARD. When a builder-role card is present
    (listed unverified or verified), only builder-role cards are advised for
    A770B_CARD and non-builder unverified devices are noted as non-builder
    cards; the set instruction is omitted only when selected_card already names
    a present builder-role card. When no builder-role card is present,
    A770B_CARD=<id> for <bdf> and A770B_CARD_ROLE=builder is advised unless both
    are already in effect (selected_card names a present non-builder card and
    selected_role == "builder"); when only the card is set, adding
    A770B_CARD_ROLE=builder is advised. propose refuses known ids. An unknown
    PCI id still names propose. Sysfs shows the vendor, the class and the
    address without raised privileges. It does not show the dedicated size once
    mem_info_vram_total is absent, and a nvtop row with no bus id cannot be tied
    to one device while the integrated display device is present. The PCI BAR is
    not a size. Optional nvtop_note, cards_map, selected_card, and selected_role
    allow callers that do not run nvtop or that merge local cards to supply
    their own context.
    """
    listed = ", ".join(found["unverified"])
    parts = [
        f"dedicated VRAM size was not verified for {listed}.",
        "mem_info_vram_total is missing.",
    ]
    if nvtop_note is not None:
        gap = nvtop_note
    elif nvtop_devices is None:
        gap = "nvtop was not read."
    else:
        gap = _nvtop_gap(nvtop_devices)
    if gap:
        parts.append(gap)
    if found.get("integrated_display"):
        # Named whenever the device is present. A bus-id-less nvtop row is a guess
        # once that display device exists, even when the row also lacks mem_total.
        parts.append(
            "an Intel display device at 0000:00:02.0 is present, "
            "so a lone nvtop row is not used."
        )
    parts.append("The PCI BAR is not read and is not a size.")
    if cards_map is not None:
        pci_to_card = {
            str(row["pci"]).lower(): str(cid)
            for cid, row in cards_map.items()
            if isinstance(row, dict) and isinstance(row.get("pci"), str) and row["pci"]
        }
        roles = {
            str(cid): str(row.get("role") or "builder")
            for cid, row in cards_map.items()
            if isinstance(row, dict)
        }
    else:
        pci_to_card = _shipped_pci_to_card()
        roles = _shipped_roles()
    verified_builders: list[tuple[str, str]] = []
    verified_non_builder_ids: set[str] = set()
    for dev in found.get("devices") or []:
        dev_pci = str(dev.get("pci") or "").lower()
        dev_card = pci_to_card.get(dev_pci)
        if dev_card:
            if roles.get(dev_card, "builder") == "builder":
                verified_builders.append((dev_card, str(dev.get("bdf") or "")))
            else:
                verified_non_builder_ids.add(dev_card)
    known_unverified: list[tuple[str, str, str]] = []
    unknown = False
    root = Path(pci_root) if pci_root else None
    for bdf in found.get("unverified") or []:
        if root is None:
            unknown = True
            continue
        vendor = _hex_file(root / bdf / "vendor")
        device_id = _hex_file(root / bdf / "device")
        if vendor is None or device_id is None:
            unknown = True
            continue
        card_id = pci_to_card.get(f"{vendor:04x}:{device_id:04x}")
        if not card_id:
            unknown = True
            continue
        known_unverified.append((card_id, bdf, roles.get(card_id, "builder")))
    builders = [item for item in known_unverified if item[2] == "builder"]
    non_builders = [item for item in known_unverified if item[2] != "builder"]
    builder_card_ids = {card_id for card_id, _bdf, _role in builders} | {
        card_id for card_id, _bdf in verified_builders
    }
    non_builder_card_ids = {
        card_id for card_id, _bdf, _role in non_builders
    } | verified_non_builder_ids
    if known_unverified:
        if builder_card_ids:
            for card_id, bdf, role in non_builders:
                parts.append(f"{card_id} at {bdf} has role {role} and is not a builder card.")
            if not (bool(selected_card) and selected_card in builder_card_ids):
                targets = (
                    [(card_id, bdf) for card_id, bdf, _role in builders]
                    or verified_builders
                )
                for card_id, bdf in targets:
                    if bdf:
                        parts.append(f"Next: set A770B_CARD={card_id} for {bdf}.")
                    else:
                        parts.append(f"Next: set A770B_CARD={card_id}.")
        else:
            if bool(selected_card) and selected_card in non_builder_card_ids:
                if selected_role != "builder":
                    parts.append("Next: set A770B_CARD_ROLE=builder.")
            else:
                for card_id, bdf, _role in non_builders:
                    parts.append(
                        f"Next: set A770B_CARD={card_id} for {bdf} and A770B_CARD_ROLE=builder."
                    )
    if unknown or not known_unverified:
        parts.append(
            "Next: python3 harness/cards.py propose --card <id> --mode inference "
            "--total-gib <GiB> --idle-gib <GiB>."
        )
    return " ".join(parts)


def _cmd_detect(args) -> int:
    blob = []
    if args.nvtop_json:
        try:
            parsed = json.loads(Path(args.nvtop_json).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            print(f"cannot read nvtop snapshot {args.nvtop_json}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(parsed, list):
            print(f"{args.nvtop_json}: nvtop snapshot must be a list. Fix: pass nvtop -s output.",
                  file=sys.stderr)
            return 2
        blob = parsed
    elif not args.no_nvtop:
        try:
            run = subprocess.run(
                ["nvtop", "-s"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
            )
        except OSError:
            run = None
        if run is not None and run.returncode == 0:
            try:
                parsed = json.loads(run.stdout)
            except json.JSONDecodeError:
                parsed = []
            if isinstance(parsed, list):
                blob = parsed
    found = detect_discrete_arc(args.pci_root, blob)
    choices = found["devices"]
    if not choices:
        if found["unverified"]:
            print(_unverified_message(found, blob, args.pci_root), file=sys.stderr)
        else:
            print(
                f"no discrete Arc card under {args.pci_root}. "
                "Fix: check the device is bound and is not the integrated graphics address.",
                file=sys.stderr,
            )
        return 2
    chosen = None
    if args.card_bdf:
        want = args.card_bdf.lower()
        chosen = next((item for item in choices if item["bdf"].lower() == want), None)
        if chosen is None:
            if want in {item.lower() for item in found["unverified"]}:
                print(
                    f"--card-bdf {args.card_bdf} has no verified VRAM size. "
                    + _unverified_message(found, blob, args.pci_root),
                    file=sys.stderr,
                )
                return 2
            listed = ", ".join(item["bdf"] for item in choices)
            print(f"--card-bdf {args.card_bdf} is not one of: {listed}. Fix: pass one of those.",
                  file=sys.stderr)
            return 2
    elif len(choices) == 1:
        chosen = choices[0]
    else:
        listed = ", ".join(item["bdf"] for item in choices)
        print(f"more than one discrete Arc card ({listed}). Fix: pass --card-bdf one of those.",
              file=sys.stderr)
        return 2
    print(json.dumps(chosen, sort_keys=True))
    return 0


def _cmd_propose(args) -> int:
    if args.card in _shipped_ids(args.project):
        print(
            f"card {args.card!r} is shipped and keeps its measured cap. "
            "Fix: propose only for a card that is not in config/cards.json.",
            file=sys.stderr,
        )
        return 2
    try:
        terms = propose_cap_gib(args.total_gib, args.idle_gib, args.mode, args.display_reserve_gib)
    except CardsError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    terms["card"] = args.card
    print(f"card: {args.card}")
    _print_proposal(terms)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Card overlay, discrete Arc detection, cap proposal")
    sub = parser.add_subparsers(dest="cmd", required=True)
    shell = sub.add_parser("shell-row")
    shell.add_argument("--project", required=True)
    shell.add_argument("--card", required=True)
    shell.add_argument("--command", default="")
    shell.add_argument("--role", default="")
    shell.add_argument("--cards-file", default="")
    names = sub.add_parser("builder-names")
    names.add_argument("--project", required=True)
    names.add_argument("--cards-file", default="")
    accept = sub.add_parser("accepts-builder")
    accept.add_argument("--project", required=True)
    accept.add_argument("--card", required=True)
    accept.add_argument("--role", default="")
    accept.add_argument("--cards-file", default="")
    detect = sub.add_parser("detect")
    detect.add_argument("--pci-root", default="/sys/bus/pci/devices")
    detect.add_argument("--card-bdf", default="")
    detect.add_argument("--nvtop-json", default="")
    detect.add_argument("--no-nvtop", action="store_true")
    propose = sub.add_parser("propose")
    propose.add_argument("--project", default=str(Path(__file__).resolve().parents[1]))
    propose.add_argument("--card", required=True)
    propose.add_argument("--mode", required=True)
    propose.add_argument("--total-gib", required=True)
    propose.add_argument("--idle-gib", required=True)
    propose.add_argument("--display-reserve-gib", default=None)
    args = parser.parse_args(argv)
    if args.cmd == "shell-row":
        return shell_row(
            args.project, args.card, args.command, args.role, args.cards_file or None,
        )
    if args.cmd == "builder-names":
        print(builder_names(args.project, args.cards_file or None))
        return 0
    if args.cmd == "accepts-builder":
        return 0 if accepts_builder(
            args.project, args.card, args.role, args.cards_file or None,
        ) else 1
    if args.cmd == "detect":
        return _cmd_detect(args)
    if args.cmd == "propose":
        return _cmd_propose(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
