#!/usr/bin/env python3
"""vram.py: the one reader of the builder card's VRAM.

usage: vram.py <count|used|total|free|reading> <gpu-match> <card-id> <cards-file> <card-vram-gib>

Prints bytes, or -1 for no reading; `reading` prints "<used-bytes> <source>"; `count` prints the matching devices.

nvtop's byte figures are used whenever it gives any for the card. Only when it gives none, used is the larger of
  fdinfo    the sum of drm-resident-vram0 over the readable processes' DRM clients on the card
  mem_util  nvtop's percentage of the card total; it also covers processes this user cannot see
and total and free follow from the card total.

The /proc and PCI roots are parameters of the functions only. No argument or environment variable of this command
sets them, so a caller of the harness cannot point the cap check at a made-up tree; a test calls the functions, or
runs a copy of the harness whose two constants it rewrote.
"""
import json
import os
import subprocess
import sys

PROC_ROOT = "/proc"
PCI_ROOT = "/sys/bus/pci/devices"
_UNITS = {"": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30}


def _devices(match):
    """The nvtop devices whose name contains match. Raises without a clean `nvtop -s`."""
    run = subprocess.run(["nvtop", "-s"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
    return [d for d in json.loads(run.stdout) if match in d.get("device_name", "")]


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


def card_address(card, cards_file, pci_root=None):
    """The PCI address of the card's vendor:device, or None unless exactly one device carries it."""
    root = pci_root or PCI_ROOT
    try:
        with open(cards_file, encoding="utf-8") as fh:
            want = json.load(fh)["cards"][card]["pci"].lower()
        names = os.listdir(root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    found = []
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
    return found[0] if len(found) == 1 else None


def fdinfo_used(pdev, proc_root=None):
    """Resident VRAM bytes of every readable DRM client on pdev, or None when no client is readable.

    A client is counted once, at the largest figure any of its fds shows.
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
            parts = fields.get("drm-resident-vram0", "").split()
            if len(parts) not in (1, 2) or not parts[0].isdigit():
                continue
            unit = parts[1] if len(parts) == 2 else ""
            if unit not in _UNITS:
                continue
            key = fields.get("drm-client-id") or (pid, fd)
            clients[key] = max(clients.get(key, 0), int(parts[0]) * _UNITS[unit])
    return sum(clients.values()) if clients else None


def reading(match, card, cards_file, card_gib, proc_root=None, pci_root=None):
    """{"used", "total", "free", "source"} in bytes (None = unknown) for the one device matching match, else None."""
    if not match:
        return None
    devices = _devices(match)
    if len(devices) != 1:
        return None
    device = devices[0]
    out = {key: _int(device.get("mem_" + key)) for key in ("used", "total", "free")}
    if any(value is not None for value in out.values()):
        out["source"] = "nvtop"
        return out
    try:
        total = int(float(card_gib) * 2**30)
    except (ValueError, OverflowError):
        return None
    if total <= 0:
        return None
    found = []
    address = card_address(card, cards_file, pci_root)
    resident = fdinfo_used(address, proc_root) if address else None
    percent = _percent(device.get("mem_util"))
    # Without a percentage, a zero sum says nothing about processes this user cannot see.
    if resident is not None and (resident > 0 or percent is not None):
        found.append((resident, "fdinfo"))
    if percent is not None:
        found.append((int(total * percent / 100), "mem_util"))
    if not found:
        return None
    used, source = max(found, key=lambda item: item[0])
    return {"used": used, "total": total, "free": max(total - used, 0), "source": source}


def main(argv):
    try:
        field, match, card, cards_file, card_gib = argv
        if field == "count":
            print(len(_devices(match)) if match else -1)
            return 0
        got = reading(match, card, cards_file, card_gib)
        if field == "reading":
            print(f"{got['used']} {got['source']}" if got and got["used"] is not None else -1)
        else:
            print(got[field] if got and got[field] is not None else -1)
    except Exception:  # any failure is "no reading": the shell callers refuse on it
        print(-1)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
