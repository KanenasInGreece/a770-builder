"""The merged card loader, discrete Arc detection, and the cap proposal.

XDG_CONFIG_HOME is isolated by tests/conftest.py. These tests do not read a
real config directory, and they do not start a GPU job.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
sys.path.insert(0, str(ROOT / "tests"))

import cards  # noqa: E402
import docs_pages  # noqa: E402
import profiles  # noqa: E402
import qualify_lib as ql  # noqa: E402
import strata_managed as managed  # noqa: E402
import test_qualify_lib as qualify_tests  # noqa: E402
import vram  # noqa: E402

ENV_SH = ROOT / "harness" / "env.sh"
DOCTOR_SH = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
GIB = 2**30
SHIPPED = ROOT / "config" / "cards.json"


def _shipped_ids():
    return set(json.loads(SHIPPED.read_text(encoding="utf-8"))["cards"])


def _overlay_path():
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "a770-builder" / "cards.local.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _row(**overrides):
    row = {
        "pci": "8086:56a1",
        "vram_gib": 8,
        "gpu_match": "LocalArc",
        "vk_device_select": "8086:56a1!",
        "oneapi_selector": "level_zero:gpu",
        "role": "builder",
    }
    row.update(overrides)
    return row


def _document(cards_map=None):
    return {"schema": 1, "cards": cards_map or {"localarc": _row()}}


def _write_overlay(document=None):
    path = _overlay_path()
    path.write_text(json.dumps(document or _document()), encoding="utf-8")
    return path


def _bash(script, **env):
    child = dict(os.environ)
    child.update(env)
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, cwd=ROOT, env=child,
    )


def _nvtop(bin_, devices):
    bin_.mkdir(exist_ok=True)
    script = bin_ / "nvtop"
    payload = json.dumps(devices)
    script.write_text(f"#!/bin/sh\nprintf '%s\\n' '{payload}'\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)


def _percent(name, value):
    return {
        "device_name": name, "mem_total": None, "mem_used": None, "mem_free": None,
        "mem_util": value,
    }


def _device(root, bdf, vendor, device, class_code, mem_info=None, resource=None, extra_mem=None):
    path = root / bdf
    path.mkdir(parents=True)
    (path / "vendor").write_text(vendor + "\n", encoding="ascii")
    (path / "device").write_text(device + "\n", encoding="ascii")
    (path / "class").write_text(class_code + "\n", encoding="ascii")
    if mem_info is not None:
        (path / "mem_info_vram_total").write_text(str(mem_info) + "\n", encoding="ascii")
    if extra_mem is not None:
        nested = path / "drm" / "card0"
        nested.mkdir(parents=True)
        (nested / "mem_info_vram_total").write_text(str(extra_mem) + "\n", encoding="ascii")
    if resource is not None:
        (path / "resource").write_text(resource, encoding="ascii")
    return path


def test_no_local_file_keeps_shipped_ids_and_the_vram_total():
    assert cards.known_ids(SHIPPED) == _shipped_ids()
    assert profiles._known_cards() == _shipped_ids()
    assert not _overlay_path().exists()


def test_no_local_file_keeps_the_shell_injection(monkeypatch):
    for key in ("A770B_VK_DEVICE_SELECT", "A770B_GPU_MATCH", "A770B_CARD_VRAM_TOTAL", "A770B_CARDS_FILE"):
        monkeypatch.delenv(key, raising=False)
    got = _bash(
        f'. "{ENV_SH}"; printf "%s|%s|%s" "$A770B_VK_DEVICE_SELECT" "$A770B_GPU_MATCH" "$A770B_CARD_VRAM_TOTAL"',
        A770B_CARD="a770", A770B_DATA=str(Path(os.environ["XDG_CONFIG_HOME"]).parent / "data"),
    )
    assert got.returncode == 0, got.stderr
    assert got.stdout == "8086:56a0!|DG2|16"


def test_local_card_is_visible_to_the_shell_profiles_and_vram(tmp_path, monkeypatch):
    _write_overlay()
    for key in ("A770B_VK_DEVICE_SELECT", "A770B_GPU_MATCH", "A770B_CARD_VRAM_TOTAL", "A770B_CARDS_FILE"):
        monkeypatch.delenv(key, raising=False)
    got = _bash(
        f'. "{ENV_SH}"; printf "%s|%s|%s" "$A770B_VK_DEVICE_SELECT" "$A770B_GPU_MATCH" "$A770B_CARD_VRAM_TOTAL"',
        A770B_CARD="localarc",
    )
    assert got.returncode == 0, got.stderr
    assert got.stdout == "8086:56a1!|LocalArc|8"
    assert "localarc" in profiles._known_cards()
    assert "b580" in profiles._known_cards()
    names = cards.builder_names(ROOT)
    assert names == "a770, b70, localarc"
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [_percent("LocalArc only", "10%")])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    pci = tmp_path / "pci"
    _device(pci, "0000:03:00.0", "0x8086", "0x56a1", "0x030000")
    reading = vram.reading("LocalArc", "localarc", "8", str(tmp_path / "proc"), str(pci))
    assert reading["total"] == 8 * GIB
    assert reading["source"] == "mem_util"


def test_a_local_encoder_is_not_a_builder_name():
    _write_overlay(_document({
        "localarc": _row(),
        "localenc": _row(pci="8086:56a2", gpu_match="EncOnly", vk_device_select="8086:56a2!", role="encoder"),
    }))
    assert cards.builder_names(ROOT) == "a770, b70, localarc"
    assert cards.accepts_builder(ROOT, "localenc", "") is False
    assert cards.accepts_builder(ROOT, "localenc", "builder") is True


def _offline_doctor_env(tmp_path, **extra):
    """Doctor with no real nvtop and no caller card file. PATH still finds python3."""
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [])
    env = dict(os.environ)
    for key in (
        "A770B_CARD", "A770B_GPU_MATCH", "A770B_VK_DEVICE_SELECT",
        "A770B_CARD_VRAM_TOTAL", "A770B_CARDS_FILE", "A770B_ONEAPI_DEVICE_SELECTOR",
    ):
        env.pop(key, None)
    env.update(
        A770B_PROJECT=str(ROOT), A770B_REFUSE="/nonexistent", A770B_DATA=str(tmp_path / "data"),
        A770B_ALLOW_NO_NVTOP="1", PATH=f"{bin_}:{env.get('PATH', '')}",
    )
    env.update(extra)
    return env


def test_doctor_lists_a_local_builder_and_still_names_b70(tmp_path):
    _write_overlay()
    got = subprocess.run(
        ["bash", str(DOCTOR_SH), "doctor"], capture_output=True, text=True, cwd=ROOT,
        env=_offline_doctor_env(tmp_path),
    )
    assert "one of: a770, b70, localarc" in got.stdout
    assert "b580" not in got.stdout.split("one of: a770, b70, localarc", 1)[0]


def test_shipped_id_in_the_local_file_does_not_change_the_shipped_card(tmp_path, monkeypatch):
    _write_overlay(_document({
        "a770": _row(pci="8086:9999", vram_gib=99, gpu_match="Other"),
        "localarc": _row(),
    }))
    found = cards.load_card_set(SHIPPED)
    assert found.cards["a770"]["vram_gib"] == 16
    assert found.cards["a770"]["pci"] == "8086:56a0"
    assert found.cards["a770"]["gpu_match"] == "DG2"
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [_percent("Intel Arc A770 DG2", "10%")])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    reading = vram.reading("DG2", "a770", "16", str(tmp_path / "proc"), str(tmp_path / "missing-pci"))
    assert reading["total"] == 16 * GIB


def test_cards_file_override_does_not_merge_the_local_file_or_change_vram(tmp_path, monkeypatch):
    _write_overlay(_document({"localarc": _row(vram_gib=99)}))
    replacement = tmp_path / "cards.json"
    replacement.write_text(json.dumps({
        "schema": 1,
        "cards": {"b70": _row(pci="8086:e223", vram_gib=4, gpu_match="G31", vk_device_select="8086:e223!")},
    }), encoding="utf-8")
    monkeypatch.setenv("A770B_CARDS_FILE", str(replacement))
    for key in ("A770B_VK_DEVICE_SELECT", "A770B_GPU_MATCH", "A770B_CARD_VRAM_TOTAL"):
        monkeypatch.delenv(key, raising=False)
    refused = _bash(f'. "{ENV_SH}"', A770B_CARD="localarc", A770B_CARDS_FILE=str(replacement))
    assert refused.returncode == 2
    assert "not known" in refused.stderr
    accepted = _bash(
        f'. "{ENV_SH}"; printf "%s|%s|%s" "$A770B_VK_DEVICE_SELECT" "$A770B_GPU_MATCH" "$A770B_CARD_VRAM_TOTAL"',
        A770B_CARD="b70", A770B_CARDS_FILE=str(replacement),
    )
    assert accepted.returncode == 0, accepted.stderr
    assert accepted.stdout == "8086:e223!|G31|4"
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [_percent("Intel Arc A770 DG2", "10%")])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    alt = tmp_path / "alt.json"
    alt.write_text(json.dumps({"cards": {"a770": {"vram_gib": 99, "pci": "8086:56a0", "gpu_match": "DG2"}}}),
                   encoding="utf-8")
    monkeypatch.setenv("A770B_CARDS_FILE", str(alt))
    reading = vram.reading("DG2", "a770", "16", str(tmp_path / "proc"), str(tmp_path / "missing-pci"))
    assert reading["total"] == 16 * GIB


@pytest.mark.parametrize("body,snippet", [
    ("{", "not valid JSON"),
    (json.dumps({"schema": 1, "cards": {"localarc": _row()}, "notes": 1}), "unknown top-level key"),
    (json.dumps({"schema": 1, "cards": {"LocalArc": _row()}}), "not a card id"),
    ('{"schema": 1, "schema": 1, "cards": {}}', "duplicate key"),
    (json.dumps({"schema": 1, "cards": {"localarc": _row(vram_gib=0)}}), "positive number"),
])
def test_a_malformed_overlay_names_the_file_and_the_fix(body, snippet, tmp_path, monkeypatch, capsys):
    path = _write_overlay()
    path.write_text(body, encoding="utf-8")
    with pytest.raises(cards.CardsError) as caught:
        cards.load_card_set(SHIPPED)
    message = str(caught.value)
    assert str(path) in message and "Fix:" in message and snippet in message
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [_percent("Intel Arc A770 DG2", "10%")])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    assert vram.reading("DG2", "a770", "16", str(tmp_path / "proc"), str(tmp_path / "pci")) is None
    err = capsys.readouterr().err
    assert str(path) in err and "Fix:" in err
    doctor = subprocess.run(
        ["bash", str(DOCTOR_SH), "doctor"], capture_output=True, text=True, cwd=ROOT,
        env=_offline_doctor_env(tmp_path, A770B_CARD="a770"),
    )
    assert any(line.startswith("MISSING cards:") and str(path) in line and "Fix:" in line
               for line in doctor.stdout.splitlines()), doctor.stdout


def test_a_huge_vram_gib_is_refused_instead_of_crashing():
    path = _write_overlay(_document({"localarc": _row(vram_gib=10**1000)}))
    with pytest.raises(cards.CardsError) as caught:
        cards.load_card_set(SHIPPED)
    message = str(caught.value)
    assert str(path) in message and "finite" in message and "Fix:" in message


def test_a_second_local_card_on_the_same_pci_is_refused():
    path = _write_overlay(_document({
        "localarc": _row(),
        "otherarc": _row(gpu_match="OtherArc"),
    }))
    with pytest.raises(cards.CardsError) as caught:
        cards.load_card_set(SHIPPED)
    message = str(caught.value)
    assert str(path) in message and "8086:56a1" in message and "Fix:" in message


def test_a_local_shell_field_is_not_evaluated(monkeypatch):
    for key in ("A770B_VK_DEVICE_SELECT", "A770B_GPU_MATCH", "A770B_CARD_VRAM_TOTAL", "A770B_CARDS_FILE"):
        monkeypatch.delenv(key, raising=False)
    _write_overlay(_document({"localarc": _row(gpu_match="a$(uname) b'c")}))
    got = _bash(
        f'. "{ENV_SH}"; printf "%s" "$A770B_GPU_MATCH"',
        A770B_CARD="localarc",
    )
    assert got.returncode == 0, got.stderr
    assert got.stdout == "a$(uname) b'c"


def test_a_local_pci_that_repeats_a_shipped_pci_is_refused(capsys):
    path = _write_overlay(_document({"localarc": _row(pci="8086:56a0")}))
    with pytest.raises(cards.CardsError) as caught:
        cards.load_card_set(SHIPPED)
    message = str(caught.value)
    assert str(path) in message and "8086:56a0" in message and "a770" in message
    assert "weaken the VRAM cap check" in message and "Fix:" in message
    assert vram.reading("DG2", "a770", "16") is None
    assert "weaken the VRAM cap check" in capsys.readouterr().err


def test_an_exact_shipped_gpu_match_is_refused():
    path = _write_overlay(_document({"localarc": _row(gpu_match="DG2")}))
    with pytest.raises(cards.CardsError) as caught:
        cards.load_card_set(SHIPPED)
    message = str(caught.value)
    assert str(path) in message and "DG2" in message and "percentage fallback" in message


def test_shell_row_accepts_a_command_that_starts_with_a_dash():
    got = _bash(
        f'set -- --dry-run; . "{ENV_SH}"; printf "%s" "$A770B_VK_DEVICE_SELECT"',
        A770B_CARD="a770",
    )
    assert got.returncode == 0, got.stderr
    assert got.stdout == "8086:56a0!"
    assert "expected one argument" not in got.stderr


def test_an_unset_card_still_reads_nvtop_byte_totals(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [{
        "device_name": "Intel Arc DG2",
        "mem_used": 0,
        "mem_total": 16 * GIB,
        "mem_free": 16 * GIB,
    }])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    reading = vram.reading("DG2", "", "", str(tmp_path / "proc"), str(tmp_path / "pci"))
    assert reading is not None
    assert reading["total"] == 16 * GIB
    assert reading["source"] == "nvtop"


def test_a_different_match_on_a_shipped_device_is_refused_at_the_reading(tmp_path, monkeypatch, capsys):
    _write_overlay(_document({"localarc": _row(vram_gib=99, gpu_match="LocalArc")}))
    pci = tmp_path / "pci"
    _device(pci, "0000:04:00.0", "0x8086", "0x56a0", "0x030000")
    _device(pci, "0000:05:00.0", "0x8086", "0x56a1", "0x030000")
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [_percent("LocalArc Intel Arc A770 DG2", "10%")])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    assert vram.reading("LocalArc", "localarc", "99", str(tmp_path / "proc"), str(pci)) is None
    err = capsys.readouterr().err
    assert "vram_gib cannot be the cap total" in err
    assert "select a770" not in err
    reading = vram.reading("DG2", "a770", "16", str(tmp_path / "proc"), str(pci))
    assert reading["total"] == 16 * GIB


def test_a_local_total_mismatch_names_the_local_file(tmp_path, monkeypatch, capsys):
    path = _write_overlay()
    pci = tmp_path / "pci"
    _device(pci, "0000:03:00.0", "0x8086", "0x56a1", "0x030000")
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [_percent("LocalArc only", "10%")])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    assert vram.reading("LocalArc", "localarc", "16", str(tmp_path / "proc"), str(pci)) is None
    err = capsys.readouterr().err
    assert "A770B_CARD_VRAM_TOTAL" in err and str(path) in err
    assert "config/cards.json" not in err


def test_shell_row_keeps_the_unreadable_shipped_file_message(tmp_path, capsys):
    project = tmp_path / "proj"
    (project / "config").mkdir(parents=True)
    path = project / "config" / "cards.json"
    path.write_text("{", encoding="utf-8")
    assert cards.shell_row(str(project), "a770", "", "") == 2
    err = capsys.readouterr().err
    assert err.startswith(f"⛔ cannot read cards file {path}:")
    assert cards.shell_row(str(project), "a770", "doctor", "") == 2
    assert capsys.readouterr().err == ""
    assert cards.builder_names(str(project)) == ""


def test_xdg_wins_over_a_poison_home_and_an_unset_xdg_uses_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    poison = home / ".config" / "a770-builder" / "cards.local.json"
    poison.parent.mkdir(parents=True)
    poison.write_text("{", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-clean"))
    found = cards.load_card_set(SHIPPED)
    assert "localarc" not in found.cards
    assert found.cards["a770"]["vram_gib"] == 16
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    with pytest.raises(cards.CardsError) as caught:
        cards.load_card_set(SHIPPED)
    assert str(poison) in str(caught.value)


def test_a_symlink_overlay_is_refused(tmp_path):
    target = tmp_path / "real.json"
    target.write_text(json.dumps(_document()), encoding="utf-8")
    path = _overlay_path()
    path.symlink_to(target)
    with pytest.raises(cards.CardsError) as caught:
        cards.load_card_set(SHIPPED)
    assert "symlink" in str(caught.value) and str(path) in str(caught.value)


def test_strata_uses_the_local_card_and_ignores_the_cards_file_override(tmp_path, monkeypatch):
    _write_overlay()
    other = tmp_path / "only-shipped.json"
    shutil.copy(SHIPPED, other)
    monkeypatch.setenv("A770B_CARDS_FILE", str(other))
    monkeypatch.setenv("A770B_CARD", "localarc")
    monkeypatch.setenv("A770B_GPU_MATCH", "LocalArc")
    monkeypatch.setattr(managed, "level_zero_pci_ids", lambda: [(0x8086, 0x56A1)])
    managed.require_selected_card("level_zero:0")


def _registry_root(tmp_path):
    root = tmp_path / "proj"
    registry = root / "config" / "registry"
    registry.mkdir(parents=True)
    shutil.copy(SHIPPED, root / "config" / "cards.json")
    text = (ROOT / "config" / "registry" / "a770.inference.json").read_text(encoding="utf-8")
    text = text.replace('"card": "a770"', '"card": "localarc"')
    (registry / "localarc.inference.json").write_text(text, encoding="utf-8")
    return root


def test_profiles_accepts_a_local_card_and_a_temp_file_ignores_a_bad_overlay(tmp_path):
    root = _registry_root(tmp_path)
    _write_overlay()
    checked = subprocess.run(
        [sys.executable, str(ROOT / "harness" / "profiles.py"), "check", "--root", str(root),
         "--file", str(root / "config" / "registry" / "localarc.inference.json")],
        capture_output=True, text=True, env=os.environ,
    )
    assert checked.returncode == 0, checked.stderr
    path = _overlay_path()
    path.write_text("{", encoding="utf-8")
    refused = subprocess.run(
        [sys.executable, str(ROOT / "harness" / "profiles.py"), "check", "--root", str(root)],
        capture_output=True, text=True, env=os.environ,
    )
    assert refused.returncode == 2
    assert str(path) in refused.stderr and "Fix:" in refused.stderr
    assert refused.stderr.count("profiles:") == 1
    assert "not in config/cards.json" not in refused.stderr
    loose = tmp_path / "p.json"
    shutil.copy(ROOT / "config" / "registry" / "a770.inference.json", loose)
    env_out = subprocess.run(
        [sys.executable, str(ROOT / "harness" / "profiles.py"), "env", "--file", str(loose)],
        capture_output=True, text=True, env=os.environ,
    )
    assert env_out.returncode == 0, env_out.stderr
    assert "cards.local.json" not in env_out.stderr


def test_render_names_a_bad_overlay_instead_of_tracing_back(capsys):
    path = _write_overlay()
    path.write_text("{", encoding="utf-8")
    assert profiles._render_installed("a770", "inference") == 2
    err = capsys.readouterr().err
    assert str(path) in err and "Fix:" in err
    assert "Traceback" not in err


def test_published_pages_ignore_a_broken_local_file():
    path = _write_overlay()
    path.write_text("{", encoding="utf-8")
    with docs_pages._registry_at(ROOT):
        _rows, errors = profiles._catalogue_rows()
    assert not any("cards.local.json" in item for item in errors)


def test_published_pages_do_not_include_a_local_card(tmp_path):
    root = _registry_root(tmp_path)
    _write_overlay()
    saved = (
        profiles.PROJECT_ROOT, profiles.REGISTRY_DIR, profiles.CARDS_FILE, profiles.READ_LOCAL_CARDS,
    )
    try:
        profiles.READ_LOCAL_CARDS = True
        profiles.PROJECT_ROOT = root
        profiles.REGISTRY_DIR = root / "config" / "registry"
        profiles.CARDS_FILE = root / "config" / "cards.json"
        rows, errors = profiles._catalogue_rows()
        assert errors == [], errors
        assert any(row["card"] == "localarc" for row in rows)
        with docs_pages._registry_at(root):
            assert profiles.READ_LOCAL_CARDS is False
            hidden, problems = profiles._catalogue_rows()
            assert all(row["card"] != "localarc" for row in hidden)
            assert any("not in config/cards.json" in item for item in problems)
        assert profiles.READ_LOCAL_CARDS is True
    finally:
        (
            profiles.PROJECT_ROOT, profiles.REGISTRY_DIR, profiles.CARDS_FILE, profiles.READ_LOCAL_CARDS,
        ) = saved


def test_vram_source_does_not_read_the_environment():
    text = (ROOT / "harness" / "vram.py").read_text(encoding="utf-8")
    assert "os.environ" not in text and "getenv" not in text


def _pci_tree(tmp_path):
    root = tmp_path / "pci"
    sixteen = 16 * GIB
    _device(root, "0000:00:02.0", "0x8086", "0x56a0", "0x030000", mem_info=sixteen)
    _device(root, "0000:01:00.0", "0x10de", "0x2684", "0x030000", mem_info=8 * GIB)
    _device(root, "0000:02:00.0", "0x8086", "0x1234", "0x020000", mem_info=sixteen)
    _device(root, "0000:03:00.0", "0x8086", "0x56a5", "0x030000", mem_info=0)
    _device(root, "0000:04:00.0", "0x8086", "0x56a6", "0x030080", mem_info=sixteen, extra_mem=GIB)
    bar = "0x0000000000000000 0x00000003ffffffff 0x0000000000002200\n"
    _device(root, "0000:05:00.0", "0x8086", "0x56a7", "0x038000", resource=bar)
    _device(root, "0000:06:00.0", "0x8086", "0x56a8", "0x030000")
    return root


def test_detect_keeps_discrete_arc_cards_with_dedicated_memory(tmp_path):
    found = cards.detect_discrete_arc(_pci_tree(tmp_path))
    by_bdf = {item["bdf"]: item for item in found["devices"]}
    assert set(by_bdf) == {"0000:04:00.0"}
    assert by_bdf["0000:04:00.0"]["vram_source"] == "mem_info_vram_total"
    assert by_bdf["0000:04:00.0"]["vram_bytes"] == 16 * GIB
    assert by_bdf["0000:04:00.0"]["pci"] == "8086:56a6"
    assert found["unverified"] == ["0000:05:00.0", "0000:06:00.0"]
    assert "sudo" not in cards.detect_discrete_arc.__code__.co_names


def test_nvtop_with_a_bus_id_does_not_guess_the_other_card(tmp_path):
    root = tmp_path / "pci"
    _device(root, "0000:0a:00.0", "0x8086", "0x56c0", "0x030000")
    _device(root, "0000:0b:00.0", "0x8086", "0x56c1", "0x030000")
    found = cards.detect_discrete_arc(root, [
        {"bdf": "0000:0a:00.0", "mem_total": 12 * GIB},
        {"device_name": "other", "mem_total": 4 * GIB},
    ])
    by_bdf = {item["bdf"]: item for item in found["devices"]}
    assert set(by_bdf) == {"0000:0a:00.0"}
    assert by_bdf["0000:0a:00.0"]["vram_source"] == "nvtop"
    assert by_bdf["0000:0a:00.0"]["vram_bytes"] == 12 * GIB
    assert found["unverified"] == ["0000:0b:00.0"]


def test_detect_ignores_a_symlinked_mem_info(tmp_path):
    root = tmp_path / "pci"
    outside = tmp_path / "outside"
    outside.write_text(str(32 * GIB) + "\n", encoding="ascii")
    device = _device(root, "0000:07:00.0", "0x8086", "0x56c2", "0x030000")
    (device / "mem_info_vram_total").symlink_to(outside)
    found = cards.detect_discrete_arc(root)
    assert found["devices"] == []
    assert found["unverified"] == ["0000:07:00.0"]


def test_nvtop_fills_one_unverified_card_and_does_not_zip_two(tmp_path):
    root = tmp_path / "pci"
    _device(root, "0000:08:00.0", "0x8086", "0x56b0", "0x030000")
    one = cards.detect_discrete_arc(root, [{"device_name": "Arc", "mem_total": 8 * GIB}])
    assert one["devices"][0]["vram_source"] == "nvtop"
    assert one["devices"][0]["vram_bytes"] == 8 * GIB
    assert one["unverified"] == []
    _device(root, "0000:09:00.0", "0x8086", "0x56b1", "0x030000")
    two = cards.detect_discrete_arc(root, [
        {"device_name": "one", "mem_total": 8 * GIB},
        {"device_name": "two", "mem_total": 4 * GIB},
    ])
    assert two["devices"] == []
    assert two["unverified"] == ["0000:08:00.0", "0000:09:00.0"]


def test_detect_command_asks_for_card_bdf_and_does_not_run_nvtop(tmp_path, monkeypatch, capsys):
    root = _pci_tree(tmp_path)

    def boom(*_args, **_kwargs):
        raise AssertionError("nvtop must not run")

    monkeypatch.setattr(cards.subprocess, "run", boom)
    assert cards.main(["detect", "--pci-root", str(root), "--no-nvtop"]) == 0
    chosen = json.loads(capsys.readouterr().out)
    assert chosen["bdf"] == "0000:04:00.0"
    assert chosen["vram_source"] == "mem_info_vram_total"
    assert cards.main([
        "detect", "--pci-root", str(root), "--no-nvtop", "--card-bdf", "0000:05:00.0",
    ]) == 2
    err = capsys.readouterr().err
    assert "0000:05:00.0" in err and "--total-gib" in err


def test_propose_prints_the_named_terms_and_writes_nothing(capsys):
    assert cards.headroom_gib("16") == Decimal("1.6")
    assert cards.headroom_gib("8") == Decimal("0.8")
    assert cards.headroom_gib("7") == Decimal("0.7")
    assert cards.headroom_gib("6") == Decimal("0.7")
    inference = cards.propose_cap_gib("16", "0.08", "inference")
    assert inference["cap_gib"] == Decimal("14.3")
    assert inference["display_reserve_gib"] is None
    display = cards.propose_cap_gib("16", "0.08", "display", "0.5")
    assert display["cap_gib"] == Decimal("13.8")
    assert display["display_reserve_gib"] == Decimal("0.5")
    with pytest.raises(cards.CardsError):
        cards.propose_cap_gib("16", "0.08", "display")
    with pytest.raises(cards.CardsError) as small:
        cards.propose_cap_gib("1", "0.5", "inference")
    assert "total_gib" in str(small.value) and "idle_gib" in str(small.value)
    assert "headroom_gib" in str(small.value)
    assert "display_reserve_gib" not in str(small.value)
    assert cards.main([
        "propose", "--card", "localarc", "--mode", "inference",
        "--total-gib", "16", "--idle-gib", "0.08",
    ]) == 0
    out = capsys.readouterr().out
    for name in (
        "card: localarc", "total_gib: 16", "idle_gib: 0.08", "headroom_floor_gib: 0.7",
        "headroom_fraction: 0.1", "headroom_gib: 1.6", "proposal_step_gib: 0.1", "cap_gib: 14.3",
    ):
        assert name in out
    assert "display_reserve_gib" not in out
    assert not _overlay_path().exists()
    assert cards.main([
        "propose", "--card", "a770", "--mode", "inference", "--total-gib", "16", "--idle-gib", "0",
    ]) == 2
    assert "shipped" in capsys.readouterr().err
    assert not _overlay_path().exists()


def test_a_dg2_family_name_reads_on_its_own_pci_and_refuses_the_shipped_pci(tmp_path, monkeypatch, capsys):
    """Arc A750 shares the DG2 family token with the shipped A770. Bytes stay the device's."""
    _write_overlay(_document({"localarc": _row(vram_gib=8, gpu_match="Arc A750")}))
    pci = tmp_path / "pci"
    _device(pci, "0000:03:00.0", "0x8086", "0x56a1", "0x030000")
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [{
        "device_name": "DG2 [Arc A750]",
        "mem_used": GIB,
        "mem_total": 8 * GIB,
        "mem_free": 7 * GIB,
    }])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    proc = str(tmp_path / "proc")
    reading = vram.reading("Arc A750", "localarc", "8", proc, str(pci))
    assert reading is not None
    assert reading["source"] == "nvtop"
    assert reading["total"] == 8 * GIB
    _nvtop(bin_, [_percent("DG2 [Arc A750]", "10%")])
    reading = vram.reading("Arc A750", "localarc", "8", proc, str(pci))
    assert reading is not None
    assert reading["source"] == "mem_util"
    assert reading["total"] == 8 * GIB
    _device(pci, "0000:04:00.0", "0x8086", "0x56a0", "0x030000")
    assert vram.reading("Arc A750", "localarc", "8", proc, str(pci)) is None
    err = capsys.readouterr().err
    assert "56a0" in err and "vram_gib cannot be the cap total" in err
    assert "select a770" not in err and "select " not in err
    assert "nvtop byte figures" in err
    assert "A770B_ALLOW_NO_NVTOP=1" in err and "draws no desktop" in err
    assert "does not name that device" not in err
    _nvtop(bin_, [{
        "device_name": "DG2 [Arc A750]",
        "mem_used": GIB,
        "mem_total": 8 * GIB,
        "mem_free": 7 * GIB,
    }])
    byte_reading = vram.reading("Arc A750", "localarc", "99", proc, str(pci))
    assert byte_reading["source"] == "nvtop"
    assert byte_reading["total"] == 8 * GIB


