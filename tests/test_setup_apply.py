"""Tests for `local-build.sh setup --apply --yes` and `harness/setup_apply.py`.

Every test runs in temporary HOME, XDG_CONFIG_HOME, XDG_DATA_HOME, A770B_DATA,
and a temporary copy of the project tree, with host tools and builders stubbed.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time

import pytest

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN = (
    "sudo", "dnf", "apt", "apt-get", "yum", "pacman", "zypper", "apk", "rpm", "dpkg",
)
SYSTEM_TOOLS = ("bwrap", "socat", "uv", "uvx", "curl", "git", "flock", "timeout", "setpriv", "nvtop", "docker", "getent", "opencode")

_SYSTEM_BIN: Path | None = None


@pytest.fixture(scope="module", autouse=True)
def _bind_system_bin(setup_system_bin: Path) -> None:
    global _SYSTEM_BIN
    for name in (*SYSTEM_TOOLS, *FORBIDDEN):
        assert not os.path.lexists(setup_system_bin / name), f"{name} leaked into system mirror"
    _SYSTEM_BIN = setup_system_bin


def _sh_quote(path: Path | str) -> str:
    return "'" + str(path).replace("'", "'\\''") + "'"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(roots: tuple[Path, ...]) -> list[tuple[str, str, int, str]]:
    rows: list[tuple[str, str, int, str]] = []
    for root in roots:
        if not os.path.lexists(root):
            rows.append(("absent", str(root), 0, ""))
            continue
        if root.is_symlink():
            rows.append(("link", str(root), 0, os.readlink(root)))
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            rows.append(("dir", dirpath, 0, ""))
            for name in sorted(dirnames):
                sub = Path(dirpath) / name
                if sub.is_symlink():
                    rows.append(("dirlink", str(sub), 0, os.readlink(sub)))
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.is_symlink():
                    rows.append(("link", str(path), 0, os.readlink(path)))
                elif path.is_file():
                    rows.append(("file", str(path), path.stat().st_size, _sha(path)))
    return rows


def _copy_project(dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    compose_root = (ROOT / "compose").resolve()
    config_root = (ROOT / "config").resolve()

    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        ignored = {n for n in names if n == "__pycache__" or n.endswith(".pyc")}
        cur = Path(dirpath).resolve()
        if cur == compose_root:
            ignored.update(n for n in names if n.endswith(".env") or ".env.bak." in n)
        elif cur == config_root:
            ignored.update(
                n
                for n in names
                if n == "builder.env"
                or (n.startswith("builder.") and n.endswith(".env"))
                or ".env.bak." in n
            )
        return ignored

    for sub in ("harness", "compose", "config", "skills", "kit"):
        shutil.copytree(ROOT / sub, dest / sub, ignore=_ignore)
    shutil.copy2(ROOT / "VERSION", dest / "VERSION")
    return dest


def _install_engine_build_stub(proj: Path, engine_calls: Path) -> None:
    harness_dir = proj / "harness"
    real_mod = harness_dir / "_real_engine_build.py"
    stub_mod = harness_dir / "engine_build.py"
    stub_mod.rename(real_mod)
    stub_body = (
        "#!/usr/bin/env python3\n"
        '"""Test stub for harness/engine_build.py inside the temporary project copy."""\n'
        "\n"
        "from __future__ import annotations\n"
        "\n"
        "import os\n"
        "from pathlib import Path\n"
        "import sys\n"
        "\n"
        "HARNESS = Path(__file__).resolve().parent\n"
        "if str(HARNESS) not in sys.path:\n"
        "    sys.path.insert(0, str(HARNESS))\n"
        "\n"
        "import _real_engine_build\n"
        "import engine_state\n"
        "\n"
        "EngineBuildError = _real_engine_build.EngineBuildError\n"
        "SUPPORTED_BUILD_RECIPES = _real_engine_build.SUPPORTED_BUILD_RECIPES\n"
        "list_engines = _real_engine_build.list_engines\n"
        "_format_list_human = _real_engine_build._format_list_human\n"
        "_resolve_build_plan = _real_engine_build._resolve_build_plan\n"
        f"ENGINE_CALLS_LOG = Path({str(engine_calls)!r})\n"
        "\n"
        "\n"
        "def __getattr__(name: str):\n"
        "    return getattr(_real_engine_build, name)\n"
        "\n"
        "\n"
        "def _stub_build(\n"
        "    recipe: str,\n"
        "    *,\n"
        "    yes: bool = False,\n"
        "    project_root=None,\n"
        "    data_dir=None,\n"
        "    env=None,\n"
        ") -> int:\n"
        "    if not yes:\n"
        "        print(f'refusing to pull or build {recipe} without --yes', file=sys.stderr)\n"
        "        return 2\n"
        "    environ = env if env is not None else os.environ\n"
        "    with ENGINE_CALLS_LOG.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(f'engine build {recipe} --yes\\n')\n"
        "    print(f'building {recipe} on stub')\n"
        "    if environ.get('STUB_FAIL_RECIPE') == recipe:\n"
        "        print(f'stub build failed for {recipe}', file=sys.stderr)\n"
        "        return 2\n"
        "    proj = _real_engine_build._project_root(project_root, environ)\n"
        "    ddir = Path(_real_engine_build._data_dir(data_dir, environ))\n"
        "    recipes = engine_state.known_recipes(project_root=proj, env=environ)\n"
        "    rec = recipes[recipe]\n"
        "    channel = rec['default_channel']\n"
        "    build_id = rec.get('default_tested') or 'b99999'\n"
        "\n"
        "    def mutate(doc):\n"
        "        r = doc.setdefault('recipes', {}).setdefault(\n"
        "            recipe, {'active_build': None, 'builds': {}}\n"
        "        )\n"
        "        entry = {\n"
        "            'channel': channel,\n"
        "            'built_at': '2026-12-07T00:00:00Z',\n"
        "            'ca_refreshed': False,\n"
        "        }\n"
        "        if rec.get('image_var') is not None:\n"
        "            entry['image_id'] = 'sha256:' + ('a' * 64)\n"
        "        else:\n"
        "            entry['checkout_dir'] = str(ddir / 'engines' / recipe / build_id / 'src')\n"
        "            entry['python_bin'] = str(ddir / 'engines' / recipe / build_id / 'venv' / 'bin' / 'python')\n"
        "            entry['engine_bin'] = str(ddir / 'engines' / recipe / build_id / 'engine' / 'strata')\n"
        "            entry['engine_sha256'] = 'b' * 64\n"
        "        if recipe == 'sglang':\n"
        "            ov = ddir / 'engines' / 'sglang' / build_id\n"
        "            ov.mkdir(parents=True, exist_ok=True)\n"
        "            entry['overlay_dir'] = str(ov)\n"
        "        r['builds'][build_id] = entry\n"
        "        r['active_build'] = build_id\n"
        "        return doc\n"
        "\n"
        "    engine_state.update_lock(ddir, mutate, recipes=recipes)\n"
        "    return 0\n"
        "\n"
        "\n"
        "def run_build(\n"
        "    recipe: str,\n"
        "    *,\n"
        "    build_arg=None,\n"
        "    yes: bool = False,\n"
        "    plan_only: bool = False,\n"
        "    project_root=None,\n"
        "    data_dir=None,\n"
        "    engines_file=None,\n"
        "    docker_bin=None,\n"
        "    env=None,\n"
        "    sycl_target=None,\n"
        ") -> int:\n"
        "    if plan_only:\n"
        "        return _real_engine_build.run_build(\n"
        "            recipe,\n"
        "            build_arg=build_arg,\n"
        "            yes=False,\n"
        "            plan_only=True,\n"
        "            project_root=project_root,\n"
        "            data_dir=data_dir,\n"
        "            engines_file=engines_file,\n"
        "            docker_bin=docker_bin,\n"
        "            env=env,\n"
        "            sycl_target=sycl_target,\n"
        "        )\n"
        "    return _stub_build(\n"
        "        recipe,\n"
        "        yes=yes,\n"
        "        project_root=project_root,\n"
        "        data_dir=data_dir,\n"
        "        env=env,\n"
        "    )\n"
        "\n"
        "\n"
        "def run_update(*args, **kwargs) -> int:\n"
        "    if kwargs.get('plan_only'):\n"
        "        return _real_engine_build.run_update(*args, **kwargs)\n"
        "    raise EngineBuildError('stubbed: real engine update is disabled in tests')\n"
        "\n"
        "\n"
        "def main(argv=None) -> int:\n"
        "    parser = _real_engine_build._build_parser()\n"
        "    try:\n"
        "        args = parser.parse_args(argv)\n"
        "        if args.subcommand == 'list':\n"
        "            return _real_engine_build.main(argv)\n"
        "        if args.subcommand == 'build':\n"
        "            return run_build(\n"
        "                args.recipe,\n"
        "                build_arg=args.build_target,\n"
        "                yes=args.yes,\n"
        "                plan_only=args.plan,\n"
        "                sycl_target=args.sycl_target,\n"
        "            )\n"
        "        if args.subcommand == 'update':\n"
        "            return run_update(\n"
        "                args.recipe,\n"
        "                yes=args.yes,\n"
        "                plan_only=args.plan,\n"
        "                sycl_target=args.sycl_target,\n"
        "            )\n"
        "        return 2\n"
        "    except (EngineBuildError, engine_state.EngineStateError) as exc:\n"
        "        print(f'\\u26d4 {exc}', file=sys.stderr)\n"
        "        return 2\n"
        "\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(main())\n"
    )
    _write_exec(stub_mod, stub_body)


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _make_opencode_tarball(dest: Path) -> str:
    buf = io.BytesIO()
    payload = b"#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo '1.19.6'; exit 0; fi\nif [ \"$1\" = \"run\" ] && [ \"$2\" = \"--help\" ]; then echo '  --dir   dir'; exit 0; fi\nexit 0\n"
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("opencode")
        info.size = len(payload)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(payload))
    raw = buf.getvalue()
    dest.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _pci_device(pci_root: Path, bdf: str, vendor: str, device: str, vram_bytes: str = "17179869184") -> None:
    dev = pci_root / bdf
    dev.mkdir(parents=True, exist_ok=True)
    (dev / "vendor").write_text(f"0x{vendor}\n", encoding="utf-8")
    (dev / "device").write_text(f"0x{device}\n", encoding="utf-8")
    (dev / "class").write_text("0x030000\n", encoding="utf-8")
    (dev / "mem_info_vram_total").write_text(f"{vram_bytes}\n", encoding="utf-8")


def _setup_dri_node(dri_root: Path, bdf: str, card_name: str = "card2", render_name: str = "renderD130") -> None:
    dri_root.mkdir(parents=True, exist_ok=True)
    (dri_root / card_name).write_text("", encoding="utf-8")
    (dri_root / render_name).write_text("", encoding="utf-8")
    by_path = dri_root / "by-path"
    by_path.mkdir(parents=True, exist_ok=True)
    (by_path / f"pci-{bdf}-card").symlink_to(f"../{card_name}")
    (by_path / f"pci-{bdf}-render").symlink_to(f"../{render_name}")


def _make_layout(
    tmp_path: Path,
    *,
    uv_ver: str = "uv 0.13.4",
    include_uv: bool = True,
    include_docker: bool = True,
    docker_compose_ok: bool = True,
    docker_buildx_ok: bool = True,
    include_git: bool = True,
    include_curl: bool = True,
    opencode_selected: bool = True,
    with_card: bool = True,
    with_dri: bool = True,
    create_data_dir: bool = True,
) -> dict:
    proj = _copy_project(tmp_path / "project")
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    xdg_data = tmp_path / "xdg_data"
    data = tmp_path / "data"
    bindir = tmp_path / "bin"
    pci = tmp_path / "pci"
    dri = tmp_path / "dri"
    for p in (home, xdg, xdg_data, bindir, pci, dri):
        p.mkdir(parents=True, exist_ok=True)
    if create_data_dir:
        data.mkdir(parents=True, exist_ok=True)

    calls_log = tmp_path / "calls.log"
    calls_log.write_text("", encoding="utf-8")
    engine_calls = tmp_path / "engine_calls.log"
    engine_calls.write_text("", encoding="utf-8")
    _install_engine_build_stub(proj, engine_calls)

    for name in FORBIDDEN:
        _write_exec(
            bindir / name,
            f"#!/bin/sh\nprintf '%s\\n' \"$0 $*\" >> {_sh_quote(calls_log)}\nexit 99\n",
        )

    for name, ver in (
        ("bwrap", "bubblewrap 0.8.0"),
        ("socat", "socat version 1.8.0"),
        ("flock", "flock from util-linux 2.40"),
        ("timeout", "timeout (GNU coreutils) 9.5"),
        ("setpriv", "setpriv from util-linux 2.40"),
        ("nvtop", "nvtop version 3.1.0"),
    ):
        _write_exec(
            bindir / name,
            f"#!/bin/sh\nprintf '%s\\n' \"$0 $*\" >> {_sh_quote(calls_log)}\nprintf '%s\\n' '{ver}'\nexit 0\n",
        )

    if include_uv:
        _write_exec(
            bindir / "uv",
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$0 $*\" >> {_sh_quote(calls_log)}\n"
            f'if [ "${{1:-}}" = "--version" ]; then printf "%s\\n" "{uv_ver}"; exit 0; fi\n'
            'if [ "${1:-}" = "run" ]; then echo "uv cache warmed"; exit 0; fi\n'
            "exit 3\n",
        )

    if include_git:
        _write_exec(
            bindir / "git",
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$0 $*\" >> {_sh_quote(calls_log)}\n"
            'if [ "${1:-}" = "--version" ]; then printf "%s\\n" "git version 2.45.0"; exit 0; fi\n'
            "exit 3\n",
        )

    tarball_path = tmp_path / "opencode-fake.tar.gz"
    tarball_sha = _make_opencode_tarball(tarball_path)
    if include_curl:
        _write_exec(
            bindir / "curl",
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$0 $*\" >> {_sh_quote(calls_log)}\n"
            'if [ "${1:-}" = "--version" ]; then echo "curl 8.0.0"; exit 0; fi\n'
            'out=""\n'
            'url=""\n'
            'while [ $# -gt 0 ]; do\n'
            '  if [ "$1" = "-o" ]; then out="$2"; shift 2; continue; fi\n'
            '  url="$1"\n'
            '  shift\n'
            'done\n'
            f'if [ -n "$out" ] && [ "$url" = "https://example.invalid/opencode.tar.gz" ]; then cp {_sh_quote(tarball_path)} "$out"; exit 0; fi\n'
            "exit 3\n",
        )

    if include_docker:
        comp_rc = "0" if docker_compose_ok else "3"
        bx_rc = "0" if docker_buildx_ok else "3"
        _write_exec(
            bindir / "docker",
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$0 $*\" >> {_sh_quote(calls_log)}\n"
            'if [ "$1" = "--version" ]; then echo "Docker version 26.0.0"; exit 0; fi\n'
            f'if [ "$1" = "compose" ] && [ "$2" = "version" ]; then [ "{comp_rc}" = "0" ] && echo "Docker Compose version 2.29.0"; exit {comp_rc}; fi\n'
            f'if [ "$1" = "buildx" ] && [ "$2" = "version" ]; then [ "{bx_rc}" = "0" ] && echo "docker-buildx 0.16.0"; exit {bx_rc}; fi\n'
            "exit 3\n",
        )

    _write_exec(
        bindir / "getent",
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$0 $*\" >> {_sh_quote(calls_log)}\n"
        'if [ "${1:-}" = "group" ] && [ "${2:-}" = "render" ]; then echo "render:x:207:"; exit 0; fi\n'
        'if [ "${1:-}" = "group" ] && [ "${2:-}" = "video" ]; then echo "video:x:44:"; exit 0; fi\n'
        "exit 2\n",
    )

    if opencode_selected:
        _write_exec(
            bindir / "opencode",
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$0 $*\" >> {_sh_quote(calls_log)}\n"
            'if [ "${1:-}" = "--version" ]; then echo "1.19.6"; exit 0; fi\n'
            'if [ "${1:-}" = "run" ] && [ "${2:-}" = "--help" ]; then echo "  --dir   dir"; exit 0; fi\n'
            "exit 0\n",
        )

    real_script = proj / "skills" / "local-build" / "scripts" / "local-build.sh"

    os_release = tmp_path / "os-release"
    os_release.write_text("ID=fedora\nVERSION_ID=44\n", encoding="utf-8")

    cards_doc = json.loads((proj / "config" / "cards.json").read_text(encoding="utf-8"))["cards"]
    builder_card_id = next(cid for cid, row in cards_doc.items() if row.get("role", "builder") == "builder")
    builder_row = cards_doc[builder_card_id]
    bdf = "0000:07:00.0"
    if with_card:
        vendor, dev_id = builder_row["pci"].split(":")
        _pci_device(pci, bdf, vendor, dev_id)
        if with_dri:
            _setup_dri_node(dri, bdf)

    assert _SYSTEM_BIN is not None
    env = {
        "PATH": os.pathsep.join((str(bindir), str(_SYSTEM_BIN))),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg),
        "XDG_DATA_HOME": str(xdg_data),
        "A770B_DATA": str(data),
        "A770B_PROJECT": str(proj),
        "A770B_OPENCODE_URL": "https://example.invalid/opencode.tar.gz",
        "A770B_OPENCODE_SHA256": tarball_sha,
        "SETUP_PLAN_OS_RELEASE": str(os_release),
        "SETUP_PLAN_PCI_ROOT": str(pci),
        "SETUP_PLAN_DRI": str(dri),
        "http_proxy": "http://127.0.0.1:1",
        "https_proxy": "http://127.0.0.1:1",
        "all_proxy": "http://127.0.0.1:1",
        "HTTP_PROXY": "http://127.0.0.1:1",
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "ALL_PROXY": "http://127.0.0.1:1",
        "no_proxy": "",
        "NO_PROXY": "",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    return {
        "proj": proj,
        "script": real_script,
        "home": home,
        "xdg": xdg,
        "xdg_data": xdg_data,
        "data": data,
        "bindir": bindir,
        "pci": pci,
        "dri": dri,
        "bdf": bdf,
        "card_id": builder_card_id,
        "calls_log": calls_log,
        "engine_calls": engine_calls,
        "env": env,
    }


def _roots(layout: dict) -> tuple[Path, ...]:
    return (layout["home"], layout["xdg"], layout["xdg_data"], layout["data"], layout["proj"])


def _run_setup(layout: dict, args: list[str], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(layout["env"])
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["/bin/bash", str(layout["script"]), "setup", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(layout["proj"]),
        check=False,
    )


def _assert_no_sudo(layout: dict) -> None:
    calls = layout["calls_log"].read_text(encoding="utf-8").splitlines()
    for line in calls:
        cmd = Path(line.split()[0]).name if line.strip() else ""
        assert cmd not in FORBIDDEN, f"forbidden package/privilege command called: {line}"


def test_refusal_flags_leave_trees_unchanged(tmp_path: Path):
    layout = _make_layout(tmp_path)
    before = _snapshot(_roots(layout))

    res_apply = _run_setup(layout, ["--apply"])
    assert res_apply.returncode == 2
    assert "setup plan" in res_apply.stdout
    assert "nothing was changed; run: local-build.sh setup --apply --yes" in res_apply.stdout
    assert _snapshot(_roots(layout)) == before

    res_apply_json = _run_setup(layout, ["--apply", "--json"])
    assert res_apply_json.returncode == 2
    parsed_json = json.loads(res_apply_json.stdout)
    assert "nothing was changed; run: local-build.sh setup --apply --yes" in parsed_json["choices"]["unchanged"]
    assert "nothing was changed" in res_apply_json.stderr
    assert _snapshot(_roots(layout)) == before

    res_yes = _run_setup(layout, ["--yes"])
    assert res_yes.returncode == 2
    assert "--yes" in res_yes.stderr and "--apply" in res_yes.stderr
    assert _snapshot(_roots(layout)) == before

    res_both = _run_setup(layout, ["--plan", "--apply"])
    assert res_both.returncode == 2
    assert "--plan" in res_both.stderr and "--apply" in res_both.stderr
    assert _snapshot(_roots(layout)) == before

    _assert_no_sudo(layout)


def _run_in_process(
    layout: dict,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    *,
    before_run=None,
) -> int:
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    for key in list(os.environ):
        if key.startswith("A770B_") or key.startswith("SETUP_PLAN_"):
            monkeypatch.delenv(key, raising=False)
    for key, val in layout["env"].items():
        monkeypatch.setenv(key, val)

    harness_names = {
        "setup_plan",
        "setup_apply",
        "engine_build",
        "_real_engine_build",
        "engine_state",
        "cards",
        "model_resolve",
        "opencode_pin",
    }
    saved_modules = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name in harness_names
    }
    harness_dir = str(layout["proj"] / "harness")
    proj_prefix = str(layout["proj"].resolve()) + os.sep
    sys.path.insert(0, harness_dir)
    try:
        import setup_plan
        import setup_apply

        if before_run is not None:
            before_run(setup_plan, setup_apply)
        return setup_plan.main(argv)
    finally:
        if harness_dir in sys.path:
            sys.path.remove(harness_dir)
        for name in list(sys.modules):
            mod = sys.modules.get(name)
            mod_file = getattr(mod, "__file__", None) or ""
            in_temp_proj = False
            if mod_file:
                try:
                    in_temp_proj = str(Path(mod_file).resolve()).startswith(proj_prefix)
                except OSError:
                    in_temp_proj = False
            if name in harness_names or in_temp_proj:
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)


def test_preflight_refuses_root_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    layout = _make_layout(tmp_path)
    before = _snapshot(_roots(layout))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    rc = _run_in_process(layout, monkeypatch, ["--apply", "--yes"])

    captured = capsys.readouterr()
    assert rc == 2
    assert "root" in captured.err.lower()
    assert _snapshot(_roots(layout)) == before
    _assert_no_sudo(layout)


def test_preflight_tool_requirements_by_chosen_steps(tmp_path: Path):
    # Old uv refuses with exit 2 and zero writes.
    old_uv = _make_layout(tmp_path / "old-uv", uv_ver="uv 0.9.0")
    before = _snapshot(_roots(old_uv))
    r = _run_setup(old_uv, ["--apply", "--yes"])
    assert r.returncode == 2
    assert "0.13.4" in r.stderr
    assert _snapshot(_roots(old_uv)) == before
    _assert_no_sudo(old_uv)

    # Missing docker/git still succeeds when no engines are chosen.
    no_eng = _make_layout(tmp_path / "no-eng", include_docker=False, include_git=False)
    r_ok = _run_setup(no_eng, ["--apply", "--yes"])
    assert r_ok.returncode == 0, r_ok.stderr
    _assert_no_sudo(no_eng)

    # strata needs git, does not need docker.
    strata_ok = _make_layout(tmp_path / "strata-ok", include_docker=False, include_git=True)
    r_strata = _run_setup(strata_ok, ["--apply", "--yes", "--engines", "strata"])
    assert r_strata.returncode == 0, r_strata.stderr
    _assert_no_sudo(strata_ok)

    # llama-vulkan pulls by digest and does not need git.
    vk_ok = _make_layout(tmp_path / "vk-ok", include_docker=True, include_git=False)
    r_vk = _run_setup(vk_ok, ["--apply", "--yes", "--engines", "llama-vulkan"])
    assert r_vk.returncode == 0, r_vk.stderr
    _assert_no_sudo(vk_ok)

    # Container engine refuses when docker, compose, or buildx is missing.
    for kw in (
        {"include_docker": False},
        {"docker_compose_ok": False},
        {"docker_buildx_ok": False},
    ):
        tag = next(iter(kw))
        lay = _make_layout(tmp_path / f"miss-{tag}", **kw)
        before_l = _snapshot(_roots(lay))
        res = _run_setup(lay, ["--apply", "--yes", "--engines", "llama-vulkan"])
        assert res.returncode == 2
        assert _snapshot(_roots(lay)) == before_l
        _assert_no_sudo(lay)

    # Cloning engine refuses when git is missing.
    no_git = _make_layout(tmp_path / "no-git", include_git=False)
    before_ng = _snapshot(_roots(no_git))
    res_ng = _run_setup(no_git, ["--apply", "--yes", "--engines", "vllm-exl3"])
    assert res_ng.returncode == 2
    assert "git" in res_ng.stderr
    assert _snapshot(_roots(no_git)) == before_ng

    # Missing curl refuses when OpenCode needs install.
    no_curl = _make_layout(tmp_path / "no-curl", include_curl=False, opencode_selected=False)
    before_nc = _snapshot(_roots(no_curl))
    res_nc = _run_setup(no_curl, ["--apply", "--yes"])
    assert res_nc.returncode == 2
    assert "curl" in res_nc.stderr
    assert _snapshot(_roots(no_curl)) == before_nc


def test_preflight_refuses_seat_overlap_with_refuse_list(tmp_path: Path):
    base = tmp_path / "trees"
    live = base / "live"
    live.mkdir(parents=True)
    inside = live / "sub"
    inside.mkdir()
    link_to_live = tmp_path / "seat-link"
    link_to_live.symlink_to(live)

    for idx, seat in enumerate((live, inside, base, link_to_live)):
        lay = _make_layout(tmp_path / f"overlap-{idx}")
        before = _snapshot(_roots(lay))
        res = _run_setup(lay, ["--apply", "--yes", "--seat-repo", str(seat), "--refuse", str(live)])
        assert res.returncode == 2
        assert "A770B_REFUSE" in res.stderr
        assert _snapshot(_roots(lay)) == before


def test_preflight_refuses_non_regular_builder_env_and_corrupt_manifest(tmp_path: Path):
    # builder.env as directory
    lay1 = _make_layout(tmp_path / "dir-env")
    (lay1["xdg"] / "a770-builder").mkdir(parents=True)
    (lay1["xdg"] / "a770-builder" / "builder.env").mkdir()
    b1 = _snapshot(_roots(lay1))
    assert _run_setup(lay1, ["--apply", "--yes"]).returncode == 2
    assert _snapshot(_roots(lay1)) == b1

    # builder.env as dangling symlink
    lay2 = _make_layout(tmp_path / "dangling-env")
    (lay2["xdg"] / "a770-builder").mkdir(parents=True)
    (lay2["xdg"] / "a770-builder" / "builder.env").symlink_to(tmp_path / "missing-target")
    b2 = _snapshot(_roots(lay2))
    assert _run_setup(lay2, ["--apply", "--yes"]).returncode == 2
    assert _snapshot(_roots(lay2)) == b2

    # Corrupt manifest
    lay3 = _make_layout(tmp_path / "bad-manifest")
    (lay3["data"] / "setup-manifest.json").write_text("{broken", encoding="utf-8")
    b3 = _snapshot(_roots(lay3))
    assert _run_setup(lay3, ["--apply", "--yes"]).returncode == 2
    assert _snapshot(_roots(lay3)) == b3

    # Symlink manifest
    lay4 = _make_layout(tmp_path / "link-manifest")
    (lay4["data"] / "real.json").write_text("{}", encoding="utf-8")
    (lay4["data"] / "setup-manifest.json").symlink_to(lay4["data"] / "real.json")
    b4 = _snapshot(_roots(lay4))
    assert _run_setup(lay4, ["--apply", "--yes"]).returncode == 2
    assert _snapshot(_roots(lay4)) == b4


def test_new_install_builder_env_mode_0600_card_and_remaining(tmp_path: Path):
    layout = _make_layout(tmp_path, create_data_dir=False)
    models_a = tmp_path / "models-a"
    models_b = tmp_path / "models-b"
    res = _run_setup(layout, ["--apply", "--yes", "--models", f"{models_a}:{models_b}"])
    assert res.returncode == 0, res.stderr

    user_env = layout["xdg"] / "a770-builder" / "builder.env"
    assert user_env.is_file()
    assert stat.S_IMODE(user_env.stat().st_mode) == 0o600
    text = user_env.read_text(encoding="utf-8")
    assert f"A770B_PROJECT='{layout['proj']}'" in text
    assert "A770B_SWITCH='ask'" in text
    assert f"A770B_CARD='{layout['card_id']}'" in text
    assert f"A770B_MODELS='{models_a}:{models_b}'" in text
    assert f"A770B_DOWNLOAD_DIR='{models_a}'" in text
    assert "A770B_VRAM_CAP_GIB" not in text
    assert "A770B_REFUSE" not in text

    assert "A770B_VRAM_CAP_GIB" in res.stdout
    assert "config/builder.env.example" in res.stdout
    assert "A770B_REFUSE" in res.stdout
    assert "local-build.sh models" in res.stdout
    assert "local-build.sh fetch <profile>" in res.stdout
    assert "local-build.sh check <profile>" in res.stdout

    manifest = json.loads((layout["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == 1
    assert str(user_env) in manifest["files"]
    assert str(layout["data"] / "setup.flock") in manifest["files"]
    assert str(layout["data"]) in manifest["directories"]
    assert manifest["uv_cache_dir"] == str(layout["data"] / "seat-cache" / "uv")
    assert manifest["opencode_dir"] is None
    uv_calls = [
        line for line in layout["calls_log"].read_text(encoding="utf-8").splitlines()
        if line.strip() and Path(line.split()[0]).name == "uv"
    ]
    assert any(" run " in f" {line} " for line in uv_calls), uv_calls
    _assert_no_sudo(layout)


def test_upgraded_host_keeps_bytes_mode_symlink_and_backups(tmp_path: Path):
    layout = _make_layout(tmp_path, with_card=False)
    cfg_dir = layout["xdg"] / "a770-builder"
    cfg_dir.mkdir(parents=True)
    real_env = tmp_path / "real-builder.env"
    orig_body = "\n".join([
        "# existing comment",
        "A770B_MODELS=/keep/these/models",
        "HF_TOKEN=keep-secret",
        "",
    ])
    real_env.write_text(orig_body, encoding="utf-8")
    real_env.chmod(0o640)
    user_env = cfg_dir / "builder.env"
    user_env.symlink_to(real_env)

    # First apply adds A770B_PROJECT and A770B_REFUSE (no A770B_SWITCH=ask!).
    res = _run_setup(
        layout,
        ["--apply", "--yes", "--models", "/new/models", "--refuse", "/live/repo"],
        extra_env={"A770B_MODEL_STORE": "/ambient/env/store"},
    )
    assert res.returncode == 0, res.stderr
    assert user_env.is_symlink()
    assert stat.S_IMODE(real_env.stat().st_mode) == 0o640

    updated_text = real_env.read_text(encoding="utf-8")
    assert updated_text.startswith(orig_body)
    assert "A770B_SWITCH" not in updated_text
    assert "A770B_MODEL_STORE" not in updated_text
    assert "A770B_DOWNLOAD_DIR" not in updated_text
    assert "A770B_REFUSE='/live/repo'" in updated_text
    assert f"kept existing A770B_MODELS in {user_env}" in res.stdout

    backups = sorted(real_env.parent.glob("real-builder.env.bak.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == orig_body

    manifest = json.loads((layout["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert str(real_env) not in manifest["files"]
    assert str(user_env) not in manifest["files"]
    assert set(manifest["builder_env_keys"][str(real_env)]) == {"A770B_PROJECT", "A770B_REFUSE"}
    assert manifest["backups"] == [{"path": str(backups[0]), "of": str(real_env)}]

    # Run again with a new flag (--store) so a second backup is created without overwriting the first.
    res2 = _run_setup(layout, ["--apply", "--yes", "--store", "/second/store"])
    assert res2.returncode == 0, res2.stderr
    backups2 = sorted(real_env.parent.glob("real-builder.env.bak.*"))
    assert len(backups2) == 2
    assert backups2[0].read_text(encoding="utf-8") == orig_body


def test_shell_quoting_round_trip_with_hostile_path(tmp_path: Path):
    layout = _make_layout(tmp_path, with_card=False)
    pwn_name = "pwned"
    pwn_tmp = tmp_path / pwn_name
    pwn_proj = layout["proj"] / pwn_name
    hostile_dir = tmp_path / f"dir 'q' \"dq\" $HOME $(touch {pwn_name}) `touch {pwn_name}` !end"
    hostile_dir.mkdir()
    res = _run_setup(
        layout,
        ["--apply", "--yes", "--models", str(hostile_dir), "--refuse", "/tmp/safe-refuse"],
    )
    assert res.returncode == 0, res.stderr

    user_env = layout["xdg"] / "a770-builder" / "builder.env"
    probe = subprocess.run(
        [
            "/bin/bash",
            "-c",
            'set -euo pipefail; source "$1"; printf "%s\\n%s\\n" "$A770B_MODELS" "$A770B_DOWNLOAD_DIR"',
            "bash",
            str(user_env),
        ],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    lines = probe.stdout.splitlines()
    assert lines == [str(hostile_dir), str(hostile_dir)]
    assert not pwn_tmp.exists()
    assert not pwn_proj.exists()


def test_compose_envs_vllm_by_path_and_sglang_nodes(tmp_path: Path):
    layout = _make_layout(tmp_path)
    # Pre-existing vulkan env file must stay byte-identical.
    vk_env = layout["proj"] / "compose" / "a770-vulkan.env"
    vk_bytes = "\n".join([
        "# custom vulkan",
        "A770B_DRM_CARD=/dev/dri/by-path/custom",
        "",
    ]).encode("utf-8")
    vk_env.write_bytes(vk_bytes)

    res = _run_setup(layout, ["--apply", "--yes", "--engines", "llama-vulkan,vllm,sglang,strata"])
    assert res.returncode == 0, res.stderr

    assert vk_env.read_bytes() == vk_bytes

    vllm_env = layout["proj"] / "compose" / "vllm.env"
    assert vllm_env.is_file()
    vllm_text = vllm_env.read_text(encoding="utf-8")
    assert "# A770B_VLLM_IMAGE=" in vllm_text
    assert f"A770B_DRM_CARD={layout['dri'] / 'by-path' / f'pci-{layout['bdf']}-card'}" in vllm_text
    assert f"A770B_DRM_RENDER={layout['dri'] / 'by-path' / f'pci-{layout['bdf']}-render'}" in vllm_text
    assert "A770B_RENDER_GID=207" in vllm_text
    assert "A770B_VIDEO_GID=44" in vllm_text
    by_path_dir = layout["data"] / "dri-by-path"
    assert f"A770B_BY_PATH_DIR={by_path_dir}" in vllm_text
    assert "0000:0b:00.0" not in vllm_text
    assert "105 and 39" not in vllm_text
    assert "=105\n" not in vllm_text
    assert "=39\n" not in vllm_text

    assert sorted(p.name for p in by_path_dir.iterdir()) == sorted([
        f"pci-{layout['bdf']}-card",
        f"pci-{layout['bdf']}-render",
    ])
    assert os.readlink(by_path_dir / f"pci-{layout['bdf']}-card") == "../card0"
    assert os.readlink(by_path_dir / f"pci-{layout['bdf']}-render") == "../renderD128"

    sg_env = layout["proj"] / "compose" / "b70-sglang.env"
    assert sg_env.is_file()
    sg_text = sg_env.read_text(encoding="utf-8")
    assert "# A770B_SGLANG_IMAGE=" in sg_text
    assert f"A770B_SGLANG_CARD_NODE={layout['dri'] / 'card2'}" in sg_text
    assert f"A770B_SGLANG_RENDER_NODE={layout['dri'] / 'renderD130'}" in sg_text
    assert "/dev/dri/card1" not in sg_text
    assert "/dev/dri/renderD129" not in sg_text
    assert "0000:0b:00.0" not in sg_text
    assert "105 and 39" not in sg_text

    assert not (layout["proj"] / "compose" / "a770-sycl.env").exists()
    assert "overlay.env" in res.stdout
    assert "A770B_STRATA_ROOT=" in res.stdout

    manifest = json.loads((layout["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert str(vk_env) not in manifest["files"]
    assert str(vllm_env) in manifest["files"]
    assert str(sg_env) in manifest["files"]
    assert str(by_path_dir) in manifest["directories"]
    assert sorted((row["path"], row["target"]) for row in manifest["links"]) == sorted([
        (str(by_path_dir / f"pci-{layout['bdf']}-card"), "../card0"),
        (str(by_path_dir / f"pci-{layout['bdf']}-render"), "../renderD128"),
    ])
    assert {e["recipe"] for e in manifest["engines"]} == {"llama-vulkan", "vllm", "sglang", "strata"}


def test_compose_env_missing_host_info_writes_nothing(tmp_path: Path):
    layout = _make_layout(tmp_path, with_card=False, with_dri=False)
    res = _run_setup(layout, ["--apply", "--yes", "--engines", "llama-vulkan"])
    assert res.returncode == 0, res.stderr
    assert not (layout["proj"] / "compose" / "a770-vulkan.env").exists()
    assert "compose/a770-vulkan.env" in res.stdout


def test_vllm_by_path_refuses_dirty_existing_directory(tmp_path: Path):
    layout = _make_layout(tmp_path)
    dirty_dir = layout["data"] / "dri-by-path"
    dirty_dir.mkdir(parents=True)
    stray = dirty_dir / "pci-0000:99:00.0-card"
    stray.write_text("stray\n", encoding="utf-8")

    res = _run_setup(layout, ["--apply", "--yes", "--engines", "vllm"])
    assert res.returncode == 0, res.stderr
    assert stray.read_text(encoding="utf-8") == "stray\n"
    assert sorted(p.name for p in dirty_dir.iterdir()) == ["pci-0000:99:00.0-card"]
    vllm_env = layout["proj"] / "compose" / "vllm.env"
    vllm_text = vllm_env.read_text(encoding="utf-8")
    assert "A770B_BY_PATH_DIR=\n" in vllm_text
    assert "A770B_BY_PATH_DIR" in res.stdout

    # After cleaning the stray entry, a re-run finishes Step 3 and clears the remaining item.
    stray.unlink()
    res2 = _run_setup(layout, ["--apply", "--yes", "--engines", "vllm"])
    assert res2.returncode == 0, res2.stderr
    assert f"A770B_BY_PATH_DIR={dirty_dir}" in vllm_env.read_text(encoding="utf-8")
    assert os.readlink(dirty_dir / f"pci-{layout['bdf']}-card") == "../card0"
    assert os.readlink(dirty_dir / f"pci-{layout['bdf']}-render") == "../renderD128"
    assert "step 3 (vllm by-path): done" in res2.stdout
    assert "set A770B_BY_PATH_DIR" not in res2.stdout

    # A user's pre-existing non-empty A770B_BY_PATH_DIR stays untouched.
    layout2 = _make_layout(tmp_path / "custom-by-path")
    custom_vllm = layout2["proj"] / "compose" / "vllm.env"
    custom_bytes = "\n".join([
        "# user vllm",
        "A770B_BY_PATH_DIR=/custom/by-path",
        "",
    ]).encode("utf-8")
    custom_vllm.write_bytes(custom_bytes)
    res3 = _run_setup(layout2, ["--apply", "--yes", "--engines", "vllm"])
    assert res3.returncode == 0, res3.stderr
    assert custom_vllm.read_bytes() == custom_bytes
    assert "step 3 (vllm by-path): kept" in res3.stdout
    assert not (layout2["data"] / "dri-by-path").exists()


def test_second_run_is_noop_and_merges_manifest(tmp_path: Path):
    layout = _make_layout(tmp_path, opencode_selected=False)
    res1 = _run_setup(layout, ["--apply", "--yes", "--engines", "llama-vulkan"])
    assert res1.returncode == 0, res1.stderr
    assert len(layout["engine_calls"].read_text(encoding="utf-8").splitlines()) == 1
    first_calls = layout["calls_log"].read_text(encoding="utf-8")
    assert "https://example.invalid/opencode.tar.gz" in first_calls
    opencode_bin = layout["xdg_data"] / "a770-builder" / "opencode" / "1.19.6" / "opencode"
    assert opencode_bin.is_file()
    manifest1 = json.loads((layout["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert manifest1["opencode_dir"] == str(layout["xdg_data"] / "a770-builder" / "opencode" / "1.19.6")

    layout["engine_calls"].write_text("", encoding="utf-8")
    layout["calls_log"].write_text("", encoding="utf-8")
    user_env = layout["xdg"] / "a770-builder" / "builder.env"
    vk_env = layout["proj"] / "compose" / "a770-vulkan.env"
    before_user = user_env.read_bytes()
    before_vk = vk_env.read_bytes()

    res2 = _run_setup(layout, ["--apply", "--yes", "--engines", "llama-vulkan"])
    assert res2.returncode == 0, res2.stderr
    assert layout["engine_calls"].read_text(encoding="utf-8") == ""
    curl_calls = [
        line for line in layout["calls_log"].read_text(encoding="utf-8").splitlines()
        if line.strip() and Path(line.split()[0]).name == "curl"
    ]
    assert all(line.strip().endswith("--version") for line in curl_calls), curl_calls
    assert user_env.read_bytes() == before_user
    assert vk_env.read_bytes() == before_vk
    manifest2 = json.loads((layout["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert manifest2 == manifest1


def test_failing_engine_build_exits_1_with_truthful_manifest(tmp_path: Path):
    layout = _make_layout(tmp_path)
    res = _run_setup(
        layout,
        ["--apply", "--yes", "--engines", "llama-vulkan,vllm"],
        extra_env={"STUB_FAIL_RECIPE": "vllm"},
    )
    assert res.returncode == 1
    assert "vllm" in res.stderr
    assert "setup --apply --yes" in res.stderr

    manifest = json.loads((layout["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert [e["recipe"] for e in manifest["engines"]] == ["llama-vulkan"]
    assert str(layout["proj"] / "compose" / "a770-vulkan.env") in manifest["files"]
    assert str(layout["proj"] / "compose" / "vllm.env") in manifest["files"]
    assert manifest["uv_cache_dir"] is None


def test_byo_recipe_is_remaining_not_failure(tmp_path: Path):
    layout = _make_layout(tmp_path)
    custom_engines = tmp_path / "engines.json"
    custom_engines.write_text(
        json.dumps(
            {
                "schema": 1,
                "recipes": {
                    "custom-byo": {
                        "engine": "llama.cpp",
                        "backend": "vulkan",
                        "default_channel": "byo",
                        "bring_your_own": True,
                        "image_var": "A770B_LLAMA_IMAGE",
                        "local_tag_prefix": "a770-builder/custom",
                        "build_mode": "bring_your_own",
                        "upstream": {},
                        "host_requirements": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    res = _run_setup(
        layout,
        ["--apply", "--yes", "--engines", "custom-byo"],
        extra_env={"A770B_ENGINES_FILE": str(custom_engines)},
    )
    assert res.returncode == 0, res.stderr
    assert "bring your own engine for custom-byo" in res.stdout


def test_json_output_routes_child_output_to_stderr(tmp_path: Path):
    layout = _make_layout(tmp_path)
    res = _run_setup(layout, ["--apply", "--yes", "--engines", "llama-vulkan", "--json"])
    assert res.returncode == 0, res.stderr
    doc = json.loads(res.stdout)
    assert tuple(doc) == ("plan", "preflight", "steps", "remaining")
    assert doc["preflight"] == {"ok": True, "errors": []}
    assert "unchanged" not in doc["plan"]["choices"]
    assert "nothing was changed" not in res.stdout
    assert len(doc["steps"]) == 7
    assert "building llama-vulkan on stub" in res.stderr
    assert "building llama-vulkan on stub" not in res.stdout
    assert "uv cache warmed" in res.stderr
    assert "uv cache warmed" not in res.stdout


def _wait_for_stderr_line(proc: subprocess.Popen[bytes], needle: bytes, timeout: float = 15.0) -> bytes:
    assert proc.stderr is not None
    fd = proc.stderr.fileno()
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while needle not in buf:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise AssertionError(f"timed out waiting for {needle!r}; got {bytes(buf)!r}")
        ready, _, _ = select.select([fd], [], [], rem)
        if not ready:
            raise AssertionError(f"timed out waiting for {needle!r}; got {bytes(buf)!r}")
        chunk = os.read(fd, 4096)
        if not chunk:
            raise AssertionError(f"process exited before emitting {needle!r}; got {bytes(buf)!r}")
        buf.extend(chunk)
    return bytes(buf)


def test_lock_race_rereads_builder_env_and_waits_with_notice(tmp_path: Path):
    layout = _make_layout(tmp_path)
    flock_path = layout["data"] / "setup.flock"
    fd = os.open(str(flock_path), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    proc = subprocess.Popen(
        [
            "/bin/bash",
            str(layout["script"]),
            "setup",
            "--apply",
            "--yes",
            "--models",
            "/second/models",
            "--refuse",
            "/second/refuse",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        env=dict(layout["env"]),
        cwd=str(layout["proj"]),
    )
    try:
        err_prefix = _wait_for_stderr_line(proc, b"waiting for setup lock")
        assert proc.poll() is None

        # Simulate the lock holder completing step 1 first before releasing the lock.
        cfg_dir = layout["xdg"] / "a770-builder"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        user_env = cfg_dir / "builder.env"
        user_env.write_text(
            f"A770B_PROJECT={_sh_quote(layout['proj'])}\n"
            "A770B_SWITCH='ask'\n"
            "A770B_MODELS='/first/models'\n",
            encoding="utf-8",
        )
        (layout["data"] / "setup-manifest.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "files": [str(user_env)],
                    "directories": [str(cfg_dir)],
                    "links": [],
                    "backups": [],
                    "builder_env_keys": {},
                    "engines": [],
                    "opencode_dir": None,
                    "uv_cache_dir": None,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    out_b, err_b = proc.communicate(timeout=30)
    out = out_b.decode("utf-8")
    err = (err_prefix + err_b).decode("utf-8")
    assert proc.returncode == 0, err
    assert "waiting for setup lock" in err
    assert f"kept existing A770B_MODELS in {user_env}" in out

    probe = subprocess.run(
        [
            "/bin/bash",
            "-c",
            'set -euo pipefail; source "$1"; printf "%s\\n%s\\n%s\\n" "$A770B_MODELS" "$A770B_REFUSE" "${A770B_DOWNLOAD_DIR:-}"',
            "bash",
            str(user_env),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.splitlines() == ["/first/models", "/second/refuse", ""]

    manifest = json.loads((layout["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert str(flock_path) not in manifest["files"]


def test_unreadable_manifest_discovered_under_lock_refuses_cleanly(tmp_path: Path):
    layout = _make_layout(tmp_path)
    flock_path = layout["data"] / "setup.flock"
    fd = os.open(str(flock_path), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    proc = subprocess.Popen(
        ["/bin/bash", str(layout["script"]), "setup", "--apply", "--yes"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        env=dict(layout["env"]),
        cwd=str(layout["proj"]),
    )
    try:
        err_prefix = _wait_for_stderr_line(proc, b"waiting for setup lock")
        (layout["data"] / "setup-manifest.json").write_text("{corrupt", encoding="utf-8")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    _out_b, err_b = proc.communicate(timeout=30)
    err = (err_prefix + err_b).decode("utf-8")
    assert proc.returncode == 2
    assert "Traceback" not in err
    assert "setup-manifest.json" in err


def test_preflight_refuses_unwritable_targets_and_symlink_compose(tmp_path: Path):
    # 1. Symlinked compose/ directory is refused before any change.
    lay1 = _make_layout(tmp_path / "sym-compose")
    real_compose = tmp_path / "real-compose"
    shutil.move(str(lay1["proj"] / "compose"), str(real_compose))
    (lay1["proj"] / "compose").symlink_to(real_compose)
    b1 = _snapshot(_roots(lay1))
    res1 = _run_setup(lay1, ["--apply", "--yes", "--engines", "llama-vulkan"])
    assert res1.returncode == 2
    assert "Traceback" not in res1.stderr
    assert "symlink" in res1.stderr.lower()
    assert _snapshot(_roots(lay1)) == b1

    # 2. Read-only compose/ directory is refused before any change.
    lay2 = _make_layout(tmp_path / "ro-compose")
    comp2 = lay2["proj"] / "compose"
    b2 = _snapshot(_roots(lay2))
    comp2.chmod(0o555)
    try:
        res2 = _run_setup(lay2, ["--apply", "--yes", "--engines", "llama-vulkan"])
    finally:
        comp2.chmod(0o755)
    assert res2.returncode == 2
    assert "Traceback" not in res2.stderr
    assert "not writable" in res2.stderr
    assert _snapshot(_roots(lay2)) == b2

    # 3. Read-only builder.env target is refused before any change.
    lay3 = _make_layout(tmp_path / "ro-env", with_card=False)
    cfg3 = lay3["xdg"] / "a770-builder"
    cfg3.mkdir(parents=True)
    env3 = cfg3 / "builder.env"
    env3.write_text("A770B_MODELS=/keep/models\n", encoding="utf-8")
    b3 = _snapshot(_roots(lay3))
    env3.chmod(0o444)
    try:
        res3 = _run_setup(lay3, ["--apply", "--yes"])
    finally:
        env3.chmod(0o644)
    assert res3.returncode == 2
    assert "Traceback" not in res3.stderr
    assert "not writable" in res3.stderr
    assert _snapshot(_roots(lay3)) == b3


def test_partial_write_failure_exits_1_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    # Text mode failure during step 2 after step 1 wrote builder.env.
    lay_txt = _make_layout(tmp_path / "fail-txt")

    def _fail_second_write(_setup_plan, setup_apply):
        orig = setup_apply._atomic_write_mode
        calls = {"n": 0}

        def _wrapped(path: Path, payload: bytes, mode: int) -> None:
            calls["n"] += 1
            if calls["n"] == 2:
                raise PermissionError("simulated write failure")
            orig(path, payload, mode)

        monkeypatch.setattr(setup_apply, "_atomic_write_mode", _wrapped)

    rc_txt = _run_in_process(
        lay_txt,
        monkeypatch,
        ["--apply", "--yes", "--engines", "llama-vulkan"],
        before_run=_fail_second_write,
    )
    cap_txt = capsys.readouterr()
    assert rc_txt == 1
    assert "Traceback" not in cap_txt.err
    assert "failed at step compose env" in cap_txt.err
    user_env_txt = lay_txt["xdg"] / "a770-builder" / "builder.env"
    assert str(user_env_txt) in cap_txt.err
    assert "setup --apply --yes --engines llama-vulkan" in cap_txt.err
    manifest_txt = json.loads((lay_txt["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert str(user_env_txt) in manifest_txt["files"]
    assert str(lay_txt["proj"] / "compose" / "a770-vulkan.env") not in manifest_txt["files"]

    # JSON mode failure emits structured error without 'nothing was changed'.
    lay_json = _make_layout(tmp_path / "fail-json")
    rc_json = _run_in_process(
        lay_json,
        monkeypatch,
        ["--apply", "--yes", "--engines", "llama-vulkan", "--json"],
        before_run=_fail_second_write,
    )
    cap_json = capsys.readouterr()
    assert rc_json == 1
    assert "Traceback" not in cap_json.err
    doc = json.loads(cap_json.out)
    assert "unchanged" not in doc["plan"]["choices"]
    assert doc["error"]["step"] == "compose env"
    assert "simulated write failure" in doc["error"]["message"]
    user_env_json = lay_json["xdg"] / "a770-builder" / "builder.env"
    assert f"created file {user_env_json}" in doc["error"]["already_changed"]
    assert "setup --apply --yes --engines llama-vulkan --json" in doc["error"]["rerun"]


def test_text_mode_prints_plan_preflight_then_steps_in_order(tmp_path: Path):
    layout = _make_layout(tmp_path)
    res = _run_setup(layout, ["--apply", "--yes", "--engines", "llama-vulkan"])
    assert res.returncode == 0, res.stderr
    markers = [
        "setup plan",
        "preflight: ok",
        "step 1 (builder.env):",
        "step 2 (compose env):",
        "step 3 (vllm by-path):",
        "building llama-vulkan on stub",
        "step 4 (engines):",
        "step 5 (opencode):",
        "uv cache warmed",
        "step 6 (uv cache):",
        "step 7 (next steps):",
        "remaining:",
    ]
    positions = [res.stdout.index(m) for m in markers]
    assert positions == sorted(positions), res.stdout


def test_opencode_configured_in_builder_env_needs_no_curl_and_is_kept(tmp_path: Path):
    oc_body = (
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "1.19.6"; exit 0; fi\n'
        'if [ "$1" = "run" ] && [ "$2" = "--help" ]; then echo "  --dir   dir"; exit 0; fi\n'
        "exit 0\n"
    )
    # 1. A770B_OPENCODE_BIN set in builder.env
    lay_bin = _make_layout(tmp_path / "oc-bin", include_curl=False, opencode_selected=False)
    custom_bin = tmp_path / "custom-oc-bin"
    custom_bin.mkdir()
    _write_exec(custom_bin / "opencode", oc_body)
    cfg_bin = lay_bin["xdg"] / "a770-builder"
    cfg_bin.mkdir(parents=True)
    (cfg_bin / "builder.env").write_text(f"A770B_OPENCODE_BIN={_sh_quote(custom_bin)}\n", encoding="utf-8")
    res_bin = _run_setup(lay_bin, ["--apply", "--yes"])
    assert res_bin.returncode == 0, res_bin.stderr
    step5_bin = next(line for line in res_bin.stdout.splitlines() if line.startswith("step 5 (opencode):"))
    assert ": kept -" in step5_bin
    assert "installed" not in step5_bin
    m_bin = json.loads((lay_bin["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert m_bin["opencode_dir"] is None

    # 2. A770B_OPENCODE_HOME set in builder.env
    lay_home = _make_layout(tmp_path / "oc-home", include_curl=False, opencode_selected=False)
    custom_home = tmp_path / "custom-oc-home"
    custom_home.mkdir()
    _write_exec(custom_home / "opencode", oc_body)
    cfg_home = lay_home["xdg"] / "a770-builder"
    cfg_home.mkdir(parents=True)
    (cfg_home / "builder.env").write_text(f"A770B_OPENCODE_HOME={_sh_quote(custom_home)}\n", encoding="utf-8")
    res_home = _run_setup(lay_home, ["--apply", "--yes"])
    assert res_home.returncode == 0, res_home.stderr
    step5_home = next(line for line in res_home.stdout.splitlines() if line.startswith("step 5 (opencode):"))
    assert ": kept -" in step5_home
    assert "installed" not in step5_home
    m_home = json.loads((lay_home["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert m_home["opencode_dir"] is None


def test_project_path_with_apostrophe_round_trips_through_local_build_sh(tmp_path: Path):
    layout = _make_layout(tmp_path / "o'brien", with_card=False)
    res = _run_setup(layout, ["--apply", "--yes"])
    assert res.returncode == 0, res.stderr

    installed = tmp_path / "installed-skill" / "scripts"
    installed.mkdir(parents=True)
    shutil.copy2(layout["script"], installed / "local-build.sh")
    probe = subprocess.run(
        ["/bin/bash", str(installed / "local-build.sh"), "version"],
        capture_output=True,
        text=True,
        env={
            "PATH": layout["env"]["PATH"],
            "HOME": str(layout["home"]),
            "XDG_CONFIG_HOME": str(layout["xdg"]),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        },
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    reported = "\n".join(probe.stdout.splitlines() + probe.stderr.splitlines())
    assert str(layout["proj"]) in reported


def test_existing_project_builder_env_and_per_mode_env_keys_kept(tmp_path: Path):
    layout = _make_layout(tmp_path, with_card=False)
    proj_env = layout["proj"] / "config" / "builder.env"
    proj_bytes = b"A770B_MODELS=/proj/models\n"
    proj_env.write_bytes(proj_bytes)

    cfg_dir = layout["xdg"] / "a770-builder"
    cfg_dir.mkdir(parents=True)
    mode_env = cfg_dir / "builder.display.env"
    mode_bytes = b"A770B_SEAT=/mode/seat\n"
    mode_env.write_bytes(mode_bytes)

    res = _run_setup(
        layout,
        [
            "--apply",
            "--yes",
            "--models",
            "/flag/models",
            "--seat-repo",
            "/flag/seat",
            "--refuse",
            "/flag/refuse",
        ],
    )
    assert res.returncode == 0, res.stderr
    assert proj_env.read_bytes() == proj_bytes
    assert mode_env.read_bytes() == mode_bytes

    user_env = cfg_dir / "builder.env"
    user_text = user_env.read_text(encoding="utf-8")
    assert "A770B_SWITCH" not in user_text
    assert "A770B_MODELS" not in user_text
    assert "A770B_DOWNLOAD_DIR" not in user_text
    assert "A770B_SEAT" not in user_text
    assert "A770B_REFUSE='/flag/refuse'" in user_text
    assert f"kept existing A770B_MODELS in {proj_env}" in res.stdout
    assert f"kept existing A770B_SEAT in {mode_env}" in res.stdout


def test_symlink_data_dir_accepted_and_not_claimed_in_manifest(tmp_path: Path):
    # B1: symlink to existing dir is accepted and never claimed in manifest.
    layout = _make_layout(tmp_path / "ok", create_data_dir=False)
    real_data = tmp_path / "real-data"
    real_data.mkdir()
    data_link = tmp_path / "data-link"
    data_link.symlink_to(real_data)

    res = _run_setup(
        layout,
        ["--apply", "--yes", "--engines", "llama-vulkan,vllm"],
        extra_env={"A770B_DATA": str(data_link)},
    )
    assert res.returncode == 0, res.stderr
    manifest = json.loads((real_data / "setup-manifest.json").read_text(encoding="utf-8"))
    assert str(data_link) not in manifest["directories"]
    assert str(real_data) not in manifest["directories"]
    assert all(row["path"] != str(data_link) for row in manifest["links"])
    assert manifest["uv_cache_dir"] == str(real_data / "seat-cache" / "uv")

    # Dangling symlink refuses with exit 2 and zero writes.
    lay_dangling = _make_layout(tmp_path / "dangling", create_data_dir=False)
    dangling = tmp_path / "dangling-link"
    dangling.symlink_to(tmp_path / "missing-dir")
    b1 = _snapshot(_roots(lay_dangling))
    r1 = _run_setup(lay_dangling, ["--apply", "--yes"], extra_env={"A770B_DATA": str(dangling)})
    assert r1.returncode == 2
    assert "dangling" in r1.stderr.lower()
    assert _snapshot(_roots(lay_dangling)) == b1

    # Symlink to a regular file refuses with exit 2 and zero writes.
    lay_file = _make_layout(tmp_path / "to-file", create_data_dir=False)
    plain = tmp_path / "plain-file"
    plain.write_text("x\n", encoding="utf-8")
    file_link = tmp_path / "file-link"
    file_link.symlink_to(plain)
    b2 = _snapshot(_roots(lay_file))
    r2 = _run_setup(lay_file, ["--apply", "--yes"], extra_env={"A770B_DATA": str(file_link)})
    assert r2.returncode == 2
    assert _snapshot(_roots(lay_file)) == b2


def test_env_var_expansion_empty_data_dir_and_untrackable_uv_cache(tmp_path: Path):
    # B2: $XDG_DATA_HOME and ${XDG_CACHE_HOME:-$HOME/.cache} expand identically in plan and apply.
    lay1 = _make_layout(tmp_path / "expand", create_data_dir=False)
    cfg1 = lay1["xdg"] / "a770-builder"
    cfg1.mkdir(parents=True)
    (cfg1 / "builder.env").write_text(
        'A770B_DATA="$XDG_DATA_HOME/custom-data"\n'
        'A770B_UV_CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/uv-custom"\n',
        encoding="utf-8",
    )
    plan_env = dict(lay1["env"])
    plan_env.pop("A770B_DATA", None)
    plan_res = subprocess.run(
        ["/bin/bash", str(lay1["script"]), "setup", "--plan", "--json"],
        capture_output=True,
        text=True,
        env=plan_env,
        cwd=str(lay1["proj"]),
        check=False,
    )
    assert plan_res.returncode == 0, plan_res.stderr
    plan_doc = json.loads(plan_res.stdout)
    expected_data = lay1["xdg_data"] / "custom-data"
    assert plan_doc["config"]["engines_lock"]["path"] == str(expected_data / "engines.lock.json")

    apply_res = subprocess.run(
        ["/bin/bash", str(lay1["script"]), "setup", "--apply", "--yes"],
        capture_output=True,
        text=True,
        env=plan_env,
        cwd=str(lay1["proj"]),
        check=False,
    )
    assert apply_res.returncode == 0, apply_res.stderr
    manifest1 = json.loads((expected_data / "setup-manifest.json").read_text(encoding="utf-8"))
    assert manifest1["uv_cache_dir"] == str(lay1["home"] / ".cache" / "uv-custom")

    # Exported empty A770B_DATA= falls back to $HOME/local-ai like env.sh.
    lay2 = _make_layout(tmp_path / "empty-env", create_data_dir=False)
    res2 = _run_setup(lay2, ["--apply", "--yes"], extra_env={"A770B_DATA": ""})
    assert res2.returncode == 0, res2.stderr
    assert (lay2["home"] / "local-ai" / "setup-manifest.json").is_file()

    # Unexpanded or relative A770B_DATA is refused before any write.
    for bad_data in ("$UNSET_DATA_VAR/sub", "relative/data"):
        lay_bad = _make_layout(tmp_path / f"bad-{bad_data.replace('/', '_')}", create_data_dir=False)
        env_bad = dict(lay_bad["env"])
        env_bad["A770B_DATA"] = bad_data
        before = _snapshot(_roots(lay_bad))
        res_bad = subprocess.run(
            ["/bin/bash", str(lay_bad["script"]), "setup", "--apply", "--yes"],
            capture_output=True,
            text=True,
            env=env_bad,
            cwd=str(lay_bad["proj"]),
            check=False,
        )
        assert res_bad.returncode == 2
        assert "A770B_DATA" in res_bad.stderr
        assert _snapshot(_roots(lay_bad)) == before

    # Relative or unexpanded A770B_UV_CACHE does not check cwd and is not recorded in manifest.
    lay_uv = _make_layout(tmp_path / "rel-uv")
    cfg_uv = lay_uv["xdg"] / "a770-builder"
    cfg_uv.mkdir(parents=True)
    (cfg_uv / "builder.env").write_text("A770B_UV_CACHE=rel-uv-cache\n", encoding="utf-8")
    ro_cwd = tmp_path / "ro-cwd"
    ro_cwd.mkdir()
    ro_cwd.chmod(0o555)
    try:
        res_uv = subprocess.run(
            ["/bin/bash", str(lay_uv["script"]), "setup", "--apply", "--yes"],
            capture_output=True,
            text=True,
            env=dict(lay_uv["env"]),
            cwd=str(ro_cwd),
            check=False,
        )
    finally:
        ro_cwd.chmod(0o755)
    assert res_uv.returncode == 0, res_uv.stderr
    assert not (ro_cwd / "rel-uv-cache").exists()
    assert "cannot be tracked" in res_uv.stdout
    manifest_uv = json.loads((lay_uv["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert manifest_uv["uv_cache_dir"] is None


def test_plan_actions_match_apply_and_install_sees_per_mode_env(tmp_path: Path):
    # N1: plan lists A770B_PROJECT, A770B_CARD, default A770B_DOWNLOAD_DIR; keeps existing keys; sees per-mode files.
    lay_new = _make_layout(tmp_path / "new")
    m1 = tmp_path / "models-1"
    m2 = tmp_path / "models-2"
    r_new = _run_setup(lay_new, ["--plan", "--json", "--models", f"{m1}:{m2}"])
    assert r_new.returncode == 0, r_new.stderr
    doc_new = json.loads(r_new.stdout)
    action1_new = doc_new["actions"][0]["text"]
    for key in ("A770B_PROJECT", "A770B_SWITCH=ask", "A770B_CARD", "A770B_MODELS", "A770B_DOWNLOAD_DIR"):
        assert key in action1_new

    # Existing A770B_MODELS in builder.env makes plan say "keep existing", not "write".
    lay_keep = _make_layout(tmp_path / "keep", with_card=False)
    cfg_keep = lay_keep["xdg"] / "a770-builder"
    cfg_keep.mkdir(parents=True)
    user_keep = cfg_keep / "builder.env"
    user_keep.write_text("A770B_MODELS=/keep/models\n", encoding="utf-8")
    r_keep = _run_setup(lay_keep, ["--plan", "--json", "--models", "/other/models"])
    assert r_keep.returncode == 0, r_keep.stderr
    action1_keep = json.loads(r_keep.stdout)["actions"][0]["text"]
    assert f"keep existing A770B_MODELS in {user_keep}" in action1_keep
    assert "A770B_DOWNLOAD_DIR" not in action1_keep
    written_part = action1_keep.split(";", 1)[0]
    assert "A770B_MODELS" not in written_part

    # Per-mode builder.display.env alone makes _install UPGRADED.
    lay_mode = _make_layout(tmp_path / "mode", with_card=False)
    cfg_mode = lay_mode["xdg"] / "a770-builder"
    cfg_mode.mkdir(parents=True)
    (cfg_mode / "builder.display.env").write_text("A770B_VRAM_CAP_GIB=13.0\n", encoding="utf-8")
    r_mode = _run_setup(lay_mode, ["--plan", "--json"])
    assert r_mode.returncode == 0, r_mode.stderr
    doc_mode = json.loads(r_mode.stdout)
    assert doc_mode["config"]["install"] == "UPGRADED"
    assert "A770B_SWITCH=ask" not in doc_mode["actions"][0]["text"]


def test_step3_vllm_env_rewrite_preserves_mode_and_takes_backup(tmp_path: Path):
    # N2: rewriting setup-managed compose/vllm.env preserves its mode and writes a sibling backup.
    layout = _make_layout(tmp_path)
    dirty_dir = layout["data"] / "dri-by-path"
    dirty_dir.mkdir(parents=True)
    stray = dirty_dir / "pci-0000:99:00.0-card"
    stray.write_text("stray\n", encoding="utf-8")

    res1 = _run_setup(layout, ["--apply", "--yes", "--engines", "vllm"])
    assert res1.returncode == 0, res1.stderr

    vllm_env = layout["proj"] / "compose" / "vllm.env"
    vllm_env.chmod(0o640)
    orig_bytes = vllm_env.read_bytes()
    stray.unlink()

    res2 = _run_setup(layout, ["--apply", "--yes", "--engines", "vllm"])
    assert res2.returncode == 0, res2.stderr
    assert stat.S_IMODE(vllm_env.stat().st_mode) == 0o640
    backups = sorted(vllm_env.parent.glob("vllm.env.bak.*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == orig_bytes
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o640
    manifest = json.loads((layout["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert {"path": str(backups[0]), "of": str(vllm_env)} in manifest["backups"]


def test_project_path_with_hash_round_trips_through_local_build_sh(tmp_path: Path):
    # N3: project path containing '#' survives local-build.sh builder.env parsing.
    layout = _make_layout(tmp_path / "proj#1'test", with_card=False)
    res = _run_setup(layout, ["--apply", "--yes"])
    assert res.returncode == 0, res.stderr

    installed = tmp_path / "installed-skill" / "scripts"
    installed.mkdir(parents=True)
    shutil.copy2(layout["script"], installed / "local-build.sh")
    probe = subprocess.run(
        ["/bin/bash", str(installed / "local-build.sh"), "version"],
        capture_output=True,
        text=True,
        env={
            "PATH": layout["env"]["PATH"],
            "HOME": str(layout["home"]),
            "XDG_CONFIG_HOME": str(layout["xdg"]),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        },
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    reported = "\n".join(probe.stdout.splitlines() + probe.stderr.splitlines())
    assert str(layout["proj"]) in reported


def test_flock_cleaned_on_under_lock_refusal_and_engine_lock_files_listed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # N4 (part 1): under-lock refusal in an existing data_dir cleans up newly created setup.flock.
    lay1 = _make_layout(tmp_path / "flock-clean")

    def _fail_under_lock(_setup_plan, setup_apply):
        orig = setup_apply.read_manifest
        calls = {"n": 0}

        def _wrapped(path: Path):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise setup_apply.ManifestError("simulated under-lock manifest failure")
            return orig(path)

        monkeypatch.setattr(setup_apply, "read_manifest", _wrapped)

    rc = _run_in_process(lay1, monkeypatch, ["--apply", "--yes"], before_run=_fail_under_lock)
    assert rc == 2
    assert not (lay1["data"] / "setup.flock").exists()

    # N4 (part 2): newly created engines.lock.json, .bak, and engines.lock.flock are listed in manifest.
    lay2 = _make_layout(tmp_path / "eng-sidecars")
    res2 = _run_setup(lay2, ["--apply", "--yes", "--engines", "llama-vulkan"])
    assert res2.returncode == 0, res2.stderr
    manifest2 = json.loads((lay2["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    for name in ("engines.lock.json", "engines.lock.json.bak", "engines.lock.flock"):
        assert str(lay2["data"] / name) in manifest2["files"]

    # Pre-existing engines.lock.flock is NOT listed as created by setup.
    lay3 = _make_layout(tmp_path / "pre-flock")
    pre_flock = lay3["data"] / "engines.lock.flock"
    pre_flock.write_text("", encoding="utf-8")
    res3 = _run_setup(lay3, ["--apply", "--yes", "--engines", "llama-vulkan"])
    assert res3.returncode == 0, res3.stderr
    manifest3 = json.loads((lay3["data"] / "setup-manifest.json").read_text(encoding="utf-8"))
    assert str(pre_flock) not in manifest3["files"]
    assert str(lay3["data"] / "engines.lock.json") in manifest3["files"]


def test_empty_existing_keys_and_env_models_download_dir(tmp_path: Path):
    # N5 (part 1): empty project A770B_REFUSE= counts as unset and appends to per-user builder.env.
    lay1 = _make_layout(tmp_path / "empty-proj", with_card=False)
    (lay1["proj"] / "config" / "builder.env").write_text("A770B_REFUSE=\n", encoding="utf-8")
    res1 = _run_setup(lay1, ["--apply", "--yes", "--refuse", "/live/a"])
    assert res1.returncode == 0, res1.stderr
    assert "kept existing A770B_REFUSE" not in res1.stdout
    assert "set A770B_REFUSE in" not in res1.stdout
    user1 = (lay1["xdg"] / "a770-builder" / "builder.env").read_text(encoding="utf-8")
    assert "A770B_REFUSE='/live/a'" in user1

    # N5 (part 2): empty per-mode A770B_REFUSE= shadows user builder.env, so edit target names per-mode file.
    lay2 = _make_layout(tmp_path / "empty-mode", with_card=False)
    cfg2 = lay2["xdg"] / "a770-builder"
    cfg2.mkdir(parents=True)
    mode2 = cfg2 / "builder.display.env"
    mode2.write_text("\n".join(["A770B_REFUSE=", "A770B_VRAM_CAP_GIB=", ""]), encoding="utf-8")
    res2 = _run_setup(lay2, ["--apply", "--yes", "--refuse", "/live/b"])
    assert res2.returncode == 0, res2.stderr
    user2_text = (cfg2 / "builder.env").read_text(encoding="utf-8")
    assert "A770B_REFUSE" not in user2_text
    assert f"edit {mode2}" in res2.stdout
    assert f"set A770B_REFUSE in {mode2}" in res2.stdout
    assert f"set A770B_VRAM_CAP_GIB in {mode2}" in res2.stdout

    # N5 (part 3): A770B_MODELS set only in env + --models skips writing A770B_DOWNLOAD_DIR.
    lay3 = _make_layout(tmp_path / "env-models", with_card=False)
    res3 = _run_setup(
        lay3,
        ["--apply", "--yes", "--models", "/flag/models"],
        extra_env={"A770B_MODELS": "/env/models"},
    )
    assert res3.returncode == 0, res3.stderr
    user3_text = (lay3["xdg"] / "a770-builder" / "builder.env").read_text(encoding="utf-8")
    assert "A770B_MODELS='/flag/models'" in user3_text
    assert "A770B_DOWNLOAD_DIR" not in user3_text


def test_ctrl_c_during_child_reports_changes_and_rerun_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    # N6 (part 1): in-process KeyboardInterrupt during child in text and JSON mode.
    for json_flag, tag in ((False, "txt"), (True, "json")):
        lay = _make_layout(tmp_path / f"ki-{tag}")

        def _interrupt_child(_setup_plan, setup_apply):
            def _raise(*_args, **_kwargs):
                raise KeyboardInterrupt()

            monkeypatch.setattr(setup_apply, "_run_child", _raise)

        argv = ["--apply", "--yes", "--engines", "llama-vulkan"]
        if json_flag:
            argv.append("--json")
        rc = _run_in_process(lay, monkeypatch, argv, before_run=_interrupt_child)
        cap = capsys.readouterr()
        assert rc != 0
        assert "Traceback" not in cap.err
        user_env = lay["xdg"] / "a770-builder" / "builder.env"
        if json_flag:
            doc = json.loads(cap.out)
            assert doc["error"]["step"] == "engines"
            assert f"created file {user_env}" in doc["error"]["already_changed"]
            assert "setup --apply --yes --engines llama-vulkan --json" in doc["error"]["rerun"]
        else:
            assert str(user_env) in cap.err
            assert "setup --apply --yes --engines llama-vulkan" in cap.err

    # N6 (part 2): real SIGINT to subprocess session while warm_cache.sh is running.
    lay_sig = _make_layout(tmp_path / "sigint")
    marker = tmp_path / "warm-started"
    _write_exec(
        lay_sig["proj"] / "harness" / "warm_cache.sh",
        f"#!/bin/sh\ntouch {_sh_quote(marker)}\nexec sleep 30\n",
    )
    proc = subprocess.Popen(
        ["/bin/bash", str(lay_sig["script"]), "setup", "--apply", "--yes"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(lay_sig["env"]),
        cwd=str(lay_sig["proj"]),
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not marker.exists():
            if proc.poll() is not None:
                raise AssertionError(f"process exited early ({proc.returncode}): {proc.stderr.read() if proc.stderr else ''}")
            if time.monotonic() >= deadline:
                raise AssertionError("timed out waiting for warm_cache stub to start")
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGINT)
        out, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=5)
    assert proc.returncode != 0
    assert "Traceback" not in err
    assert "Already changed:" in err
    assert str(lay_sig["xdg"] / "a770-builder" / "builder.env") in err
    assert "setup --apply --yes" in err
    assert "step 1 (builder.env):" in out


def test_vllm_by_path_compose_quoting_and_refusal(tmp_path: Path):
    # N7: apostrophe in A770B_DATA uses Compose double quotes, never shell '\'' escaping.
    sys.path.insert(0, str(ROOT / "harness"))
    try:
        import engine_state
    finally:
        if str(ROOT / "harness") in sys.path:
            sys.path.remove(str(ROOT / "harness"))

    lay_ok = _make_layout(tmp_path / "quote-ok", create_data_dir=False)
    apos_data = tmp_path / "o'brien-data"
    apos_data.mkdir()
    res = _run_setup(
        lay_ok,
        ["--apply", "--yes", "--engines", "vllm"],
        extra_env={"A770B_DATA": str(apos_data)},
    )
    assert res.returncode == 0, res.stderr
    vllm_env = lay_ok["proj"] / "compose" / "vllm.env"
    vllm_text = vllm_env.read_text(encoding="utf-8")
    assert "'\\''" not in vllm_text
    assert f'A770B_BY_PATH_DIR="{apos_data / "dri-by-path"}"' in vllm_text
    assert engine_state.read_compose_env_var(vllm_env, "A770B_BY_PATH_DIR") == str(apos_data / "dri-by-path")

    # Paths Compose cannot safely represent (colon or mixed single+double quotes) refuse before writing.
    for label, bad_dir in (
        ("colon", tmp_path / "bad:colon"),
        ("mixed", tmp_path / "bad'and\"quotes"),
    ):
        lay_bad = _make_layout(tmp_path / f"quote-{label}", create_data_dir=False)
        bad_dir.mkdir()
        before = _snapshot(_roots(lay_bad))
        r_bad = _run_setup(
            lay_bad,
            ["--apply", "--yes", "--engines", "vllm"],
            extra_env={"A770B_DATA": str(bad_dir)},
        )
        assert r_bad.returncode == 2
        assert "A770B_DATA" in r_bad.stderr
        assert _snapshot(_roots(lay_bad)) == before


def test_changelog_short_sentences_and_existing_env_in_symlink_config_dir(tmp_path: Path):
    # N8: Unreleased changelog uses short sentences, and existing builder.env under symlinked config dir updates cleanly.
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = changelog.split("## Unreleased", 1)[1].split("\n## ", 1)[0]
    assert "_install" not in unreleased
    assert "match `harness/env.sh`" not in unreleased
    assert "matches `harness/env.sh`" not in unreleased
    for bullet in [ln.strip() for ln in unreleased.splitlines() if ln.strip().startswith("- ")]:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", bullet) if s.strip()]
        assert all(len(s.split()) <= 40 for s in sentences), bullet

    layout = _make_layout(tmp_path / "sym-cfg", with_card=False)
    real_cfg = tmp_path / "real-cfg"
    real_cfg.mkdir()
    (real_cfg / "builder.env").write_text("A770B_MODELS=/keep/models\n", encoding="utf-8")
    (layout["xdg"] / "a770-builder").symlink_to(real_cfg)

    res = _run_setup(layout, ["--apply", "--yes", "--refuse", "/live/repo"])
    assert res.returncode == 0, res.stderr
    assert "A770B_REFUSE='/live/repo'" in (real_cfg / "builder.env").read_text(encoding="utf-8")


def _run_setup_custom(
    layout: dict,
    args: list[str],
    *,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    pop_env: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    env = dict(layout["env"])
    for key in pop_env:
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["/bin/bash", str(layout["script"]), "setup", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd or layout["proj"]),
        check=False,
    )


def test_preflight_seat_refuse_overlap_expands_vars_and_ignores_cwd(tmp_path: Path):
    # B1: SEAT=$A770B_DATA/seat and REFUSE=~/src run from under ~/src must not falsely overlap via cwd.
    lay_ok = _make_layout(tmp_path / "b1-ok", with_card=False, create_data_dir=False)
    src_ok = lay_ok["home"] / "src"
    src_ok.mkdir()
    cfg_ok = lay_ok["xdg"] / "a770-builder"
    cfg_ok.mkdir(parents=True)
    (cfg_ok / "builder.env").write_text(
        "\n".join([
            "A770B_SEAT=$A770B_DATA/seat",
            "A770B_REFUSE=~/src",
            "",
        ]),
        encoding="utf-8",
    )
    res_ok = _run_setup_custom(lay_ok, ["--apply", "--yes"], cwd=src_ok, pop_env=("A770B_DATA",))
    assert res_ok.returncode == 0, res_ok.stderr

    # Unexpanded or relative A770B_SEAT is skipped by overlap check rather than resolved against cwd.
    for label, seat_val in (("unset", "'$UNSET_SEAT_VAR/seat'"), ("relative", "relative/seat")):
        lay_skip = _make_layout(tmp_path / f"b1-{label}", with_card=False)
        src_skip = lay_skip["home"] / "src"
        src_skip.mkdir()
        cfg_skip = lay_skip["xdg"] / "a770-builder"
        cfg_skip.mkdir(parents=True)
        (cfg_skip / "builder.env").write_text(
            "\n".join([
                f"A770B_SEAT={seat_val}",
                "A770B_REFUSE=~/src",
                "",
            ]),
            encoding="utf-8",
        )
        res_skip = _run_setup_custom(lay_skip, ["--apply", "--yes"], cwd=src_skip)
        assert res_skip.returncode == 0, res_skip.stderr

    # Real overlap with REFUSE="$HOME/src" is caught and leaves trees unchanged.
    lay_hit = _make_layout(tmp_path / "b1-hit", with_card=False)
    seat_hit = lay_hit["home"] / "src" / "seat"
    seat_hit.mkdir(parents=True)
    cfg_hit = lay_hit["xdg"] / "a770-builder"
    cfg_hit.mkdir(parents=True)
    (cfg_hit / "builder.env").write_text('A770B_REFUSE="$HOME/src"\n', encoding="utf-8")
    before_hit = _snapshot(_roots(lay_hit))
    res_hit = _run_setup(lay_hit, ["--apply", "--yes", "--seat-repo", str(seat_hit)])
    assert res_hit.returncode == 2
    assert "A770B_REFUSE" in res_hit.stderr
    assert _snapshot(_roots(lay_hit)) == before_hit


def test_builder_env_syntax_refused_in_apply_and_gap_in_plan(tmp_path: Path):
    # N1: unsupported builder.env lines are gaps in plan and exit 2 before any write in apply.
    bad_cases = (
        ("if_then", "A770B_MODELS=/tmp/m\nif [ -d /tmp ]; then\n  A770B_DATA=/tmp/x\nfi\n", 2),
        ("colon_default", ': "${A770B_DATA:=/tmp/x}"\n', 1),
        ("and_list", "test -d /tmp && A770B_DATA=/tmp/x\n", 1),
        ("dot_source", ". other.env\n", 1),
        ("semi_export", "A770B_DATA=/tmp/x; export A770B_DATA\n", 1),
        ("trailing_semi", "A770B_DATA=/tmp/x;\n", 1),
        ("spaced_eq", "A770B_DATA = /tmp/x\n", 1),
        ("pipe", "A770B_DATA=/tmp/x|cat\n", 1),
        ("amp", "A770B_DATA=/tmp/x&\n", 1),
        ("cmd_sub_unquoted", "A770B_DATA=$(pwd)/x\n", 1),
        ("cmd_sub_dquoted", 'A770B_DATA="$(pwd)/x"\n', 1),
    )
    for label, body, lineno in bad_cases:
        lay = _make_layout(tmp_path / f"bad-{label}", with_card=False)
        cfg = lay["xdg"] / "a770-builder"
        cfg.mkdir(parents=True)
        user_env = cfg / "builder.env"
        user_env.write_text(body, encoding="utf-8")
        before = _snapshot(_roots(lay))

        plan_res = _run_setup(lay, ["--plan"])
        assert plan_res.returncode == 0, plan_res.stderr
        assert f"gap: {user_env}:{lineno}:" in plan_res.stdout
        assert _snapshot(_roots(lay)) == before

        apply_res = _run_setup(lay, ["--apply", "--yes"])
        assert apply_res.returncode == 2
        assert f"{user_env}:{lineno}:" in apply_res.stderr
        assert _snapshot(_roots(lay)) == before

    # Bad line in per-mode file is also named and refused.
    lay_mode = _make_layout(tmp_path / "bad-mode", with_card=False)
    cfg_mode = lay_mode["xdg"] / "a770-builder"
    cfg_mode.mkdir(parents=True)
    mode_env = cfg_mode / "builder.display.env"
    mode_env.write_text("A770B_VRAM_CAP_GIB=13.0\nexport A770B_SWITCH\n", encoding="utf-8")
    before_mode = _snapshot(_roots(lay_mode))
    res_mode = _run_setup(lay_mode, ["--apply", "--yes"])
    assert res_mode.returncode == 2
    assert f"{mode_env}:2:" in res_mode.stderr
    assert _snapshot(_roots(lay_mode)) == before_mode

    # Shipped builder.env.example (every assignment uncommented) + quoted special chars are accepted.
    lay_ex = _make_layout(tmp_path / "shipped-example", with_card=False)
    cfg_ex = lay_ex["xdg"] / "a770-builder"
    cfg_ex.mkdir(parents=True)
    raw_example = (ROOT / "config" / "builder.env.example").read_text(encoding="utf-8")
    uncommented = "\n".join(
        re.sub(r"^#([A-Za-z_][A-Za-z0-9_]*=)", r"\1", ln) for ln in raw_example.splitlines()
    )
    uncommented = "\n".join([
        uncommented,
        "A770B_Q1='a;b&c|d$(e)'",
        'A770B_Q2="a;b&c|d"',
        'A770B_Q3="a\\$(e)"',
        "",
    ])
    (cfg_ex / "builder.env").write_text(uncommented, encoding="utf-8")
    plan_ex = _run_setup(lay_ex, ["--plan", "--json"])
    assert plan_ex.returncode == 0, plan_ex.stderr
    assert json.loads(plan_ex.stdout)["config"]["env_errors"] == []
    apply_ex = _run_setup(lay_ex, ["--apply", "--yes"])
    assert apply_ex.returncode == 0, apply_ex.stderr


def test_builder_env_helper_variable_expansion(tmp_path: Path):
    # N2: helper variables defined in earlier lines or files expand in A770B_DATA and other paths.
    lay1 = _make_layout(tmp_path / "helper-same", with_card=False, create_data_dir=False)
    root1 = tmp_path / "u-root"
    cfg1 = lay1["xdg"] / "a770-builder"
    cfg1.mkdir(parents=True)
    (cfg1 / "builder.env").write_text(
        "\n".join([
            f"ROOT={_sh_quote(root1)}",
            'A770B_DATA="$ROOT/data"',
            'A770B_UV_CACHE="$ROOT/uv"',
            "",
        ]),
        encoding="utf-8",
    )
    plan1 = _run_setup_custom(lay1, ["--plan", "--json"], pop_env=("A770B_DATA",))
    assert plan1.returncode == 0, plan1.stderr
    doc1 = json.loads(plan1.stdout)
    assert doc1["config"]["env_errors"] == []
    assert doc1["config"]["engines_lock"]["path"] == str(root1 / "data" / "engines.lock.json")

    res1 = _run_setup_custom(lay1, ["--apply", "--yes"], pop_env=("A770B_DATA",))
    assert res1.returncode == 0, res1.stderr
    manifest1 = json.loads((root1 / "data" / "setup-manifest.json").read_text(encoding="utf-8"))
    assert manifest1["uv_cache_dir"] == str(root1 / "uv")

    # Helper variable defined in project builder.env expands in user builder.env.
    lay2 = _make_layout(tmp_path / "helper-proj", with_card=False, create_data_dir=False)
    root2 = tmp_path / "p-root"
    (lay2["proj"] / "config" / "builder.env").write_text(f"ROOT={_sh_quote(root2)}\n", encoding="utf-8")
    cfg2 = lay2["xdg"] / "a770-builder"
    cfg2.mkdir(parents=True)
    (cfg2 / "builder.env").write_text('A770B_DATA="$ROOT/data"\n', encoding="utf-8")
    res2 = _run_setup_custom(lay2, ["--apply", "--yes"], pop_env=("A770B_DATA",))
    assert res2.returncode == 0, res2.stderr
    assert (root2 / "data" / "setup-manifest.json").is_file()


def test_tilde_after_colon_in_list_values(tmp_path: Path):
    # N4: unquoted ~ after ':' expands like bash; quoted '~' stays literal.
    lay = _make_layout(tmp_path / "tilde-list", with_card=False)
    cfg = lay["xdg"] / "a770-builder"
    cfg.mkdir(parents=True)
    (cfg / "builder.env").write_text(
        "\n".join([
            "A770B_REFUSE=/opt/live:~/src:~",
            "A770B_MODELS=/opt/m:~/models",
            "",
        ]),
        encoding="utf-8",
    )
    plan_res = _run_setup(lay, ["--plan", "--json"])
    assert plan_res.returncode == 0, plan_res.stderr
    doc = json.loads(plan_res.stdout)
    assert doc["choices"]["refuse"] == ["/opt/live", str(lay["home"] / "src"), str(lay["home"])]
    assert doc["choices"]["models"] == ["/opt/m", str(lay["home"] / "models")]

    seat_inside = lay["home"] / "src" / "seat"
    seat_inside.mkdir(parents=True)
    before = _snapshot(_roots(lay))
    refused = _run_setup(lay, ["--apply", "--yes", "--seat-repo", str(seat_inside)])
    assert refused.returncode == 2
    assert "A770B_REFUSE" in refused.stderr
    assert _snapshot(_roots(lay)) == before

    # Quoted '~/literal' after ':' is not tilde-expanded.
    (cfg / "builder.env").write_text('A770B_MODELS="/opt/m:~/literal"\n', encoding="utf-8")
    quoted_plan = _run_setup(lay, ["--plan", "--json"])
    assert quoted_plan.returncode == 0, quoted_plan.stderr
    assert json.loads(quoted_plan.stdout)["choices"]["models"] == ["/opt/m", "~/literal"]


def test_upgraded_host_without_switch_reports_remaining_and_silent_when_set(tmp_path: Path):
    lay_upg = _make_layout(tmp_path / "upgraded", with_card=False)
    cfg_dir = lay_upg["xdg"] / "a770-builder"
    cfg_dir.mkdir(parents=True)
    user_env = cfg_dir / "builder.env"
    user_env.write_text("A770B_MODELS=/keep/models\n", encoding="utf-8")

    res1 = _run_setup(lay_upg, ["--apply", "--yes", "--json"])
    assert res1.returncode == 0, res1.stderr
    doc1 = json.loads(res1.stdout)
    assert "A770B_SWITCH" not in user_env.read_text(encoding="utf-8")
    assert any(
        "A770B_SWITCH is not set" in item
        and "replaced without asking" in item
        and "A770B_SWITCH=ask" in item
        and str(user_env) in item
        for item in doc1["remaining"]
    ), doc1["remaining"]

    user_env.write_text(user_env.read_text(encoding="utf-8") + "A770B_SWITCH=never\n", encoding="utf-8")
    res2 = _run_setup(lay_upg, ["--apply", "--yes", "--json"])
    assert res2.returncode == 0, res2.stderr
    doc2 = json.loads(res2.stdout)
    assert all("A770B_SWITCH" not in item for item in doc2["remaining"]), doc2["remaining"]

    lay_new = _make_layout(tmp_path / "fresh", with_card=False)
    res_new = _run_setup(lay_new, ["--apply", "--yes", "--json"])
    assert res_new.returncode == 0, res_new.stderr
    doc_new = json.loads(res_new.stdout)
    new_env = lay_new["xdg"] / "a770-builder" / "builder.env"
    assert "A770B_SWITCH='ask'" in new_env.read_text(encoding="utf-8")
    assert all("A770B_SWITCH" not in item for item in doc_new["remaining"]), doc_new["remaining"]


def test_existing_compose_env_drm_card_mismatch_reports_both_values_and_keeps_file(tmp_path: Path):
    # 1. Card-only by-path mismatch keeps file unchanged and names both values in step 2 and remaining.
    lay_card = _make_layout(tmp_path / "card-only")
    compose_env = lay_card["proj"] / "compose" / "a770-vulkan.env"
    mismatched_card = "/dev/dri/by-path/pci-0000:0b:00.0-card"
    orig_card = "\n".join([
        "# pre-existing",
        f"A770B_DRM_CARD={mismatched_card}",
        "",
    ]).encode("utf-8")
    compose_env.write_bytes(orig_card)

    res = _run_setup(lay_card, ["--apply", "--yes", "--engines", "llama-vulkan", "--json"])
    assert res.returncode == 0, res.stderr
    assert compose_env.read_bytes() == orig_card
    doc = json.loads(res.stdout)
    expected_card = str(lay_card["dri"] / "by-path" / f"pci-{lay_card['bdf']}-card")
    step2 = next(s for s in doc["steps"] if s["step"] == 2)
    assert step2["status"] == "kept"
    assert "A770B_DRM_CARD" in step2["detail"]
    assert "A770B_DRM_RENDER" not in step2["detail"]
    assert mismatched_card in step2["detail"]
    assert expected_card in step2["detail"]
    rem_card = [item for item in doc["remaining"] if str(compose_env) in item]
    assert len(rem_card) == 1, doc["remaining"]
    assert "A770B_DRM_CARD" in rem_card[0]
    assert "A770B_DRM_RENDER" not in rem_card[0]
    assert mismatched_card in rem_card[0]
    assert expected_card in rem_card[0]

    # 2. Render-only by-path mismatch keeps file unchanged and names both values in step 2 and one remaining item.
    lay_render = _make_layout(tmp_path / "render-only")
    compose_render = lay_render["proj"] / "compose" / "a770-vulkan.env"
    match_card_r = str(lay_render["dri"] / "by-path" / f"pci-{lay_render['bdf']}-card")
    mismatched_render = "/dev/dri/by-path/pci-0000:0b:00.0-render"
    expected_render = str(lay_render["dri"] / "by-path" / f"pci-{lay_render['bdf']}-render")
    orig_render = "\n".join([
        "# pre-existing",
        f"A770B_DRM_CARD={match_card_r}",
        f"A770B_DRM_RENDER={mismatched_render}",
        "",
    ]).encode("utf-8")
    compose_render.write_bytes(orig_render)

    res_render = _run_setup(lay_render, ["--apply", "--yes", "--engines", "llama-vulkan", "--json"])
    assert res_render.returncode == 0, res_render.stderr
    assert compose_render.read_bytes() == orig_render
    doc_render = json.loads(res_render.stdout)
    step2_render = next(s for s in doc_render["steps"] if s["step"] == 2)
    assert step2_render["status"] == "kept"
    assert "A770B_DRM_RENDER" in step2_render["detail"]
    assert "A770B_DRM_CARD" not in step2_render["detail"]
    assert mismatched_render in step2_render["detail"]
    assert expected_render in step2_render["detail"]
    rem_render = [item for item in doc_render["remaining"] if str(compose_render) in item]
    assert len(rem_render) == 1, doc_render["remaining"]
    assert "A770B_DRM_RENDER" in rem_render[0]
    assert "A770B_DRM_CARD" not in rem_render[0]
    assert mismatched_render in rem_render[0]
    assert expected_render in rem_render[0]

    # 3. Both card and render mismatch report every differing line in step 2 and one remaining item.
    lay_both = _make_layout(tmp_path / "both")
    compose_both = lay_both["proj"] / "compose" / "a770-vulkan.env"
    expected_card_b = str(lay_both["dri"] / "by-path" / f"pci-{lay_both['bdf']}-card")
    expected_render_b = str(lay_both["dri"] / "by-path" / f"pci-{lay_both['bdf']}-render")
    orig_both = "\n".join([
        f"A770B_DRM_CARD={mismatched_card}",
        f"A770B_DRM_RENDER={mismatched_render}",
        "",
    ]).encode("utf-8")
    compose_both.write_bytes(orig_both)

    res_both = _run_setup(lay_both, ["--apply", "--yes", "--engines", "llama-vulkan", "--json"])
    assert res_both.returncode == 0, res_both.stderr
    assert compose_both.read_bytes() == orig_both
    doc_both = json.loads(res_both.stdout)
    step2_both = next(s for s in doc_both["steps"] if s["step"] == 2)
    assert step2_both["status"] == "kept"
    for needle in (
        "A770B_DRM_CARD",
        mismatched_card,
        expected_card_b,
        "A770B_DRM_RENDER",
        mismatched_render,
        expected_render_b,
    ):
        assert needle in step2_both["detail"]
    rem_both = [item for item in doc_both["remaining"] if str(compose_both) in item]
    assert len(rem_both) == 1, doc_both["remaining"]
    for needle in (
        "A770B_DRM_CARD",
        mismatched_card,
        expected_card_b,
        "A770B_DRM_RENDER",
        mismatched_render,
        expected_render_b,
    ):
        assert needle in rem_both[0]

    # 4. SGLang keeps file unchanged and reports differing by-path and resolved nodes in one item;
    #    when resolved nodes cannot be resolved, those node lines stay silent.
    lay_sg = _make_layout(tmp_path / "sglang-both")
    sg_env = lay_sg["proj"] / "compose" / "b70-sglang.env"
    exp_sg_card = str(lay_sg["dri"] / "by-path" / f"pci-{lay_sg['bdf']}-card")
    exp_sg_render = str(lay_sg["dri"] / "by-path" / f"pci-{lay_sg['bdf']}-render")
    exp_sg_card_node = os.path.realpath(str(lay_sg["dri"] / "card2"))
    exp_sg_render_node = os.path.realpath(str(lay_sg["dri"] / "renderD130"))
    cur_sg_card_node = "/dev/dri/card1"
    cur_sg_render_node = "/dev/dri/renderD129"
    orig_sg = "\n".join([
        f"A770B_DRM_CARD={mismatched_card}",
        f"A770B_DRM_RENDER={mismatched_render}",
        f"A770B_SGLANG_CARD_NODE={cur_sg_card_node}",
        f"A770B_SGLANG_RENDER_NODE={cur_sg_render_node}",
        "",
    ]).encode("utf-8")
    sg_env.write_bytes(orig_sg)

    res_sg = _run_setup(lay_sg, ["--apply", "--yes", "--engines", "sglang", "--json"])
    assert res_sg.returncode == 0, res_sg.stderr
    assert sg_env.read_bytes() == orig_sg
    doc_sg = json.loads(res_sg.stdout)
    step2_sg = next(s for s in doc_sg["steps"] if s["step"] == 2)
    assert step2_sg["status"] == "kept"
    sg_needles = (
        "A770B_DRM_CARD",
        mismatched_card,
        exp_sg_card,
        "A770B_DRM_RENDER",
        mismatched_render,
        exp_sg_render,
        "A770B_SGLANG_CARD_NODE",
        cur_sg_card_node,
        exp_sg_card_node,
        "A770B_SGLANG_RENDER_NODE",
        cur_sg_render_node,
        exp_sg_render_node,
    )
    for needle in sg_needles:
        assert needle in step2_sg["detail"]
    rem_sg = [item for item in doc_sg["remaining"] if str(sg_env) in item]
    assert len(rem_sg) == 1, doc_sg["remaining"]
    for needle in sg_needles:
        assert needle in rem_sg[0]

    lay_sg_unres = _make_layout(tmp_path / "sglang-unres")
    by_path_unres = lay_sg_unres["dri"] / "by-path"
    card_bp = by_path_unres / f"pci-{lay_sg_unres['bdf']}-card"
    render_bp = by_path_unres / f"pci-{lay_sg_unres['bdf']}-render"
    card_bp.unlink()
    render_bp.unlink()
    card_bp.write_text("", encoding="utf-8")
    render_bp.write_text("", encoding="utf-8")
    sg_unres_env = lay_sg_unres["proj"] / "compose" / "b70-sglang.env"
    orig_sg_unres = "\n".join([
        f"A770B_DRM_CARD={card_bp}",
        f"A770B_DRM_RENDER={render_bp}",
        f"A770B_SGLANG_CARD_NODE={cur_sg_card_node}",
        f"A770B_SGLANG_RENDER_NODE={cur_sg_render_node}",
        "",
    ]).encode("utf-8")
    sg_unres_env.write_bytes(orig_sg_unres)
    res_sg_unres = _run_setup(lay_sg_unres, ["--apply", "--yes", "--engines", "sglang", "--json"])
    assert res_sg_unres.returncode == 0, res_sg_unres.stderr
    assert sg_unres_env.read_bytes() == orig_sg_unres
    doc_sg_unres = json.loads(res_sg_unres.stdout)
    step2_sg_unres = next(s for s in doc_sg_unres["steps"] if s["step"] == 2)
    for var in (
        "A770B_DRM_CARD",
        "A770B_DRM_RENDER",
        "A770B_SGLANG_CARD_NODE",
        "A770B_SGLANG_RENDER_NODE",
    ):
        assert var not in step2_sg_unres["detail"]
        assert all(var not in item for item in doc_sg_unres["remaining"])

    # 5. Non-by-path values are ignored silently and file stays unchanged.
    lay_non_bypath = _make_layout(tmp_path / "non-bypath")
    compose_non = lay_non_bypath["proj"] / "compose" / "a770-vulkan.env"
    orig_non_bypath = "\n".join([
        "A770B_DRM_CARD=/dev/dri/card0",
        "A770B_DRM_RENDER=/dev/dri/renderD128",
        "",
    ]).encode("utf-8")
    compose_non.write_bytes(orig_non_bypath)
    res2 = _run_setup(lay_non_bypath, ["--apply", "--yes", "--engines", "llama-vulkan", "--json"])
    assert res2.returncode == 0, res2.stderr
    assert compose_non.read_bytes() == orig_non_bypath
    doc2 = json.loads(res2.stdout)
    step2_non_bypath = next(s for s in doc2["steps"] if s["step"] == 2)
    assert "A770B_DRM_CARD" not in step2_non_bypath["detail"]
    assert "A770B_DRM_RENDER" not in step2_non_bypath["detail"]
    assert all(
        "A770B_DRM_CARD" not in item and "A770B_DRM_RENDER" not in item
        for item in doc2["remaining"]
    )

    # 6. Unresolved configured card stays silent and keeps file unchanged.
    lay_unresolved = _make_layout(tmp_path / "unresolved", with_card=False, with_dri=False)
    compose_unres = lay_unresolved["proj"] / "compose" / "a770-vulkan.env"
    orig_unresolved = "\n".join([
        f"A770B_DRM_CARD={mismatched_card}",
        f"A770B_DRM_RENDER={mismatched_render}",
        "",
    ]).encode("utf-8")
    compose_unres.write_bytes(orig_unresolved)
    res3 = _run_setup(lay_unresolved, ["--apply", "--yes", "--engines", "llama-vulkan", "--json"])
    assert res3.returncode == 0, res3.stderr
    assert compose_unres.read_bytes() == orig_unresolved
    doc3 = json.loads(res3.stdout)
    step2_unresolved = next(s for s in doc3["steps"] if s["step"] == 2)
    assert "A770B_DRM_CARD" not in step2_unresolved["detail"]
    assert "A770B_DRM_RENDER" not in step2_unresolved["detail"]
    assert all(
        "A770B_DRM_CARD" not in item and "A770B_DRM_RENDER" not in item
        for item in doc3["remaining"]
    )

    # 7. Matching by-path nodes and matching SGLang resolved nodes stay silent.
    lay_match = _make_layout(tmp_path / "match")
    compose_match = lay_match["proj"] / "compose" / "a770-vulkan.env"
    match_card = str(lay_match["dri"] / "by-path" / f"pci-{lay_match['bdf']}-card")
    match_render = str(lay_match["dri"] / "by-path" / f"pci-{lay_match['bdf']}-render")
    orig_match = "\n".join([
        f"A770B_DRM_CARD={match_card}",
        f"A770B_DRM_RENDER={match_render}",
        "",
    ]).encode("utf-8")
    compose_match.write_bytes(orig_match)
    sg_match = lay_match["proj"] / "compose" / "b70-sglang.env"
    orig_sg_match = "\n".join([
        f"A770B_DRM_CARD={match_card}",
        f"A770B_DRM_RENDER={match_render}",
        f"A770B_SGLANG_CARD_NODE={os.path.realpath(str(lay_match['dri'] / 'card2'))}",
        f"A770B_SGLANG_RENDER_NODE={os.path.realpath(str(lay_match['dri'] / 'renderD130'))}",
        "",
    ]).encode("utf-8")
    sg_match.write_bytes(orig_sg_match)
    res4 = _run_setup(lay_match, ["--apply", "--yes", "--engines", "llama-vulkan,sglang", "--json"])
    assert res4.returncode == 0, res4.stderr
    assert compose_match.read_bytes() == orig_match
    assert sg_match.read_bytes() == orig_sg_match
    doc4 = json.loads(res4.stdout)
    step2_match = next(s for s in doc4["steps"] if s["step"] == 2)
    for var in (
        "A770B_DRM_CARD",
        "A770B_DRM_RENDER",
        "A770B_SGLANG_CARD_NODE",
        "A770B_SGLANG_RENDER_NODE",
    ):
        assert var not in step2_match["detail"]
        assert all(var not in item for item in doc4["remaining"])
