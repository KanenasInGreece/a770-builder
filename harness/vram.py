#!/usr/bin/env python3
"""vram.py: the one reader of the builder card's VRAM.

usage: vram.py <count|used|total|free|reading> <gpu-match> <card-id> <environment-card-vram-gib>

Prints bytes, or -1 for no reading; `reading` prints "<used-bytes> <source>"; `count` prints the matching devices.
Exit 3 means a value was printed from a `nvtop -s` that exited non-zero; the shell caller then applies its pipefail
setting. The fallback below gives no reading from such a run.

nvtop's byte figures are used whenever it gives any for the card. Only when it gives none, used is the larger of
  fdinfo    the sum of drm-resident-vram0 over the readable processes' DRM clients on the card
  mem_util  nvtop's percentage plus one point (it truncates), at most 100, of the card total; it also covers processes
            this user cannot see
and total and free follow from the card total in config/cards.json. Without a usable percentage there is no reading.
Nor is there one when the fdinfo sum exceeds the percentage by more than two points of the card: the kernel may tell an
unprivileged caller that nothing is used, so such a percentage is not a device-wide figure.

The /proc root, the PCI root and the shipped cards file are constants beside this file. No argument of this command,
and nothing in the process environment, replaces those three paths, so a caller cannot point the cap check at a made-up
tree. The local overlay is read by harness/cards.py from the XDG config path and cannot replace a shipped card. A local
vram_gib is the percentage total only when exactly one PCI device carries that card's id. When mem_info_vram_total is
present, that value must not be above the file and must not be more than MEM_INFO_MATCH_GIB below it: a smaller total
would report less used memory than the percentage describes. It is refused when a shipped card's PCI device is present
and that card's gpu_match is in the nvtop name. That case needs nvtop's byte figures. nvtop's own byte figures are the
device totals and do not use the local value. A test calls the functions, or runs a copy of the harness whose constants
it rewrote.
"""
import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import cards

PROC_ROOT = "/proc"
PCI_ROOT = "/sys/bus/pci/devices"
CARDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "config", "cards.json")
# Empty: cards.py reads the XDG overlay. A copied harness may set a path for a fixture.
LOCAL_CARDS_FILE = ""
# A local total this far below mem_info_vram_total still stands. Further below, the
# percentage fallback would under-report used memory and weaken the cap.
MEM_INFO_MATCH_GIB = Decimal("0.1")
_UNITS = {"": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30}