def test_a_local_vram_gib_above_mem_info_is_not_the_total(tmp_path, monkeypatch, capsys):
    _write_overlay(_document({"localarc": _row(vram_gib=99, gpu_match="Arc A750")}))
    pci = tmp_path / "pci"
    _device(pci, "0000:03:00.0", "0x8086", "0x56a1", "0x030000", mem_info=8 * GIB)
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [_percent("DG2 [Arc A750]", "10%")])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    assert vram.reading("Arc A750", "localarc", "99", str(tmp_path / "proc"), str(pci)) is None
    err = capsys.readouterr().err
    assert "mem_info_vram_total" in err and "cannot be the cap total" in err


def test_a_local_vram_gib_more_than_a_tenth_below_mem_info_is_not_the_total(tmp_path, monkeypatch, capsys):
    """A smaller declared total would turn the percentage into too little used memory."""
    _write_overlay(_document({"localarc": _row(vram_gib=8, gpu_match="Arc A750")}))
    pci = tmp_path / "pci"
    _device(pci, "0000:03:00.0", "0x8086", "0x56a1", "0x030000", mem_info=16 * GIB)
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [_percent("Arc A750", "50%")])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    assert vram.reading("Arc A750", "localarc", "8", str(tmp_path / "proc"), str(pci)) is None
    err = capsys.readouterr().err
    assert "0.1" in err and "mem_info_vram_total" in err and "cannot be the cap total" in err


