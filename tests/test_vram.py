"""harness/vram.py: nvtop byte figures unchanged; with a percentage only, the larger of fdinfo and mem_util plus one.

Offline: a fake nvtop on PATH and fake /proc and PCI trees. Shell cases run a copy of the harness whose two root
constants are rewritten (its cards file is the copy's own), because nothing in the environment can redirect them.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import qualify_lib  # noqa: E402
import test_serve_compose as compose  # noqa: E402

CARD, PDEV, OTHER = "a770", "0000:03:00.0", "0000:07:00.0"
GIB = 2**30
BYTES = {"device_name": "Intel Arc A770 DG2", "mem_total": "17179869184", "mem_used": "1073741824",
         "mem_free": "16106127360"}


def _percent(value):
    return {"device_name": "Intel Arc A770 DG2", "mem_total": None, "mem_used": None, "mem_free": None,
            "mem_util": value}


def _nvtop(bin_, *devices):
    bin_.mkdir(exist_ok=True)
    compose._make_bin(bin_, "nvtop", f"echo '{json.dumps(list(devices))}'")


def _client(proc, pid, fd, client, kib, pdev=PDEV):
    directory = proc / str(pid) / "fdinfo"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / str(fd)).write_text(
        f"pos:\t0\ndrm-driver:\txe\ndrm-client-id:\t{client}\ndrm-pdev:\t{pdev}\ndrm-resident-vram0:\t{kib} KiB\n")


def _roots(tmp_path):
    proc, pci = tmp_path / "proc", tmp_path / "pci"
    proc.mkdir()
    for address, device in ((PDEV, "0x56a0"), (OTHER, "0xe223")):
        (pci / address).mkdir(parents=True)
        (pci / address / "vendor").write_text("0x8086\n")
        (pci / address / "device").write_text(device + "\n")
    return proc, pci


@pytest.fixture
def world(tmp_path, monkeypatch):
    import vram

    proc, pci = _roots(tmp_path)
    bin_ = tmp_path / "bin"
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")

    def read(*devices, card=CARD, total="16"):
        _nvtop(bin_, *devices)
        return vram.reading("DG2", card, total, str(proc), str(pci))

    return proc, read


def test_byte_figures_are_unchanged_and_fdinfo_is_ignored(world):
    proc, read = world
    _client(proc, 100, 3, 1, 15 * 2**20)
    got = read(dict(BYTES, mem_util="90%"))
    assert got == {"used": GIB, "total": 16 * GIB, "free": 15 * GIB, "source": "nvtop"}


def test_percent_only_takes_the_larger(world):
    proc, read = world
    _client(proc, 100, 3, 57753, 11110676)
    _client(proc, 100, 4, 57754, 0)
    got = read(_percent("65%"))
    assert (got["used"], got["source"]) == (11110676 * 1024, "fdinfo")
    assert got["total"] == 16 * GIB and got["free"] == 16 * GIB - got["used"]
    got = read(_percent("90%"))
    assert (got["used"], got["source"]) == (int(16 * GIB * 91 / 100), "mem_util")


def test_a_client_counts_once_and_other_cards_are_ignored(world):
    proc, read = world
    _client(proc, 100, 3, 7, 2**20)
    _client(proc, 100, 4, 7, 2**20)
    _client(proc, 101, 5, 7, 0)
    _client(proc, 102, 3, 8, 2 * 2**20)
    _client(proc, 103, 3, 9, 8 * 2**20, pdev=OTHER)
    assert read(_percent("17%"))["used"] == 3 * GIB


def test_a_percentage_far_below_the_visible_sum_is_unknown(world, capsys):
    proc, read = world
    _client(proc, 100, 3, 1, 8 * 2**20)  # half of the 16 GiB card
    assert read(_percent("48%"))["source"] == "fdinfo", "two points over is still accepted"
    capsys.readouterr()
    for shown in ("47%", "10%", "0%"):
        assert read(_percent(shown)) is None, shown
        err = capsys.readouterr().err
        assert err.startswith("⛔") and "not device-wide" in err
    assert read(BYTES)["used"] == GIB, "byte figures are not compared with fdinfo"


def test_without_a_percentage_the_reading_is_unknown(world):
    proc, read = world
    _client(proc, 100, 3, 1, 2**20)
    assert read(_percent(None)) is None
    assert read(_percent("junk")) is None
    assert read(_percent("101%")) is None


def test_the_percentage_is_raised_one_point_and_capped(world):
    _, read = world
    for shown, upper in (("0%", 1), ("66%", 67), ("99%", 100), ("100%", 100)):
        got = read(_percent(shown))
        assert got["used"] == int(16 * GIB * upper / 100), shown
        assert got["free"] == 16 * GIB - got["used"]


def test_no_card_or_no_single_device_is_unknown(world):
    _, read = world
    assert read(_percent("50%"), card="") is None
    assert read(_percent("50%"), _percent("50%")) is None, "an ambiguous match never picks one"
    assert read() is None


def test_an_environment_total_that_differs_is_unknown_and_says_why(world, capsys):
    _, read = world
    for total in ("32", "8", "junk"):
        assert read(_percent("50%"), total=total) is None
        assert "A770B_CARD_VRAM_TOTAL" in capsys.readouterr().err
    assert read(_percent("50%"), total="16.0")["total"] == 16 * GIB
    assert read(_percent("50%"), total="")["total"] == 16 * GIB
    assert read(BYTES, total="32")["used"] == GIB, "byte figures do not depend on the card total"


@pytest.mark.parametrize("value", ["4 TiB", "4 kB", "x KiB", "1 2 3"])
def test_an_unrecognised_fdinfo_unit_is_unknown(world, value):
    proc, read = world
    _client(proc, 100, 3, 1, 2**20)
    (proc / "100" / "fdinfo" / "4").write_text(f"drm-pdev:\t{PDEV}\ndrm-client-id:\t2\ndrm-resident-vram0:\t{value}\n")
    assert read(_percent("50%")) is None


def _project(tmp_path):
    """A copy of the tree whose reader looks at the fake roots."""
    copy = tmp_path / "project"
    for part in ("harness", "config", "compose", "skills"):
        shutil.copytree(ROOT / part, copy / part, ignore=shutil.ignore_patterns("__pycache__", "builder*.env"))
    proc, pci = _roots(tmp_path)
    reader = copy / "harness" / "vram.py"
    if reader.exists():
        text = reader.read_text()
        for old, new in (('PROC_ROOT = "/proc"', f"PROC_ROOT = {str(proc)!r}"),
                         ('PCI_ROOT = "/sys/bus/pci/devices"', f"PCI_ROOT = {str(pci)!r}")):
            assert text.count(old) == 1
            text = text.replace(old, new)
        reader.write_text(text)
    return copy, proc


def _env(tmp_path, copy, bin_, **extra):
    return compose._env(
        tmp_path, bin_, A770B_PROJECT=str(copy), A770B_CARD=CARD, A770B_CARD_VRAM_TOTAL="16",
        A770B_ALLOW_NO_NVTOP="0", XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        A770B_COMPOSE_FILE=str(copy / "compose" / "a770-vulkan.yaml"), **extra)


def _guard(copy, env, command):
    script = f'. "{copy}/harness/env.sh"; . "{copy}/harness/guard.sh"; {command}'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)


def test_shell_readers_follow_the_fallback(tmp_path):
    copy, proc = _project(tmp_path)
    bin_ = tmp_path / "bin"
    _nvtop(bin_, _percent("48%"))
    _client(proc, 100, 3, 1, 8 * 2**20)
    env = _env(tmp_path, copy, bin_)
    out = _guard(copy, env, "require_vram_readings && gpu_used_gib && gpu_used_gib tagged && gpu_free_mb")
    assert out.stdout.split("\n")[:3] == ["8.0", "fdinfo 8.0", "8192"], out.stdout + out.stderr
    _nvtop(bin_, BYTES)
    assert _guard(copy, env, "gpu_used_gib tagged; gpu_free_mb").stdout == "1.0\n15360\n"
    _nvtop(bin_, _percent(None))
    shutil.rmtree(proc / "100")
    out = _guard(copy, env, "require_vram_readings || echo refused; gpu_used_gib || true")
    assert out.stdout == "refused\nunavailable\n", out.stdout + out.stderr


def test_no_environment_variable_redirects_the_roots():
    text = (ROOT / "harness" / "vram.py").read_text()
    assert "os.environ" not in text and "getenv" not in text


@pytest.mark.parametrize("kib,percent,source", [(16 * 2**20, "99%", "fdinfo"), (0, "100%", "mem_util")])
def test_an_over_cap_fallback_reading_stops_the_server(tmp_path, kib, percent, source):
    copy, proc = _project(tmp_path)
    bin_, log = compose._fake_runtime(tmp_path)
    _nvtop(bin_, _percent(percent))
    _client(proc, 100, 3, 1, kib)
    env = _env(tmp_path, copy, bin_, A770B_MIN_VRAM_MB="0")
    got = subprocess.run(["bash", str(copy / "harness" / "serve_compose.sh"), "start", compose.GGUF, "8192"],
                         capture_output=True, text=True, cwd=copy, env=env)
    assert got.returncode == 3, got.stdout + got.stderr
    assert f"VRAM after load 16.0 GiB > cap 15.3 GiB (VRAM source: {source}) — container STOPPED" in got.stderr
    assert " down" in log.read_text()


def test_the_source_reaches_the_qualify_evidence(tmp_path):
    line = "started server container x\n✓ VRAM after load: 10.5 GiB ≤ cap 15.3 GiB"
    parsed = qualify_lib._parse_serve(line + " (VRAM source: fdinfo)\n", 0)
    assert (parsed["vram_after_load"], parsed["vram_cap"], parsed["vram_source"]) == (10.5, 15.3, "fdinfo")
    assert "vram_source" not in qualify_lib._parse_serve(line + "\n", 0)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "vram-samples.txt").write_text("t 1.0\nt mem_util 10.5\nt unavailable\n")
    assert qualify_lib._vram_peak(str(tmp_path)) == 10.5
    assert qualify_lib._vram_peak_source(str(tmp_path)) == "mem_util"


ALL = ('gpu_used_gib; gpu_free_mb; gpu_match_count; _vram_field total; '
       'require_vram_readings && echo ready || echo refused')


@pytest.mark.parametrize("pipefail,expected", [
    ("set +o pipefail", ["1.0", "15360", "1", "17179869184", "ready"]),
    ("set -o pipefail", ["unavailable", "unavailable", "1", "-1", "17179869184", "-1", "refused"]),
])
def test_a_failing_nvtop_with_json_behaves_as_the_pipeline_did(tmp_path, pipefail, expected):
    copy, _ = _project(tmp_path)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    compose._make_bin(bin_, "nvtop", f"echo '{json.dumps([BYTES])}'; exit 1")
    out = _guard(copy, _env(tmp_path, copy, bin_), f"{pipefail}; {ALL}")
    assert out.stdout.split("\n")[:-1] == expected, out.stdout + out.stderr


@pytest.mark.parametrize("pipefail", ["set +o pipefail", "set -o pipefail"])
def test_a_failing_nvtop_gives_no_fallback_reading(tmp_path, pipefail):
    copy, proc = _project(tmp_path)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    compose._make_bin(bin_, "nvtop", f"echo '{json.dumps([_percent('10%')])}'; exit 1")
    _client(proc, 100, 3, 1, 2**20)
    out = _guard(copy, _env(tmp_path, copy, bin_),
                 f"{pipefail}; gpu_used_gib; require_vram_readings || echo refused")
    assert out.stdout == "unavailable\nrefused\n", out.stdout + out.stderr


def test_the_shell_says_why_a_different_total_is_refused(tmp_path):
    copy, _ = _project(tmp_path)
    bin_ = tmp_path / "bin"
    _nvtop(bin_, _percent("10%"))
    env = dict(_env(tmp_path, copy, bin_), A770B_CARD_VRAM_TOTAL="32")
    out = _guard(copy, env, "require_vram_readings || echo refused")
    assert out.stdout == "refused\n" and "A770B_CARD_VRAM_TOTAL=32 differs" in out.stderr, out.stdout + out.stderr


def test_the_reader_is_found_after_a_relative_source_and_a_cd(tmp_path):
    copy, _ = _project(tmp_path)
    bin_ = tmp_path / "bin"
    _nvtop(bin_, BYTES)
    script = '. harness/env.sh; . harness/guard.sh; cd /; gpu_used_gib'
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=copy,
                         env=_env(tmp_path, copy, bin_))
    assert out.stdout == "1.0\n", out.stdout + out.stderr


def test_a_percentage_one_point_under_the_cap_stops_the_server(tmp_path):
    copy, _ = _project(tmp_path)
    bin_, _log = compose._fake_runtime(tmp_path)
    _nvtop(bin_, _percent("95%"))
    env = _env(tmp_path, copy, bin_, A770B_MIN_VRAM_MB="0")
    got = subprocess.run(["bash", str(copy / "harness" / "serve_compose.sh"), "start", compose.GGUF, "8192"],
                         capture_output=True, text=True, cwd=copy, env=env)
    assert got.returncode == 3 and "> cap 15.3 GiB (VRAM source: mem_util)" in got.stderr, got.stdout + got.stderr
