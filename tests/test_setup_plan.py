"""The setup plan is read-only: it prints, and it does not install or download.

Stubs stand in for host tools. HOME, the config directory and the data directory
are temporary, so a plan run cannot touch the account that launched the test.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "local-build" / "scripts" / "local-build.sh"
JSON_KEYS = (
    "host", "tools", "card", "config", "engines", "models",
    "opencode", "choices", "actions", "package_commands",
)
APPLY_LINE = (
    "setup --apply is not built in this release; setup --plan prints what it would do"
)
# python3 stays on PATH: the command itself is Python, so a printed plan has it.
FEDORA_LINE = (
    "sudo dnf install bubblewrap socat curl git-core util-linux-core "
    "coreutils util-linux nvtop moby-engine docker-cli docker-compose docker-buildx"
)
DEBIAN_LINE = (
    "sudo apt install bubblewrap socat curl git util-linux coreutils "
    "nvtop docker-ce docker-ce-cli docker-compose-plugin docker-buildx-plugin"
)
OTHER_LINE = (
    "bubblewrap socat curl git-core util-linux-core coreutils util-linux "
    "nvtop moby-engine docker-cli docker-compose docker-buildx"
)
RHEL_LINE = (
    "bubblewrap socat curl git-core util-linux-core coreutils util-linux "
    "nvtop docker-cli docker-compose docker-buildx"
)
FEDORA_NAMES_NOTE = (
    "The package names shown are Fedora's and may differ on this distribution."
)
VERSION_ARGV = {
    "bwrap": ["--version"],
    "socat": ["-V"],
    "uv": ["--version"],
    "curl": ["--version"],
    "git": ["--version"],
    "flock": ["--version"],
    "timeout": ["--version"],
    "setpriv": ["--version"],
    "nvtop": ["--version"],
    "docker": ["--version"],
    "opencode": ["--version"],
}
FORBIDDEN = (
    "sudo", "dnf", "apt", "apt-get", "yum", "pacman", "zypper", "apk", "rpm", "dpkg",
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(roots):
    """Path, size and hash of every file, plus every directory, under the roots."""
    rows = []
    for root in roots:
        if not root.exists():
            rows.append(("absent", str(root), 0, ""))
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            rows.append(("dir", dirpath, 0, ""))
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.is_symlink():
                    rows.append(("link", str(path), 0, os.readlink(path)))
                elif path.is_file():
                    rows.append(("file", str(path), path.stat().st_size, _sha(path)))
    return rows


def _write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _tool_stub(directory: Path, name: str, log_path: Path, version: str) -> None:
    _write_stub(
        directory,
        name,
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$0 $*\" >> {sh_quote(log_path)}\n"
        f"printf '%s\\n' '{version}'\n"
        "exit 0\n",
    )


def _opencode_stub(directory: Path, log_path: Path, version: str) -> None:
    # The real binary creates this directory on a version query.
    _write_stub(
        directory,
        "opencode",
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$0 $*\" >> {sh_quote(log_path)}\n"
        'if [ -n "${XDG_CONFIG_HOME:-}" ]; then\n'
        '  mkdir -p -- "$XDG_CONFIG_HOME/opencode"\n'
        "fi\n"
        f"printf '%s\\n' '{version}'\n"
        "exit 0\n",
    )


def sh_quote(path: Path) -> str:
    return "'" + str(path).replace("'", "'\\''") + "'"


def _docker_stub(directory: Path, log_path: Path) -> None:
    quoted = sh_quote(log_path)
    _write_stub(
        directory,
        "docker",
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$0 $*\" >> {quoted}\n"
        'if [ "$1" = "--version" ]; then echo "Docker version 26.0.0"; exit 0; fi\n'
        'if [ "$1" = "compose" ] && [ "$2" = "version" ]; then echo "Docker Compose version 2.29.0"; exit 0; fi\n'
        'if [ "$1" = "buildx" ] && [ "$2" = "version" ]; then echo "docker-buildx 0.16.0"; exit 0; fi\n'
        "exit 3\n",
    )


def _forbid_stub(directory: Path, name: str, log_path: Path) -> None:
    _write_stub(
        directory,
        name,
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$0 $*\" >> {sh_quote(log_path)}\n"
        "exit 9\n",
    )


def _layout(tmp: Path, *, tools: bool, uv_text: str = "uv 0.13.4", opencode: bool = False):
    home = tmp / "home"
    xdg = tmp / "xdg"
    data = tmp / "data"
    bindir = tmp / "bin"
    pci = tmp / "pci"
    dri = tmp / "dri"
    for path in (home, xdg / "a770-builder", data, bindir, pci, dri):
        path.mkdir(parents=True)
    (home / ".keep").write_text("keep\n", encoding="utf-8")
    (xdg / "a770-builder" / ".keep").write_text("keep\n", encoding="utf-8")
    (data / ".keep").write_text("keep\n", encoding="utf-8")
    log_path = tmp / "calls.log"
    log_path.write_text("", encoding="utf-8")
    # Shell helpers stay. The probed tools and the package managers do not,
    # so a plan cannot see or run the host's copies.
    hidden = set(VERSION_ARGV) | set(FORBIDDEN)
    for directory in ("/usr/bin", "/bin"):
        for entry in Path(directory).iterdir():
            if entry.name in hidden or (bindir / entry.name).exists():
                continue
            if entry.is_file() and os.access(entry, os.X_OK):
                (bindir / entry.name).symlink_to(entry)
    if not (bindir / "python3").exists():
        (bindir / "python3").symlink_to("/usr/bin/python3")
    for name in FORBIDDEN:
        _forbid_stub(bindir, name, log_path)
    if tools:
        for name, text in (
            ("bwrap", "bubblewrap 0.8.0"),
            ("socat", "socat version 1.8.0"),
            ("uv", uv_text),
            ("curl", "curl 8.0.0"),
            ("git", "git version 2.45.0"),
            ("flock", "flock from util-linux 2.40"),
            ("timeout", "timeout (GNU coreutils) 9.5"),
            ("setpriv", "setpriv from util-linux 2.40"),
            ("nvtop", "nvtop version 3.1.0"),
        ):
            _tool_stub(bindir, name, log_path, text)
        _docker_stub(bindir, log_path)
    if opencode:
        _opencode_stub(bindir, log_path, "1.19.6")
    os_release = tmp / "os-release"
    os_release.write_text('ID=fedora\nVERSION_ID=44\n', encoding="utf-8")
    env = {
        # Only this directory. A later system directory would make a missing tool look present.
        "PATH": str(bindir),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg),
        "A770B_DATA": str(data),
        "A770B_PROJECT": str(ROOT),
        "SETUP_PLAN_OS_RELEASE": str(os_release),
        "SETUP_PLAN_PCI_ROOT": str(pci),
        "SETUP_PLAN_DRI": str(dri),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    return {
        "home": home,
        "xdg": xdg,
        "data": data,
        "bindir": bindir,
        "pci": pci,
        "dri": dri,
        "log": log_path,
        "os_release": os_release,
        "env": env,
    }


def _run(layout, args):
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), "setup", *args],
        capture_output=True,
        text=True,
        env=layout["env"],
        cwd=str(ROOT),
        check=False,
    )


def _assert_calls(layout, *, allow_opencode: bool = False):
    text = layout["log"].read_text(encoding="utf-8")
    for line in text.splitlines():
        parts = line.split()
        name = Path(parts[0]).name
        argv = parts[1:]
        assert name not in FORBIDDEN, line
        if name == "docker":
            assert argv in (["--version"], ["compose", "version"], ["buildx", "version"]), line
            continue
        if name == "opencode":
            assert allow_opencode and argv == ["--version"], line
            continue
        assert name in VERSION_ARGV and argv == VERSION_ARGV[name], line
        for word in ("pull", "clone", "fetch", "build", "inspect"):
            assert word not in argv


def _roots(layout):
    return (layout["home"], layout["xdg"], layout["data"])


def test_plan_is_read_only_and_covers_each_section(tmp_path):
    layout = _layout(tmp_path, tools=True)
    (layout["dri"] / "card0").write_text("", encoding="utf-8")
    (layout["dri"] / "renderD128").write_text("", encoding="utf-8")
    before = _snapshot(_roots(layout))
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    text = result.stdout
    assert "distribution: fedora" in text
    assert "version: 44" in text
    assert "kernel:" in text
    assert "root: no" in text
    assert "no discrete Arc card under" in text
    assert "cards.local.json" not in text
    assert "A770B_CARD: not set" in text
    assert "dri cards: card0" in text
    assert "dri renders: renderD128" in text
    assert "group render:" in text
    assert "group video:" in text
    for name in (
        "python3", "bwrap", "socat", "uv", "curl", "git", "flock",
        "timeout", "setpriv", "nvtop", "docker", "docker compose", "docker buildx",
    ):
        assert f"{name}: present" in text
    assert "needs >=" not in text
    assert "install: NEW" in text
    assert "a later apply will write A770B_SWITCH=ask" in text
    assert "user builder.env: absent" in text
    assert "project builder.env: absent" in text
    assert "engines.lock.json: absent" in text
    assert "OpenCode 1 is not selected" in text
    assert "local-build.sh setup-opencode --yes" in text
    assert "size: not known" in text
    assert "sha256:" in text
    recipes = json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))["recipes"]
    assert "none preselected" in text
    assert text.count("Engines (data=") == 1
    for name in recipes:
        assert name in text
        assert recipes[name]["estimated_size_gb"] > 0
    assert "Engine" in text and "plan:" in text
    recipe_at = text.index("  recipe:")
    plan_at = text.index("    Engine ")
    assert plan_at > recipe_at
    action1 = next(line for line in text.splitlines() if line.startswith("  1."))
    assert "A770B_MODELS" not in action1
    assert "A770B_SEAT" not in action1
    assert "profiled models are suggestions" in text
    assert "local-build.sh models" in text
    assert "local-build.sh fetch <profile>" in text
    assert "These commands are printed, never executed." in text
    assert "sudo dnf install" not in text
    assert "sudo apt install" not in text
    assert "writing:" in text
    assert "downloading/building:" in text
    for number in range(1, 7):
        assert f"{number}." in text
    assert "publishes no images" in text
    assert text.rstrip("\n").splitlines()[-1].startswith("nothing was changed")
    assert "not available in this release" in text
    assert "local-build.sh setup --apply --yes" in text.splitlines()[-1]
    assert _snapshot(_roots(layout)) == before
    _assert_calls(layout)
    # The same proof with a binary that creates the OpenCode config directory.
    probed = _layout(tmp_path / "opencode-probe", tools=True, opencode=True)
    command_tmp = tmp_path / "opencode-probe-tmp"
    command_tmp.mkdir()
    probed["env"]["TMPDIR"] = str(command_tmp)
    before = _snapshot(_roots(probed))
    result = _run(probed, ["--plan"])
    assert result.returncode == 0, result.stderr
    assert "OpenCode 1 is already selected" in result.stdout
    assert "version: 1.19.6" in result.stdout
    assert _snapshot(_roots(probed)) == before
    assert list(command_tmp.iterdir()) == []
    _assert_calls(probed, allow_opencode=True)


def test_plan_flag_matches_the_plain_command(tmp_path):
    layout = _layout(tmp_path, tools=True)
    plain = _run(layout, [])
    flagged = _run(layout, ["--plan"])
    assert plain.returncode == 0 and flagged.returncode == 0
    assert plain.stdout == flagged.stdout


def test_json_uses_the_stable_keys(tmp_path):
    layout = _layout(tmp_path, tools=True)
    before = _snapshot(_roots(layout))
    result = _run(layout, ["--json"])
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    plan = json.loads(result.stdout)
    assert tuple(plan) == JSON_KEYS
    assert plan["host"]["id"] == "fedora"
    assert plan["host"]["root"] is False
    assert plan["config"]["install"] == "NEW"
    assert plan["choices"]["engines_preselected"] is False
    assert "nothing was changed" in plan["choices"]["unchanged"]
    assert plan["models"]["commands"] == [
        "local-build.sh models",
        "local-build.sh fetch <profile>",
    ]
    assert any(row["kind"] == "writing" for row in plan["actions"])
    assert any(row["kind"] == "downloading/building" for row in plan["actions"])
    assert _snapshot(_roots(layout)) == before
    _assert_calls(layout)


def test_apply_refuses_and_creates_nothing(tmp_path):
    layout = _layout(tmp_path, tools=True)
    before = _snapshot(_roots(layout))
    result = _run(layout, ["--apply", "--yes"])
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.strip() == APPLY_LINE
    assert layout["log"].read_text(encoding="utf-8") == ""
    assert _snapshot(_roots(layout)) == before


def test_bad_flags_name_themselves(tmp_path):
    layout = _layout(tmp_path, tools=False)
    cases = (
        (["--bogus"], "--bogus"),
        (["--models", "relative"], "--models"),
        (["--models", "/tmp/ok:relative"], "--models"),
        (["--store"], "--store"),
        (["--download-dir", "relative"], "--download-dir"),
        (["--seat-repo", ""], "--seat-repo"),
        (["--engines", "not-a-recipe"], "--engines"),
        (["--engines", ""], "--engines"),
        (["leftover"], "leftover"),
        (["--download-dir", "/tmp/setup-plan-a", "--download-dir", "/tmp/setup-plan-b"], "--download-dir"),
        (["--seat-repo", "/tmp/setup-plan-a", "--seat-repo", "/tmp/setup-plan-b"], "--seat-repo"),
        (["--engines", "llama-vulkan", "--engines", "llama-vulkan"], "--engines"),
    )
    for args, flag in cases:
        result = _run(layout, args)
        assert result.returncode == 2, args
        assert flag in result.stderr, (args, result.stderr)
        assert result.stderr.count(flag) == 1
        assert result.stdout == ""


def test_choices_are_printed_and_none_are_preselected_without_engines(tmp_path):
    layout = _layout(tmp_path, tools=True)
    models = "/tmp/setup-plan-models-a:/tmp/setup-plan-models-b"
    store = "/tmp/setup-plan-store"
    download = "/tmp/setup-plan-download"
    refuse = "/tmp/setup-plan-refuse"
    seat = "/tmp/setup-plan-seat"
    recipes = list(json.loads((ROOT / "config" / "engines.json").read_text(encoding="utf-8"))["recipes"])
    chosen = recipes[0]
    result = _run(layout, [
        "--engines", chosen,
        "--models", models,
        "--store", store,
        "--download-dir", download,
        "--refuse", refuse,
        "--seat-repo", seat,
    ])
    assert result.returncode == 0, result.stderr
    text = result.stdout
    assert f"chosen: {chosen}" in text
    assert "none preselected" not in text
    assert "/tmp/setup-plan-models-a" in text
    assert "/tmp/setup-plan-models-b" in text
    assert store in text
    assert download in text
    assert refuse in text
    assert seat in text
    last = text.rstrip("\n").splitlines()[-1]
    assert f"--engines {chosen}" in last
    assert "--models" in last
    assert "not available in this release" in last
    action1 = next(line for line in text.splitlines() if line.startswith("  1."))
    assert "A770B_MODELS" in action1
    assert "A770B_MODEL_STORE" in action1
    assert "A770B_DOWNLOAD_DIR" in action1
    assert "A770B_REFUSE" in action1
    assert "A770B_SEAT" in action1
    _assert_calls(layout)


def test_upgraded_host_does_not_plan_to_overwrite_the_switch(tmp_path):
    layout = _layout(tmp_path, tools=True)
    secret = "super-secret-value"
    env_file = layout["xdg"] / "a770-builder" / "builder.env"
    env_file.write_text(
        f"A770B_MODELS=/tmp/setup-plan-from-file\nHF_TOKEN={secret}\n",
        encoding="utf-8",
    )
    before = _snapshot(_roots(layout))
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert "install: UPGRADED" in result.stdout
    assert "will not write A770B_SWITCH=ask" in result.stdout
    assert "HF_TOKEN" in result.stdout
    assert secret not in result.stdout
    assert "/tmp/setup-plan-from-file" in result.stdout
    assert _snapshot(_roots(layout)) == before


def test_switch_already_set_stays_upgraded(tmp_path):
    layout = _layout(tmp_path, tools=True)
    env_file = layout["xdg"] / "a770-builder" / "builder.env"
    env_file.write_text("A770B_SWITCH=ask\n", encoding="utf-8")
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert "install: UPGRADED" in result.stdout
    assert "A770B_SWITCH is already set" in result.stdout
    assert "ask" not in result.stdout.split("keys:", 1)[-1].split("\n", 1)[0] or "A770B_SWITCH" in result.stdout


def test_missing_tools_print_the_family_package_line(tmp_path):
    families = (
        ("ID=fedora\nVERSION_ID=44\n", FEDORA_LINE, False),
        ("ID=ubuntu\nID_LIKE=debian\nVERSION_ID=24.04\n", DEBIAN_LINE, False),
        ("ID=alpine\nVERSION_ID=3.20\n", OTHER_LINE, True),
        ("ID=centos\nID_LIKE=rhel fedora\nVERSION_ID=9\n", RHEL_LINE, True),
        ("ID=ol\nID_LIKE=fedora\nVERSION_ID=9.4\n", RHEL_LINE, True),
    )
    for body, expected, names_may_differ in families:
        layout = _layout(tmp_path / body.split("=", 1)[1].split("\n", 1)[0], tools=False)
        layout["os_release"].write_text(body, encoding="utf-8")
        before = _snapshot(_roots(layout))
        result = _run(layout, ["--plan"])
        assert result.returncode == 0, result.stderr
        assert expected in result.stdout
        shown = [
            line.strip() for line in result.stdout.splitlines() if expected in line
        ]
        assert shown == [expected]
        assert " uv " not in f" {shown[0]} "
        if names_may_differ:
            assert FEDORA_NAMES_NOTE in result.stdout
            assert "sudo dnf install" not in result.stdout
            assert "sudo apt install" not in result.stdout
        else:
            assert FEDORA_NAMES_NOTE not in result.stdout
        if body.startswith("ID=centos") or body.startswith("ID=ol"):
            assert "moby-engine" not in result.stdout
            assert "docker-cli" in shown[0]
            assert "package names only; the Fedora docker package is not used here" not in result.stdout
        assert "These commands are printed, never executed." in result.stdout
        assert "uv 0.13.4 or newer is not a distribution package" in result.stdout
        assert "Next: follow the uv installation page in docs/src/prerequisites.md" in result.stdout
        if "ID=ubuntu" in body:
            assert "first add Docker's apt repository (docs/src/prerequisites.md)" in result.stdout
        assert "uv: missing" in result.stdout
        assert layout["log"].read_text(encoding="utf-8") == ""
        assert _snapshot(_roots(layout)) == before


def test_old_uv_is_named_and_is_not_a_distribution_package(tmp_path):
    layout = _layout(tmp_path, tools=True, uv_text="uv 0.9.0")
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert "uv: present uv 0.9.0 (needs >= 0.13.4)" in result.stdout
    assert "uv 0.13.4 or newer is not a distribution package" in result.stdout
    assert "Next: follow the uv installation page in docs/src/prerequisites.md" in result.stdout
    assert "sudo dnf install" not in result.stdout
    _assert_calls(layout)


def test_uv_minimum_matches_env_sh():
    plan = (ROOT / "harness" / "setup_plan.py").read_text(encoding="utf-8")
    match = re.search(r"UV_MIN = \((\d+), (\d+), (\d+)\)", plan)
    assert match
    minimum = ".".join(match.groups())
    env = (ROOT / "harness" / "env.sh").read_text(encoding="utf-8")
    floors = set(re.findall(r"need (\d+\.\d+\.\d+) or newer", env))
    assert floors == {minimum}
    pairs = re.findall(
        r'"(\d+\.\d+\.\d+)" "\$_uvx?_ver" \| sort -V \| head -1\)" != "(\d+\.\d+\.\d+)"',
        env,
    )
    assert len(pairs) == 2
    for left, right in pairs:
        assert left == minimum
        assert right == minimum


def test_socat_version_comes_from_the_first_line_that_has_one(tmp_path):
    layout = _layout(tmp_path, tools=True)
    _write_stub(
        layout["bindir"],
        "socat",
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$0 $*\" >> {sh_quote(layout['log'])}\n"
        "printf '%s\\n' 'socat by its authors'\n"
        "printf '%s\\n' 'socat version 1.8.0.0 on this host'\n"
        "exit 0\n",
    )
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert "socat: present socat version 1.8.0.0 on this host" in result.stdout
    assert "socat: present socat by its authors" not in result.stdout
    _assert_calls(layout)


def _pci_device(root: Path, bdf: str, vendor: str, device: str, *, vram: str | None):
    path = root / bdf
    path.mkdir()
    (path / "vendor").write_text(f"0x{vendor}\n", encoding="utf-8")
    (path / "device").write_text(f"0x{device}\n", encoding="utf-8")
    (path / "class").write_text("0x030000\n", encoding="utf-8")
    if vram is not None:
        (path / "mem_info_vram_total").write_text(vram, encoding="utf-8")


def test_unverified_shipped_pci_matches_and_prints_the_next_line(tmp_path):
    layout = _layout(tmp_path, tools=True)
    cards = json.loads((ROOT / "config" / "cards.json").read_text(encoding="utf-8"))["cards"]
    card_id, row = next(iter(cards.items()))
    vendor, device = row["pci"].split(":")
    bdf = "0000:03:00.0"
    _pci_device(layout["pci"], bdf, vendor, device, vram=None)
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert f"row: {card_id} pci {row['pci']} bdf {bdf} size unverified" in result.stdout
    assert f"Next: set A770B_CARD={card_id} for {bdf}" in result.stdout
    assert "cards.local.json" not in result.stdout


def test_unknown_pci_id_has_one_propose_next_step(tmp_path):
    layout = _layout(tmp_path, tools=True)
    bdf = "0000:04:00.0"
    _pci_device(layout["pci"], bdf, "8086", "ffff", vram=None)
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert f"no discrete Arc card row matches {bdf}." in result.stdout
    assert "config/builder.env.example" not in result.stdout
    assert "The pattern is" not in result.stdout
    assert "Name a card in cards.local.json" not in result.stdout
    nexts = [line for line in result.stdout.splitlines() if "Next:" in line]
    assert len(nexts) == 1
    assert "python3 harness/cards.py propose --card <id> --mode inference" in nexts[0]
    assert "Next: set A770B_CARD=" not in result.stdout


def test_known_and_unknown_devices_name_the_unmatched_address(tmp_path):
    layout = _layout(tmp_path, tools=True)
    cards = json.loads((ROOT / "config" / "cards.json").read_text(encoding="utf-8"))["cards"]
    card_id, row = next(iter(cards.items()))
    vendor, device = row["pci"].split(":")
    known = "0000:03:00.0"
    unknown = "0000:04:00.0"
    _pci_device(layout["pci"], known, vendor, device, vram="1073741824")
    _pci_device(layout["pci"], unknown, "8086", "ffff", vram="1073741824")
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert f"row: {card_id} pci {row['pci']} bdf {known}" in result.stdout
    assert f"no discrete Arc card row matches {unknown}." in result.stdout
    assert "no discrete Arc card row matches." not in result.stdout
    assert "Name a card in cards.local.json" not in result.stdout
    nexts = [line for line in result.stdout.splitlines() if "Next:" in line]
    assert len(nexts) == 1
    assert "python3 harness/cards.py propose --card <id> --mode inference" in nexts[0]


def test_local_only_row_gets_the_set_card_line(tmp_path):
    layout = _layout(tmp_path, tools=True)
    pci = "8086:56a1"
    bdf = "0000:05:00.0"
    _pci_device(layout["pci"], bdf, "8086", "56a1", vram=None)
    document = {
        "schema": 1,
        "cards": {
            "localarc": {
                "pci": pci,
                "vram_gib": 8,
                "gpu_match": "LocalOnly",
                "vk_device_select": "8086:56a1!",
                "oneapi_selector": "level_zero:local",
                "role": "builder",
            }
        },
    }
    overlay = layout["xdg"] / "a770-builder" / "cards.local.json"
    overlay.write_text(json.dumps(document), encoding="utf-8")
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert f"row: localarc pci {pci} bdf {bdf} size unverified" in result.stdout
    assert f"Next: set A770B_CARD=localarc for {bdf}." in result.stdout
    assert "harness/cards.py propose" not in result.stdout


def test_action_lists_store_download_and_refuse_only_when_flagged(tmp_path):
    layout = _layout(tmp_path, tools=True)
    env_file = layout["xdg"] / "a770-builder" / "builder.env"
    env_file.write_text(
        "A770B_MODEL_STORE=/tmp/setup-plan-store-env\n"
        "A770B_DOWNLOAD_DIR=/tmp/setup-plan-download-env\n"
        "A770B_REFUSE=/tmp/setup-plan-refuse-env\n",
        encoding="utf-8",
    )
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    action1 = next(line for line in result.stdout.splitlines() if line.startswith("  1."))
    assert "A770B_MODEL_STORE" not in action1
    assert "A770B_DOWNLOAD_DIR" not in action1
    assert "A770B_REFUSE" not in action1
    assert "/tmp/setup-plan-store-env" in result.stdout
    flagged = _run(layout, [
        "--store", "/tmp/setup-plan-store",
        "--download-dir", "/tmp/setup-plan-download",
        "--refuse", "/tmp/setup-plan-refuse",
    ])
    assert flagged.returncode == 0, flagged.stderr
    action1 = next(line for line in flagged.stdout.splitlines() if line.startswith("  1."))
    assert "A770B_MODEL_STORE" in action1
    assert "A770B_DOWNLOAD_DIR" in action1
    assert "A770B_REFUSE" in action1


def test_named_card_is_reported_set_and_unset(tmp_path):
    layout = _layout(tmp_path, tools=True)
    cards = json.loads((ROOT / "config" / "cards.json").read_text(encoding="utf-8"))["cards"]
    card_id = next(iter(cards))
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert "A770B_CARD: not set" in result.stdout
    env_file = layout["xdg"] / "a770-builder" / "builder.env"
    env_file.write_text(f"A770B_CARD={card_id}\nHF_TOKEN=super-secret-value\n", encoding="utf-8")
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert f"A770B_CARD: set to {card_id} (known row)" in result.stdout
    assert "super-secret-value" not in result.stdout
    layout["env"]["A770B_CARD"] = "not-a-card"
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert "A770B_CARD: set to not-a-card (not a known row)" in result.stdout


def test_unknown_engine_size_is_not_guessed(tmp_path):
    layout = _layout(tmp_path, tools=True)
    catalog = tmp_path / "engines.json"
    catalog.write_text(
        json.dumps({"schema": 1, "recipes": {"sample": {"engine": "sample"}}}),
        encoding="utf-8",
    )
    layout["env"]["A770B_ENGINES_FILE"] = str(catalog)
    result = _run(layout, ["--engines", "sample"])
    assert result.returncode == 0, result.stderr
    assert "size: not known" in result.stdout
    assert "recipe: sample" in result.stdout
    _assert_calls(layout)


def test_matching_card_row_is_named(tmp_path):
    layout = _layout(tmp_path, tools=True)
    cards = json.loads((ROOT / "config" / "cards.json").read_text(encoding="utf-8"))["cards"]
    card_id, row = next(iter(cards.items()))
    vendor, device = row["pci"].split(":")
    bdf = layout["pci"] / "0000:03:00.0"
    bdf.mkdir()
    (bdf / "vendor").write_text(f"0x{vendor}\n", encoding="utf-8")
    (bdf / "device").write_text(f"0x{device}\n", encoding="utf-8")
    (bdf / "class").write_text("0x030000\n", encoding="utf-8")
    (bdf / "mem_info_vram_total").write_text("1073741824\n", encoding="utf-8")
    result = _run(layout, [])
    assert result.returncode == 0, result.stderr
    assert f"row: {card_id} pci {row['pci']}" in result.stdout
    assert "no discrete Arc card row matches" not in result.stdout


def test_project_path_accepts_three_quote_forms(tmp_path):
    """An installed copy is not inside a checkout, so builder.env supplies the project."""
    installed = tmp_path / "installed" / "skills" / "local-build" / "scripts"
    installed.mkdir(parents=True)
    shutil.copy(SCRIPT, installed / "local-build.sh")
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    (xdg / "a770-builder").mkdir(parents=True)
    home.mkdir()
    project = home / "proj"
    forms = (
        "A770B_PROJECT=~/proj\n",
        'A770B_PROJECT="~/proj"\n',
        "A770B_PROJECT='~/proj'\n",
    )
    for body in forms:
        (xdg / "a770-builder" / "builder.env").write_text(body, encoding="utf-8")
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(xdg),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        result = subprocess.run(
            ["bash", str(installed / "local-build.sh"), "version"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        reported = "\n".join(result.stdout.splitlines() + result.stderr.splitlines())
        assert str(project) in reported
        assert "~/proj" not in reported
        assert "'~/proj'" not in reported
        assert '"~/proj"' not in reported