def test_a_local_vram_gib_within_a_tenth_below_mem_info_stays_the_total(tmp_path, monkeypatch):
    _write_overlay(_document({"localarc": _row(vram_gib=15.9, gpu_match="Arc A750")}))
    pci = tmp_path / "pci"
    _device(pci, "0000:03:00.0", "0x8086", "0x56a1", "0x030000", mem_info=16 * GIB)
    bin_ = tmp_path / "bin"
    _nvtop(bin_, [_percent("Arc A750", "10%")])
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    reading = vram.reading("Arc A750", "localarc", "15.9", str(tmp_path / "proc"), str(pci))
    total = int(15.9 * 2**30)
    assert reading["source"] == "mem_util"
    assert reading["total"] == total
    assert reading["used"] == int(total * 11 / 100)


def test_detect_docstring_does_not_call_the_bar_evidence():
    text = cards.detect_discrete_arc.__doc__
    assert "not read" in text
    assert "shows that the card has its own memory" not in text
    assert "evidence" not in text.lower()


def test_an_integrated_intel_row_does_not_size_the_discrete_card(tmp_path):
    """A second Intel name, such as integrated Arc Graphics, must not leave one row to size the card."""
    root = tmp_path / "pci"
    _device(root, "0000:0e:00.0", "0x8086", "0x56a1", "0x030000")
    found = cards.detect_discrete_arc(root, [
        {"device_name": "Intel Arc Graphics", "mem_total": 2 * GIB, "bdf": "0000:00:02.0"},
        {"device_name": "Intel Arc A750", "mem_total": 8 * GIB},
    ])
    assert found["devices"] == []
    assert found["unverified"] == ["0000:0e:00.0"]