def _devices(match):
    """(the nvtop devices whose name contains match, whether `nvtop -s` exited non-zero). Raises without JSON."""
    run = subprocess.run(["nvtop", "-s"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    return [d for d in json.loads(run.stdout) if match in d.get("device_name", "")], run.returncode != 0


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _percent(value):
    try:
        number = float(str(value).strip().rstrip("%"))
    except ValueError:
        return None
    return number if 0 <= number <= 100 else None


def _card_set(cards_file, local_file):
    """The merged card set. local_file replaces the XDG path; the shipped file stays cards_file."""
    shipped = cards_file or CARDS_FILE
    chosen = LOCAL_CARDS_FILE if local_file is None and LOCAL_CARDS_FILE else local_file
    if chosen is None:
        return cards.load_card_set(shipped)
    return cards.load_card_set(shipped, local_file=chosen)


def _bdfs_for_pci(pci_id, pci_root):
    """BDFs whose vendor:device is pci_id. Empty when the root cannot be read."""
    root = pci_root or PCI_ROOT
    want = str(pci_id).lower()
    found = []
    try:
        names = os.listdir(root)
    except (OSError, ValueError):
        return found
    for name in names:
        ids = []
        try:
            for part in ("vendor", "device"):
                with open(os.path.join(root, name, part), encoding="ascii") as fh:
                    ids.append(fh.read().strip().lower().removeprefix("0x"))
        except (OSError, ValueError):
            continue
        if ":".join(ids) == want:
            found.append(name)
    return found


def _local_percentage_refusal(found, card, device, pci_root):
    """Refuse a local percentage total that would describe a shipped device.

    A family token such as DG2 is not enough. The shipped PCI device has to be
    present as well. The message does not tell the caller to select that card.
    """
    if not card or card in found.shipped_ids:
        return None
    name = device.get("device_name", "")
    if not isinstance(name, str) or not name:
        return None
    for sid in sorted(found.shipped_ids):
        row = found.cards.get(sid)
        if not isinstance(row, dict):
            continue
        token = row.get("gpu_match")
        pci = row.get("pci")
        if not isinstance(token, str) or not token or token not in name:
            continue
        if not isinstance(pci, str) or not pci:
            continue
        if _bdfs_for_pci(pci, pci_root):
            return (
                f"local card {card} names a device that carries shipped card {sid} "
                f"PCI {pci.lower()} (gpu_match {token!r} is in the nvtop name), "
                f"so its vram_gib cannot be the cap total. "
                f"Fix: this fallback needs nvtop byte figures for that card. "
                f"A770B_ALLOW_NO_NVTOP=1 is only for a card that draws no desktop."
            )
    return None


def card_address(card, cards_file, pci_root=None, *, local_file=None):
    """The PCI address of the card's vendor:device, or None unless exactly one device carries it."""
    try:
        found = _card_set(cards_file, local_file)
        want = str(found.cards[card]["pci"]).lower()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, cards.CardsError):
        return None
    matches = _bdfs_for_pci(want, pci_root)
    return matches[0] if len(matches) == 1 else None


def fdinfo_used(pdev, proc_root=None):
    """Resident VRAM bytes of every readable DRM client on pdev, or None when no client is readable.

    A client is counted once, at the largest figure any of its fds shows. A figure for pdev that cannot be understood
    raises ValueError: skipping it would make the sum smaller.
    """
    root = proc_root or PROC_ROOT
    clients = {}
    try:
        pids = [p for p in os.listdir(root) if p.isdigit()]
    except OSError:
        return None
    for pid in pids:
        directory = os.path.join(root, pid, "fdinfo")
        try:
            fds = os.listdir(directory)
        except OSError:
            continue
        for fd in fds:
            try:
                with open(os.path.join(directory, fd), "rb") as fh:
                    text = fh.read(65536).decode("ascii", "replace")
            except OSError:
                continue
            if "drm-pdev" not in text:
                continue
            fields = dict((k.strip(), v.strip()) for k, sep, v in (line.partition(":") for line in text.splitlines()) if sep)
            if fields.get("drm-pdev") != pdev:
                continue
            if "drm-resident-vram0" not in fields:
                continue
            parts = fields["drm-resident-vram0"].split()
            unit = parts[1] if len(parts) == 2 else ""
            if len(parts) not in (1, 2) or not parts[0].isdigit() or unit not in _UNITS:
                raise ValueError(f"unrecognised drm-resident-vram0 value {fields['drm-resident-vram0']!r}")
            key = fields.get("drm-client-id") or (pid, fd)
            clients[key] = max(clients.get(key, 0), int(parts[0]) * _UNITS[unit])
    return sum(clients.values()) if clients else None


def _refuse(why):
    print(f"⛔ no VRAM reading: {why}", file=sys.stderr)


def reading(match, card, env_gib, proc_root=None, pci_root=None, cards_file=None, local_file=None):
    """{"used", "total", "free", "source"} in bytes (None = unknown) for the one device matching match, else None.

    env_gib is the environment's card total; the fallback refuses when it differs from the cards file. "failed" is
    set on byte figures from a `nvtop -s` that exited non-zero.
    """
    if not match:
        return None
    try:
        found_cards = _card_set(cards_file, local_file)
    except cards.CardsError as exc:
        _refuse(str(exc))
        return None
    devices, failed = _devices(match)
    if len(devices) != 1:
        return None
    device = devices[0]
    out = {key: _int(device.get("mem_" + key)) for key in ("used", "total", "free")}
    if any(value is not None for value in out.values()):
        out["source"] = "nvtop"
        if failed:
            out["failed"] = True
        return out
    percent = _percent(device.get("mem_util"))
    if failed or percent is None:
        return None
    local = bool(card) and card not in found_cards.shipped_ids
    if local:
        clash = _local_percentage_refusal(found_cards, card, device, pci_root)
        if clash:
            _refuse(clash)
            return None
    row = found_cards.cards.get(card)
    try:
        card_gib = float(row["vram_gib"])
        total = int(card_gib * 2**30)
    except (TypeError, ValueError, KeyError, OverflowError):
        return None
    if total <= 0:
        return None
    if env_gib:
        try:
            same = float(env_gib) == card_gib
        except ValueError:
            same = False
        if not same:
            origin = "config/cards.json" if card in found_cards.shipped_ids else str(found_cards.local_path)
            _refuse(f"A770B_CARD_VRAM_TOTAL={env_gib} differs from the {card_gib:g} GiB {origin} gives card {card}")
            return None
    address = card_address(card, cards_file or CARDS_FILE, pci_root, local_file=local_file)
    if local:
        if address is None:
            _refuse(
                f"local card {card} is not on exactly one PCI device, "
                "so its vram_gib cannot be the cap total. "
                "Fix: expose that card's vendor:device once under the PCI root."
            )
            return None
        shown = cards._mem_info_bytes(Path(pci_root or PCI_ROOT) / address)
        if isinstance(shown, int) and shown > 0:
            declared = Decimal(str(card_gib))
            shown_gib = Decimal(shown) / Decimal(2**30)
            if declared > shown_gib:
                _refuse(
                    f"local card {card} vram_gib {card_gib:g} GiB is above the {shown} bytes "
                    "mem_info_vram_total shows, so it cannot be the cap total. "
                    "Fix: set vram_gib to the dedicated memory that file reports."
                )
                return None
            if shown_gib - declared > MEM_INFO_MATCH_GIB:
                _refuse(
                    f"local card {card} vram_gib {card_gib:g} GiB is more than "
                    f"{MEM_INFO_MATCH_GIB} GiB below the {shown} bytes "
                    "mem_info_vram_total shows, so it cannot be the cap total. "
                    "Fix: set vram_gib to the dedicated memory that file reports."
                )
                return None
    found = [(int(total * min(percent + 1, 100) / 100), "mem_util")]
    try:
        resident = fdinfo_used(address, proc_root) if address else None
    except ValueError as exc:
        _refuse(str(exc))
        return None
    if resident is not None and resident > total * (percent + 2) / 100:
        _refuse(f"fdinfo shows more than nvtop's {percent:g}% plus two points, so that percentage is not device-wide")
        return None
    if resident is not None:
        found.insert(0, (resident, "fdinfo"))
    used, source = max(found, key=lambda item: item[0])
    return {"used": used, "total": total, "free": max(total - used, 0), "source": source}


def main(argv):
    try:
        field, match, card, env_gib = argv
        if field == "count":
            devices, failed = _devices(match) if match else (None, False)
            print(len(devices) if match else -1)
            return 3 if failed else 0
        got = reading(match, card, env_gib)
        if not got or got["used" if field == "reading" else field] is None:
            print(-1)
            return 0
        print(f"{got['used']} {got['source']}" if field == "reading" else got[field])
        return 3 if got.get("failed") else 0
    except Exception:  # any failure is "no reading": the shell callers refuse on it
        print(-1)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
