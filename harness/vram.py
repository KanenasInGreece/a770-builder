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

The /proc, PCI and cards-file paths are parameters of the functions only. No argument or environment variable of this
command sets them, so a caller of the harness cannot point the cap check at a made-up tree; a test calls the functions, or
runs a copy of the harness whose constants it rewrote.
"""
import json
import os
import subprocess
import sys

PROC_ROOT = "/proc"
PCI_ROOT = "/sys/bus/pci/devices"
CARDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "config", "cards.json")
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


def reading(match, card, env_gib, proc_root=None, pci_root=None, cards_file=None):
    """{"used", "total", "free", "source"} in bytes (None = unknown) for the one device matching match, else None.

    env_gib is the environment's card total; the fallback refuses when it differs from the cards file. "failed" is
    set on byte figures from a `nvtop -s` that exited non-zero.
    """
    if not match:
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
    cards = cards_file or CARDS_FILE
    try:
        with open(cards, encoding="utf-8") as fh:
            card_gib = float(json.load(fh)["cards"][card]["vram_gib"])
        total = int(card_gib * 2**30)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None
    if total <= 0:
        return None
    if env_gib:
        try:
            same = float(env_gib) == card_gib
        except ValueError:
            same = False
        if not same:
            _refuse(f"A770B_CARD_VRAM_TOTAL={env_gib} differs from the {card_gib:g} GiB config/cards.json gives card {card}")
            return None
    found = [(int(total * min(percent + 1, 100) / 100), "mem_util")]
    address = card_address(card, cards, pci_root)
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