def test_one_intel_nvtop_row_still_sizes_the_card_beside_another_vendor(tmp_path):
    root = tmp_path / "pci"
    _device(root, "0000:0e:00.0", "0x8086", "0x56a1", "0x030000")
    found = cards.detect_discrete_arc(root, [
        {"device_name": "NVIDIA GeForce RTX 4090", "bdf": "0000:01:00.0", "mem_total": 24 * GIB},
        {"device_name": "Intel Arc A750", "mem_total": 8 * GIB},
    ])
    assert found["unverified"] == []
    assert found["devices"][0]["vram_bytes"] == 8 * GIB
    assert found["devices"][0]["vram_source"] == "nvtop"


def test_an_integrated_display_device_blocks_the_lone_nvtop_row(tmp_path):
    """0000:00:02.0 is visible without sudo. Its presence must not let one nvtop row size the card."""
    root = tmp_path / "pci"
    _device(root, "0000:00:02.0", "0x8086", "0x4680", "0x030000")
    _device(root, "0000:0e:00.0", "0x8086", "0x56a1", "0x030000")
    found = cards.detect_discrete_arc(root, [
        {"device_name": "Intel Arc A750", "mem_total": 8 * GIB},
    ])
    assert found["devices"] == []
    assert found["unverified"] == ["0000:0e:00.0"]
    assert found["integrated_display"] is True
    assert found["lone_row_blocked"] is True


def test_detect_names_the_missing_size_and_the_next_command(tmp_path, capsys):
    root = tmp_path / "pci"
    _device(root, "0000:00:02.0", "0x8086", "0x4680", "0x030000")
    _device(root, "0000:0c:00.0", "0x8086", "0xe20b", "0x030000")
    snapshot = tmp_path / "nvtop.json"
    snapshot.write_text(json.dumps([
        {"device_name": "Intel Arc", "mem_total": None},
    ]), encoding="utf-8")
    assert cards.main([
        "detect", "--pci-root", str(root), "--nvtop-json", str(snapshot),
    ]) == 2
    err = capsys.readouterr().err
    assert "mem_info_vram_total is missing" in err
    assert "no bus id" in err
    assert "no mem_total" in err
    assert "0000:00:02.0" in err
    assert "not a size" in err
    assert "A770B_CARD=b580" in err
    assert "propose" not in err
    assert "sudo" not in err
    assert cards.main([
        "detect", "--pci-root", str(root), "--nvtop-json", str(snapshot),
        "--card-bdf", "0000:0c:00.0",
    ]) == 2
    addressed = capsys.readouterr().err
    assert "A770B_CARD=b580" in addressed
    assert "propose" not in addressed


def test_detect_names_each_shipped_card_with_its_bus(tmp_path, capsys):
    """When a builder card and an encoder card are unverified, only the builder gets A770B_CARD."""
    root = tmp_path / "pci"
    _device(root, "0000:03:00.0", "0x8086", "0x56a0", "0x030000")
    _device(root, "0000:05:00.0", "0x8086", "0xe20b", "0x030000")
    assert cards.main(["detect", "--pci-root", str(root), "--no-nvtop"]) == 2
    err = capsys.readouterr().err
    assert "A770B_CARD=a770 for 0000:03:00.0" in err
    assert "A770B_CARD=b580" not in err
    assert "A770B_CARD_ROLE=builder" not in err
    assert "b580 at 0000:05:00.0" in err
    assert "not a builder card" in err
    assert "propose" not in err


def test_detect_keeps_nvtop_gap_and_encoder_only_role_advice(tmp_path, capsys):
    """detect still says nvtop supplied no rows and keeps A770B_CARD_ROLE=builder when only an encoder is found."""
    root = tmp_path / "pci"
    _device(root, "0000:05:00.0", "0x8086", "0xe20b", "0x030000")
    assert cards.main(["detect", "--pci-root", str(root), "--no-nvtop"]) == 2
    err = capsys.readouterr().err
    assert "nvtop supplied no rows" in err
    assert "setup did not read nvtop" not in err
    assert "A770B_CARD=b580 for 0000:05:00.0 and A770B_CARD_ROLE=builder." in err


def test_unverified_message_checks_builder_selection_and_role_override(tmp_path):
    """selected_card omits the set line only for a present builder or encoder + role=builder."""
    root = tmp_path / "pci"
    builder_bdf = "0000:03:00.0"
    encoder_bdf = "0000:05:00.0"
    other_builder_bdf = "0000:06:00.0"
    _device(root, builder_bdf, "0x8086", "0x56a0", "0x030000")
    _device(root, encoder_bdf, "0x8086", "0xe20b", "0x030000")
    _device(root, other_builder_bdf, "0x8086", "0xe223", "0x030000")

    enc_only = {"devices": [], "unverified": [encoder_bdf]}
    msg = cards._unverified_message(enc_only, None, root, selected_card="b580", selected_role="")
    assert "Next: set A770B_CARD_ROLE=builder." in msg
    assert "set A770B_CARD=" not in msg

    msg = cards._unverified_message(enc_only, None, root, selected_card="b580", selected_role="builder")
    assert "set A770B_CARD=" not in msg
    assert "A770B_CARD_ROLE=builder" not in msg

    both = {"devices": [], "unverified": [builder_bdf, encoder_bdf]}
    msg = cards._unverified_message(both, None, root, selected_card="b580")
    assert f"Next: set A770B_CARD=a770 for {builder_bdf}." in msg
    assert f"b580 at {encoder_bdf} has role encoder and is not a builder card." in msg
    assert "set A770B_CARD=b580" not in msg
    assert "A770B_CARD_ROLE=builder" not in msg

    verified_plus_unverified_builder = {
        "devices": [{"bdf": builder_bdf, "pci": "8086:56a0"}],
        "unverified": [other_builder_bdf],
    }
    msg = cards._unverified_message(verified_plus_unverified_builder, None, root, selected_card="a770")
    assert "set A770B_CARD=" not in msg

    verified_builder_unverified_enc = {
        "devices": [{"bdf": builder_bdf, "pci": "8086:56a0"}],
        "unverified": [encoder_bdf],
    }
    msg = cards._unverified_message(verified_builder_unverified_enc, None, root, selected_card="b580")
    assert f"Next: set A770B_CARD=a770 for {builder_bdf}." in msg
    assert "not a builder card" in msg

    msg = cards._unverified_message(verified_builder_unverified_enc, None, root, selected_card="a770")
    assert "set A770B_CARD=" not in msg
    assert "not a builder card" in msg


def test_detect_an_unknown_pci_id_still_names_propose(tmp_path, capsys):
    """A PCI id that is not in config/cards.json has no A770B_CARD to set."""
    root = tmp_path / "pci"
    _device(root, "0000:0c:00.0", "0x8086", "0x56a1", "0x030000")
    assert cards.main(["detect", "--pci-root", str(root), "--no-nvtop"]) == 2
    err = capsys.readouterr().err
    assert "propose" in err
    assert "--total-gib" in err
    assert "A770B_CARD=" not in err


def test_a_prefetchable_bar_is_not_a_vram_size(tmp_path, capsys):
    root = tmp_path / "pci"
    sixteen = "0x0000000000000000 0x00000003ffffffff 0x0000000000002200\n"
    small = "0x0000000000000000 0x000000000fffffff 0x0000000000002200\n"
    _device(root, "0000:0c:00.0", "0x8086", "0xe20b", "0x030000", resource=sixteen)
    found = cards.detect_discrete_arc(root)
    assert found["devices"] == []
    assert found["unverified"] == ["0000:0c:00.0"]
    sized = cards.detect_discrete_arc(root, [{
        "bdf": "0000:0c:00.0", "device_name": "Intel Arc B580", "mem_total": 12 * GIB,
    }])
    assert sized["devices"][0]["vram_bytes"] == 12 * GIB
    assert sized["devices"][0]["vram_source"] == "nvtop"
    nvidia = cards.detect_discrete_arc(root, [{
        "device_name": "NVIDIA GeForce RTX 4090", "mem_total": 24 * GIB,
    }])
    assert nvidia["devices"] == []
    assert nvidia["unverified"] == ["0000:0c:00.0"]
    lone = tmp_path / "one"
    _device(lone, "0000:0d:00.0", "0x8086", "0x56a1", "0x030000", resource=small)
    intel = cards.detect_discrete_arc(lone, [{"device_name": "Intel Arc A750", "mem_total": 8 * GIB}])
    assert intel["devices"][0]["vram_bytes"] == 8 * GIB
    assert intel["devices"][0]["vram_source"] == "nvtop"
    # 0xe20b is a shipped card. The BAR sentence stays, and the next command is
    # A770B_CARD. --total-gib belongs to propose, which this id must not name.
    assert cards.main(["detect", "--pci-root", str(root), "--no-nvtop"]) == 2
    err = capsys.readouterr().err
    assert "not a size" in err
    assert "A770B_CARD=b580" in err
    assert "propose" not in err
    assert "--total-gib" not in err


def test_vk_device_select_must_be_the_local_pci_and_oneapi_must_not_name_a_shipped_one():
    vk_path = _write_overlay(_document({"localarc": _row(vk_device_select="8086:56a0!")}))
    with pytest.raises(cards.CardsError) as vk_caught:
        cards.load_card_set(SHIPPED)
    vk_message = str(vk_caught.value)
    assert str(vk_path) in vk_message and "8086:56a1!" in vk_message and "Fix:" in vk_message
    bare = _write_overlay(_document({"localarc": _row(vk_device_select="8086:56a1")}))
    with pytest.raises(cards.CardsError) as bare_caught:
        cards.load_card_set(SHIPPED)
    assert "8086:56a1!" in str(bare_caught.value) and str(bare) in str(bare_caught.value)
    oneapi_path = _write_overlay(_document({
        "localarc": _row(oneapi_selector="level_zero:8086:e20b"),
    }))
    with pytest.raises(cards.CardsError) as oneapi_caught:
        cards.load_card_set(SHIPPED)
    oneapi_message = str(oneapi_caught.value)
    assert str(oneapi_path) in oneapi_message and "8086:e20b" in oneapi_message and "Fix:" in oneapi_message
    _write_overlay()
    found = cards.load_card_set(SHIPPED)
    assert found.cards["localarc"]["vk_device_select"] == "8086:56a1!"
    assert found.cards["localarc"]["oneapi_selector"] == "level_zero:gpu"


def test_a_relative_xdg_config_home_is_treated_as_unset(monkeypatch, tmp_path):
    home = tmp_path / "home"
    poison = tmp_path / "relative-config" / "a770-builder" / "cards.local.json"
    poison.parent.mkdir(parents=True)
    poison.write_text("{", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative-config")
    found = cards.load_card_set(SHIPPED)
    assert "localarc" not in found.cards
    assert found.cards["a770"]["vram_gib"] == 16
    assert found.local_path is None


def test_propose_inference_accepts_a_zero_display_reserve(capsys):
    got = cards.propose_cap_gib("16", "0.08", "inference", "0")
    assert got["cap_gib"] == Decimal("14.3")
    assert got["display_reserve_gib"] is None
    assert cards.propose_cap_gib("16", "0.08", "inference", "0.0")["cap_gib"] == Decimal("14.3")
    assert cards.main([
        "propose", "--card", "localarc", "--mode", "inference",
        "--total-gib", "16", "--idle-gib", "0.08", "--display-reserve-gib", "0",
    ]) == 0
    assert "cap_gib: 14.3" in capsys.readouterr().out
    with pytest.raises(cards.CardsError) as caught:
        cards.propose_cap_gib("16", "0.08", "inference", "0.5")
    assert "display_reserve_gib" in str(caught.value) and "Fix:" in str(caught.value)


def test_doctor_reads_a_cards_file_whose_name_starts_with_a_dash(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    shutil.copy(SHIPPED, folder / "-cards.json")
    got = subprocess.run(
        ["bash", str(DOCTOR_SH), "doctor"], capture_output=True, text=True, cwd=folder,
        env=_offline_doctor_env(tmp_path, A770B_CARD="nope", A770B_CARDS_FILE="-cards.json"),
    )
    assert any(
        line.startswith("MISSING input A770B_CARD=nope") and "a770, b70" in line
        for line in got.stdout.splitlines()
    ), got.stdout


def test_doctor_names_the_update_when_the_card_loader_is_absent(tmp_path):
    project = tmp_path / "checkout"
    (project / "harness").mkdir(parents=True)
    shutil.copy(ROOT / "harness" / "env.sh", project / "harness" / "env.sh")
    got = subprocess.run(
        ["bash", str(DOCTOR_SH), "doctor"], capture_output=True, text=True, cwd=ROOT,
        env=_offline_doctor_env(tmp_path, A770B_PROJECT=str(project), A770B_CARD=""),
    )
    assert any(
        line.startswith("MISSING cards:") and "cards.py" in line and "update" in line.lower()
        for line in got.stdout.splitlines()
    ), got.stdout + got.stderr


def _capture_scratch(monkeypatch):
    captured = {}
    real = ql.shutil.rmtree

    def spy(path, *args, **kwargs):
        cards_path = os.path.join(path, "config", "cards.json")
        if os.path.isfile(cards_path):
            captured["bytes"] = Path(cards_path).read_bytes()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(ql.shutil, "rmtree", spy)
    return captured


def _export(tmp_path, monkeypatch, card):
    monkeypatch.setenv("A770B_QUALIFY_KIT_PROMPT_TOKENS", "1000")
    monkeypatch.setenv("A770B_CARD", card)
    monkeypatch.setenv("A770B_CARD_MODE", "inference")
    captured = _capture_scratch(monkeypatch)
    plan = ql.build_plan(qualify_tests._gguf_args(["--ctx", "131072"]))
    job = qualify_tests._job(tmp_path, plan)
    stats = qualify_tests._stats()
    (job / "evidence" / "collected.json").write_text(json.dumps(qualify_tests._measured_collected(stats)))
    ql.summarise(str(job))
    out = tmp_path / "row.json"
    ql.export_job(str(job), str(out), False)
    return captured, out


def test_export_without_a_local_file_copies_the_shipped_cards(tmp_path, monkeypatch):
    captured, _out = _export(tmp_path, monkeypatch, "a770")
    assert captured["bytes"] == SHIPPED.read_bytes()


def test_export_with_a_local_card_reaches_the_profiles_check(tmp_path, monkeypatch):
    _write_overlay()
    captured, _out = _export(tmp_path, monkeypatch, "localarc")
    document = json.loads(captured["bytes"].decode("utf-8"))
    assert "localarc" in document["cards"]
    assert document["cards"]["a770"]["vram_gib"] == 16


def test_export_refuses_a_malformed_local_file(tmp_path, monkeypatch):
    path = _write_overlay()
    path.write_text("{", encoding="utf-8")
    with pytest.raises(ql.QualifyError) as caught:
        _export(tmp_path, monkeypatch, "a770")
    assert caught.value.code == 4
    assert str(path) in str(caught.value) and "Fix:" in str(caught.value)
