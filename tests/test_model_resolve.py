#!/usr/bin/env python3
"""Model directories, the shared resolver, the mount bound and the hash cache.

Every path is under tmp_path. HOME, XDG_CONFIG_HOME and A770B_PROJECT point at
empty directories so a developer config or model directory is not read.
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))

import model_resolve  # noqa: E402
from model_resolve import ResolveError, resolve_mount, resolve_name  # noqa: E402

ENV_SH = ROOT / "harness" / "env.sh"


@pytest.fixture(autouse=True)
def _clear_model_env(monkeypatch):
    for name in (
        "A770B_MODELS", "A770B_MODEL_STORE", "A770B_MODEL_SHA256", "A770B_DATA",
        "A770B_MODEL_MOUNT_DIR", "A770B_MODEL_VOLUME_OPTS", "A770B_SGLANG_MOUNT_AT",
        "A770B_MOUNTINFO",
    ):
        monkeypatch.delenv(name, raising=False)


def _isolated(tmp_path: Path) -> dict:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    project = tmp_path / "project"
    data = tmp_path / "data"
    for path in (home, xdg, project / "config", data):
        path.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("A770B_")}
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(xdg),
        A770B_PROJECT=str(project),
        A770B_DATA=str(data),
        A770B_CARD_MODE="display",
        PATH=os.environ["PATH"],
    )
    return env


def _bash(tmp_path: Path, script: str, **extra) -> subprocess.CompletedProcess:
    env = _isolated(tmp_path)
    env.update(extra)
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env=env, cwd=tmp_path,
    )


def test_one_directory_joins_the_name_and_a_missing_file_stays_there(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    (models / "a.gguf").write_bytes(b"a")
    monkeypatch.setenv("A770B_MODELS", str(models))
    assert resolve_name("a.gguf") == str(models / "a.gguf")
    assert resolve_name("missing.gguf") == str(models / "missing.gguf")


def test_working_directories_are_searched_before_storage(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    store = tmp_path / "store"
    for path in (first, second, store):
        path.mkdir()
    (second / "only-second.gguf").write_bytes(b"s")
    (store / "only-store.gguf").write_bytes(b"t")
    (first / "both.gguf").write_bytes(b"working")
    (store / "both.gguf").write_bytes(b"stored")
    monkeypatch.setenv("A770B_MODELS", f"{first}:{second}")
    monkeypatch.setenv("A770B_MODEL_STORE", str(store))
    assert resolve_name("only-second.gguf") == str(second / "only-second.gguf")
    assert resolve_name("only-store.gguf") == str(store / "only-store.gguf")
    assert resolve_name("both.gguf") == str(first / "both.gguf")


def test_search_depth_covers_a_snapshot_and_stops_past_it(tmp_path, monkeypatch):
    models = tmp_path / "models"
    monkeypatch.setenv("A770B_MODELS", str(models))
    found = models / "a" / "b" / "c" / "d"
    found.mkdir(parents=True)
    (found / "file.gguf").write_bytes(b"near")
    assert resolve_name("file.gguf") == str(found / "file.gguf")
    deep = models / "a" / "b" / "c" / "d" / "e"
    deep.mkdir()
    (deep / "deeper.gguf").write_bytes(b"far")
    assert resolve_name("deeper.gguf") == str(models / "deeper.gguf")
    assert not Path(resolve_name("deeper.gguf")).exists()


def test_hugging_face_snapshot_symlink_stays_inside_the_configured_directory(tmp_path, monkeypatch):
    models = tmp_path / "models"
    rev = models / "org" / "name" / "snapshots" / "rev"
    blobs = models / "org" / "name" / "blobs"
    rev.mkdir(parents=True)
    blobs.mkdir()
    (blobs / "sha").write_bytes(b"weights")
    link = rev / "model.gguf"
    link.symlink_to("../../blobs/sha")
    monkeypatch.setenv("A770B_MODELS", str(models))
    assert resolve_name("model.gguf") == str(link)
    assert link.is_symlink()
    spec = resolve_mount("model.gguf", "vulkan")
    assert spec["mount"] == str(models)
    assert spec["container"] == "/models/org/name/snapshots/rev/model.gguf"


def test_dot_prefixed_entries_are_not_models(tmp_path, monkeypatch):
    models = tmp_path / "models"
    hidden = models / ".part"
    hidden.mkdir(parents=True)
    (hidden / "file.gguf").write_bytes(b"partial")
    monkeypatch.setenv("A770B_MODELS", str(models))
    assert resolve_name("file.gguf") == str(models / "file.gguf")
    assert model_resolve.scan_tree(str(models)) == []


def test_split_gguf_counts_once_and_a_checkpoint_directory_is_a_model(tmp_path, monkeypatch):
    models = tmp_path / "models"
    (models / "nested").mkdir(parents=True)
    first = models / "nested" / "weights-00001-of-00002.gguf"
    second = models / "nested" / "weights-00002-of-00002.gguf"
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    checkpoint = models / "checkpoint"
    checkpoint.mkdir()
    (checkpoint / "config.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("A770B_MODELS", str(models))
    assert model_resolve.scan_tree(str(models)) == [str(checkpoint), str(first)]
    assert resolve_name("weights-00001-of-00002.gguf") == str(first)
    assert resolve_name("checkpoint") == str(checkpoint)


def test_direct_path_wins_unless_the_artifact_sha256_matches_the_other_copy(tmp_path, monkeypatch):
    models = tmp_path / "models"
    data = tmp_path / "data"
    models.mkdir()
    data.mkdir()
    direct = models / "m.gguf"
    nested = models / "sub"
    nested.mkdir()
    direct.write_bytes(b"direct")
    (nested / "m.gguf").write_bytes(b"nested")
    monkeypatch.setenv("A770B_MODELS", str(models))
    monkeypatch.setenv("A770B_DATA", str(data))
    assert resolve_name("m.gguf") == str(direct)
    digest = hashlib.sha256(b"nested").hexdigest()
    monkeypatch.setenv("A770B_MODEL_SHA256", digest)
    assert resolve_name("m.gguf") == str(nested / "m.gguf")
    cache = data / "model-hashes.json"
    cache.write_text("{not json", encoding="utf-8")
    assert resolve_name("m.gguf") == str(nested / "m.gguf")
    loaded = json.loads(cache.read_text(encoding="utf-8"))
    assert any(item.get("sha256") == digest for item in loaded.values())


def test_sha256_in_a_later_directory_beats_an_earlier_copy(tmp_path, monkeypatch):
    working = tmp_path / "working"
    store = tmp_path / "store"
    data = tmp_path / "data"
    working.mkdir()
    store.mkdir()
    data.mkdir()
    (working / "m.gguf").write_bytes(b"old")
    (store / "m.gguf").write_bytes(b"wanted")
    monkeypatch.setenv("A770B_MODELS", str(working))
    monkeypatch.setenv("A770B_MODEL_STORE", str(store))
    monkeypatch.setenv("A770B_DATA", str(data))
    monkeypatch.setenv("A770B_MODEL_SHA256", hashlib.sha256(b"wanted").hexdigest())
    assert resolve_name("m.gguf") == str(store / "m.gguf")


def test_strata_relative_fields_are_noted_and_absolute_fields_are_not(tmp_path, monkeypatch, capsys):
    models = tmp_path / "models"
    models.mkdir()
    path = models / "run.strata.json"
    path.write_text(json.dumps({"exe": "rel", "cwd": "/abs", "tokenizer": "tok"}), encoding="utf-8")
    monkeypatch.setenv("A770B_MODELS", str(models))
    assert resolve_name("run.strata.json") == str(path)
    err = capsys.readouterr().err
    assert "non-absolute exe" in err and "tokenizer" in err
    path.write_text(
        json.dumps({"exe": "/usr/bin/engine", "cwd": "/work", "tokenizer": "/tok"}),
        encoding="utf-8",
    )
    assert resolve_name("run.strata.json") == str(path)
    assert capsys.readouterr().err == ""


def test_bench_speed_dry_run_passes_dry_to_the_mount(tmp_path):
    text = (ROOT / "harness" / "bench_speed.sh").read_text(encoding="utf-8")
    assert 'prepare_model_mount "$MODEL_NAME" "${BACKEND:-vulkan}" dry' in text


def test_override_directory_names_the_next_command(tmp_path):
    dest = tmp_path / "logs" / "compose-shards.override.json"
    dest.mkdir(parents=True)
    with pytest.raises(ResolveError, match="serve or bench"):
        model_resolve.write_bind_override(str(dest), [])
    assert dest.is_dir()


def test_dry_prepare_does_not_write_or_delete_the_shard_override(tmp_path):
    home = tmp_path / "weights"
    home.mkdir()
    first = home / "weights-00001-of-00002.gguf"
    second = home / "weights-00002-of-00002.gguf"
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    override = tmp_path / "data" / "logs" / "compose-shards.override.json"
    override.parent.mkdir(parents=True)
    override.write_text('{"stale": true}\n', encoding="utf-8")
    script = f'''
set -euo pipefail
. "{ENV_SH}"
prepare_model_mount "{first}" vulkan dry
printf '%s\\n' "${{A770B_SHARD_OVERRIDE}}"
'''
    done = _bash(tmp_path, script, A770B_MODELS=str(tmp_path / "models"))
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "1"
    assert override.read_text(encoding="utf-8") == '{"stale": true}\n'
    lone = tmp_path / "one.gguf"
    lone.write_bytes(b"m")
    script = f'''
set -euo pipefail
. "{ENV_SH}"
prepare_model_mount "{lone}" vulkan dry
printf '%s\\n' "${{A770B_SHARD_OVERRIDE}}"
'''
    done = _bash(tmp_path, script, A770B_MODELS=str(tmp_path / "models"))
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "0"
    assert override.read_text(encoding="utf-8") == '{"stale": true}\n'


def test_a_sibling_symlink_does_not_refuse_and_an_escaping_one_does(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    secret = tmp_path / "secret"
    secret.write_bytes(b"no")
    (models / "ok.gguf").write_bytes(b"ok")
    (models / "side").symlink_to(secret)
    monkeypatch.setenv("A770B_MODELS", str(models))
    assert resolve_name("ok.gguf") == str(models / "ok.gguf")
    link = models / "bad.gguf"
    link.symlink_to(secret)
    # Host lookup (doctor, Strata) can read the link. The container mount cannot.
    assert resolve_name("bad.gguf") == str(link)
    with pytest.raises(ResolveError, match=r"A770B_<PROFILE>_MODEL"):
        resolve_mount("bad.gguf", "vulkan")


_EXT4 = "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"


def test_an_absolute_path_is_not_refused_and_the_filesystem_root_is_not_mounted(tmp_path, monkeypatch):
    models = tmp_path / "models"
    outside = tmp_path / "outside"
    models.mkdir()
    outside.mkdir()
    weight = outside / "m.gguf"
    weight.write_bytes(b"m")
    (outside / "token").write_text("secret\n", encoding="utf-8")
    monkeypatch.setenv("A770B_MODELS", str(models))
    assert resolve_name(str(weight)) == str(weight)
    spec = resolve_mount(str(weight), "vulkan", mountinfo_text=_EXT4)
    assert spec["mount"] == str(weight)
    assert spec["mount"] != str(outside)
    assert spec["mount_target"] == "/models/m.gguf"
    assert spec["container"] == "/models/m.gguf"
    assert spec["volume"] == "ro,z"
    assert "binds" not in spec
    assert any("parent directory is not mounted" in note for note in spec["notes"])
    assert any(str(weight) in note for note in spec["notes"])
    root_file = resolve_mount("/m.gguf", "vulkan", mountinfo_text=_EXT4)
    assert root_file["mount"] == "/m.gguf"
    assert root_file["container"] == "/models/m.gguf"
    with pytest.raises(ResolveError, match="filesystem root"):
        resolve_mount("/", "vulkan")
    assert resolve_name("/m.gguf") == "/m.gguf"


def test_nfs_and_cifs_omit_the_selinux_suffix():
    text = "\n".join([
        "1 0 8:1 / / rw - ext4 /dev/sda1 rw",
        "2 1 0:2 / /mnt/data rw - nfs 10.0.0.1:/export rw",
        "3 1 0:3 / /mnt/share rw - cifs //server/share rw",
        "4 1 0:4 / /mnt/nfs4 rw - nfs4 server:/export rw",
        "5 1 0:5 / /mnt/my\\040models rw - nfs server:/export rw",
        "6 1 0:6 / /mnt/smb rw - smb3 //server/share rw",
        "7 1 0:7 / /mnt/p9 rw - 9p trans=virtio rw",
        "8 1 0:8 / /mnt/ssh rw - fuse.sshfs user@host: rw",
        "9 1 0:9 / /data rw - ext4 /dev/sdb1 rw",
        "10 1 0:10 / /data/share rw - nfs server:/export rw",
    ])
    # Built from parts: a tracked file may not contain a home-directory prefix.
    assert model_resolve.volume_opts("/home" + "/models", text) == "ro,z"
    assert model_resolve.volume_opts("/mnt/data/models", text) == "ro"
    assert model_resolve.volume_opts("/mnt/share/models", text) == "ro"
    assert model_resolve.volume_opts("/mnt/nfs4/models", text) == "ro"
    assert model_resolve.fstype_of("/mnt/my models/file", text) == "nfs"
    assert model_resolve.volume_opts("/mnt/my models/file", text) == "ro"
    assert model_resolve.volume_opts("/mnt/smb/file", text) == "ro"
    assert model_resolve.volume_opts("/mnt/p9/file", text) == "ro"
    assert model_resolve.volume_opts("/mnt/ssh/file", text) == "ro"
    # /data itself is ext4, and /data/share is nfs mounted inside it.
    assert model_resolve.volume_opts("/data", text) == "ro"
    assert model_resolve.volume_opts("/data/share/models", text) == "ro"
    assert model_resolve.volume_opts("/data/plain", text) == "ro,z"


def test_slashed_llama_uses_the_basename_and_a_bare_nested_name_keeps_the_relative_path(tmp_path, monkeypatch):
    models = tmp_path / "models"
    nested = models / "Qwen" / "Qwen3-32B"
    nested.mkdir(parents=True)
    (models / "downloads").mkdir()
    (models / "downloads" / "spare.gguf").write_bytes(b"s")
    monkeypatch.setenv("A770B_MODELS", str(models))
    vllm = resolve_mount("Qwen/Qwen3-32B", "vllm")
    llama = resolve_mount("Qwen/Qwen3-32B", "vulkan")
    assert vllm["mount"] == str(models)
    assert vllm["container"] == "/models/Qwen/Qwen3-32B"
    assert llama["mount"] == str(models)
    assert llama["container"] == "/models/Qwen3-32B"
    bare = resolve_mount("spare.gguf", "vulkan")
    assert bare["mount"] == str(models)
    assert bare["container"] == "/models/downloads/spare.gguf"


def test_sglang_mounts_the_model_unless_a_symlink_stays_inside_the_directory(tmp_path, monkeypatch):
    models = tmp_path / "models"
    repo = models / "repo"
    repo.mkdir(parents=True)
    (repo / "config.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("A770B_MODELS", str(models))
    tight = resolve_mount("repo", "sglang")
    assert tight["mount"] == str(repo)
    assert tight["container"] == "/models/repo"
    assert "sglang_at" not in tight
    blobs = models / "blobs"
    blobs.mkdir()
    (blobs / "w").write_bytes(b"w")
    (repo / "w").symlink_to("../blobs/w")
    wide = resolve_mount("repo", "sglang")
    assert wide["mount"] == str(models)
    assert wide["sglang_at"] == "/models:ro"
    assert wide["container"] == "/models/repo"


def test_a_directory_symlink_outside_the_root_is_not_searched(tmp_path, monkeypatch):
    models = tmp_path / "models"
    outside = tmp_path / "outside"
    models.mkdir()
    outside.mkdir()
    (outside / "secret.gguf").write_bytes(b"secret")
    (models / "linkdir").symlink_to(outside)
    monkeypatch.setenv("A770B_MODELS", str(models))
    assert resolve_name("secret.gguf") == str(models / "secret.gguf")
    assert all("secret.gguf" not in path for path in model_resolve.scan_tree(str(models)))


def test_working_list_presence_requires_every_directory(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    assert model_resolve.working_dirs_present(str(models)) is True
    assert model_resolve.working_dirs_present(f"{models}:{tmp_path / 'missing'}") is False
    assert model_resolve.working_dirs_present("") is False
    store = tmp_path / "store"
    store.mkdir()
    (store / "kept.gguf").write_bytes(b"k")
    found = model_resolve.scan_configured(f"{models}:{tmp_path / 'missing'}", str(store))
    assert found == [str(store / "kept.gguf")]


def test_a_name_with_a_tab_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("A770B_MODELS", str(tmp_path))
    with pytest.raises(ResolveError, match="tab or newline"):
        resolve_name("bad\tname.gguf")


def test_shell_resolver_matches_python_and_prepares_a_path_with_a_space(tmp_path):
    models = tmp_path / "my models"
    nested = models / "sub"
    nested.mkdir(parents=True)
    (nested / "my file.gguf").write_bytes(b"gguf")
    script = f'''
set -euo pipefail
. "{ENV_SH}"
py=$(python3 "{ROOT / "harness" / "model_resolve.py"}" path --name "my file.gguf")
sh=$(a770b_model_path "my file.gguf")
[ "$py" = "$sh" ]
prepare_model_mount "my file.gguf" vulkan
printf '%s\\n' "$A770B_RESOLVED_MODEL"
printf '%s\\n' "$A770B_MODEL_MOUNT_DIR"
printf '%s\\n' "$A770B_MODEL_IN_CONTAINER"
printf '%s\\n' "$A770B_MODEL_VOLUME_OPTS"
[ -z "${{A770B_SGLANG_MODEL_DIR:-}}" ]
'''
    done = _bash(tmp_path, script, A770B_MODELS=str(models))
    assert done.returncode == 0, done.stderr
    resolved, mount, container, volume = done.stdout.splitlines()
    assert resolved == str(nested / "my file.gguf")
    assert mount == str(models)
    assert container == "/models/sub/my file.gguf"
    text = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    assert volume == model_resolve.volume_opts(mount, text)


def test_prepare_refuses_the_absolute_path_a_model_lookup_returns(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    secret = tmp_path / "secret"
    secret.write_bytes(b"no")
    (models / "bad.gguf").symlink_to(secret)
    script = f'''
set -euo pipefail
. "{ENV_SH}"
got=$(a770b_model_path "bad.gguf")
[ "$got" = "$A770B_MODELS/bad.gguf" ]
prepare_model_mount "$got" vulkan && exit 1
exit 0
'''
    done = _bash(tmp_path, script, A770B_MODELS=str(models))
    assert done.returncode == 0, done.stderr
    assert "link target" in done.stderr
    assert str(secret) in done.stderr
    assert "A770B_<PROFILE>_MODEL" not in done.stderr
    assert "outside" in done.stderr


def test_prepare_mounts_a_home_file_and_not_its_parent(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    script = f'''
set -euo pipefail
. "{ENV_SH}"
weight="$HOME/model.gguf"
printf 'm' > "$weight"
printf 'token' > "$HOME/token"
prepare_model_mount "$weight" vulkan
printf '%s\\n' "$A770B_MODEL_MOUNT_DIR"
printf '%s\\n' "$A770B_MODEL_MOUNT_TARGET"
printf '%s\\n' "$A770B_MODEL_VOLUME_OPTS"
[ ! -f "$A770B_DATA/logs/compose-shards.override.json" ]
'''
    done = _bash(tmp_path, script, A770B_MODELS=str(models))
    assert done.returncode == 0, done.stderr
    mount, target, volume = done.stdout.splitlines()
    home = tmp_path / "home"
    weight = home / "model.gguf"
    assert mount == str(weight)
    assert mount != str(home)
    assert target == "/models/model.gguf"
    text = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    assert volume == model_resolve.volume_opts(str(weight), text)
    assert "parent directory is not mounted" in done.stderr


def test_prepare_writes_a_shard_override_and_not_the_parent(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    script = f'''
set -euo pipefail
. "{ENV_SH}"
first="$HOME/weights-00001-of-00002.gguf"
second="$HOME/weights-00002-of-00002.gguf"
printf '1' > "$first"
printf '2' > "$second"
printf 'token' > "$HOME/token"
prepare_model_mount "$first" vulkan
printf '%s\\n' "$A770B_MODEL_MOUNT_DIR"
printf '%s\\n' "$A770B_MODEL_MOUNT_TARGET"
'''
    done = _bash(tmp_path, script, A770B_MODELS=str(models))
    assert done.returncode == 0, done.stderr
    mount, target = done.stdout.splitlines()
    home = tmp_path / "home"
    first = home / "weights-00001-of-00002.gguf"
    second = home / "weights-00002-of-00002.gguf"
    assert mount == str(first)
    assert target == "/models/" + first.name
    override = json.loads((tmp_path / "data" / "logs" / "compose-shards.override.json").read_text(encoding="utf-8"))
    volumes = override["services"]["llama"]["volumes"]
    entry = {
        "type": "bind",
        "source": str(second),
        "target": "/models/" + second.name,
        "read_only": True,
    }
    if model_resolve.volume_opts(str(second), Path("/proc/self/mountinfo").read_text(encoding="utf-8")).endswith("z"):
        entry["bind"] = {"selinux": "z"}
    assert volumes == [entry]


def test_an_explicit_home_directory_is_not_relabelled(tmp_path, monkeypatch):
    models = tmp_path / "models"
    home = tmp_path / "home"
    models.mkdir()
    home.mkdir()
    monkeypatch.setenv("A770B_MODELS", str(models))
    monkeypatch.setenv("HOME", str(home))
    spec = resolve_mount(str(home), "vulkan", mountinfo_text=_EXT4)
    assert spec["mount"] == str(home)
    assert spec["volume"] == "ro"
    assert any("home directory" in note and "without z" in note for note in spec["notes"])
    parent = tmp_path
    monkeypatch.setenv("HOME", str(home))
    wider = resolve_mount(str(parent), "vulkan", mountinfo_text=_EXT4)
    assert wider["volume"] == "ro"
    assert any("contains the home directory" in note for note in wider["notes"])


def test_an_explicit_directory_with_a_nested_mount_is_not_relabelled(tmp_path, monkeypatch):
    models = tmp_path / "models"
    explicit = tmp_path / "explicit"
    nested = explicit / "nested"
    models.mkdir()
    nested.mkdir(parents=True)
    monkeypatch.setenv("A770B_MODELS", str(models))
    monkeypatch.setenv("HOME", str(tmp_path / "somewhere-else"))
    real = os.path.realpath(explicit)
    text = _EXT4 + f"11 1 8:3 / {real}/nested rw - ext4 /dev/sdc1 rw\n"
    spec = resolve_mount(str(explicit), "vllm", mountinfo_text=text)
    assert spec["mount"] == str(explicit)
    assert spec["volume"] == "ro"
    assert any("mounted inside" in note and "without z" in note for note in spec["notes"])


def test_a_leaked_mountinfo_path_does_not_change_the_volume(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    (models / "m.gguf").write_bytes(b"m")
    real_text = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    real_volume = model_resolve.volume_opts(str(models), real_text)
    mounted = os.path.realpath(models)
    if real_volume == "ro,z":
            fake = (
            "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
            f"2 1 0:2 / {mounted} rw - nfs server:/export rw\n"
        )
    else:
        fake = _EXT4
    assert model_resolve.volume_opts(str(models), fake) != real_volume
    (tmp_path / "table").write_text(fake, encoding="utf-8")
    script = f'''
set -euo pipefail
. "{ENV_SH}"
prepare_model_mount "m.gguf" vulkan
printf '%s\\n' "$A770B_MODEL_VOLUME_OPTS"
'''
    done = _bash(tmp_path, script, A770B_MODELS=str(models), A770B_MOUNTINFO=str(tmp_path / "table"))
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == real_volume


def test_shell_refuses_an_escaping_symlink_on_a_dry_lookup(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    secret = tmp_path / "secret"
    secret.write_bytes(b"no")
    (models / "bad.gguf").symlink_to(secret)
    script = f'''
set -euo pipefail
. "{ENV_SH}"
got=$(a770b_model_path "bad.gguf")
[ "$got" = "$A770B_MODELS/bad.gguf" ]
prepare_model_mount "bad.gguf" vulkan && exit 1
exit 0
'''
    done = _bash(tmp_path, script, A770B_MODELS=str(models))
    assert done.returncode == 0, done.stderr
    assert "A770B_<PROFILE>_MODEL" in done.stderr


def test_plan_uses_the_nested_container_path(tmp_path):
    sys.path.insert(0, str(ROOT / "tests"))
    from test_serve_compose import _argv_lines, _env, _fake_runtime, _run

    bin_, _log = _fake_runtime(tmp_path)
    env = _env(tmp_path, bin_, A770B_SERVED_BACKEND="vulkan")
    nested = Path(env["A770B_MODELS"]) / "nested"
    nested.mkdir()
    (nested / "file.gguf").write_bytes(b"gguf")
    done = _run(env, "plan", "file.gguf", "8192")
    assert done.returncode == 0, done.stderr
    assert "/models/nested/file.gguf" in _argv_lines(done.stdout)


def test_qualify_finds_a_nested_file_and_still_rejects_a_symlink(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "harness"))
    import qualify_lib

    data = tmp_path / "data"
    models = tmp_path / "models"
    nested = models / "sub"
    data.mkdir()
    nested.mkdir(parents=True)
    (nested / "w.gguf").write_bytes(b"abc")
    monkeypatch.setenv("A770B_DATA", str(data))
    monkeypatch.setenv("A770B_MODELS", str(models))
    job = tmp_path / "job"
    (job / "evidence").mkdir(parents=True)
    plan = {"gguf": True, "model": "w.gguf", "window": 1}
    (job / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    report = qualify_lib.preflight(str(job))
    assert report["weights"] == "w.gguf"

    link = models / "link.gguf"
    link.symlink_to(nested / "w.gguf")
    plan["model"] = "link.gguf"
    (job / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(qualify_lib.QualifyError, match="regular file"):
        qualify_lib.preflight(str(job))

    secret = tmp_path / "secret"
    secret.write_bytes(b"no")
    (models / "bad.gguf").symlink_to(secret)
    plan["model"] = "bad.gguf"
    (job / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(qualify_lib.QualifyError, match=r"A770B_<PROFILE>_MODEL"):
        qualify_lib.preflight(str(job))


def test_compose_envelopes_share_one_mount_and_sglang_keeps_its_target():
    line = "${A770B_MODEL_MOUNT_DIR:-${A770B_MODELS}}:${A770B_MODEL_MOUNT_TARGET:-/models}:${A770B_MODEL_VOLUME_OPTS:-ro,z}"
    for name in ("a770-vulkan.yaml", "a770-sycl.yaml", "vllm.yaml"):
        text = (ROOT / "compose" / name).read_text(encoding="utf-8")
        assert line in text
        assert "${A770B_MODELS}:/models:ro,z" not in text
    sglang = (ROOT / "compose" / "b70-sglang.yaml").read_text(encoding="utf-8")
    assert (
        "${A770B_MODEL_MOUNT_DIR:-${A770B_SGLANG_MODEL_DIR}}:"
        "${A770B_SGLANG_MOUNT_SPEC:-/models/${A770B_SGLANG_MODEL_NAME}:ro}"
    ) in sglang
    assert "/models/${A770B_SGLANG_MODEL_NAME}:ro" in sglang
    text = (ROOT / "harness" / "qualify.sh").read_text(encoding="utf-8")
    assert 'model_resolve.py" path --name' in text
    assert "A770B_MODELS/$" not in text
    local = (ROOT / "skills" / "local-build" / "scripts" / "local-build.sh").read_text(encoding="utf-8")
    assert "A770B_MODEL_STORE" in local


def test_a_symlinked_ancestor_is_not_an_escape(tmp_path, monkeypatch):
    real = tmp_path / "real"
    link = tmp_path / "link"
    models = real / "LLM" / "tested"
    models.mkdir(parents=True)
    (models / "a.gguf").write_bytes(b"a")
    link.symlink_to(real, target_is_directory=True)
    root = link / "LLM" / "tested"
    monkeypatch.setenv("A770B_MODELS", str(root))
    assert resolve_name("a.gguf") == str(root / "a.gguf")
    assert resolve_name("missing.gguf") == str(root / "missing.gguf")
    spec = resolve_mount("a.gguf", "vulkan")
    assert spec["mount"] == str(root)
    assert spec["volume"]
    outside = tmp_path / "secret"
    outside.write_bytes(b"no")
    (root / "bad.gguf").symlink_to(outside)
    with pytest.raises(ResolveError, match=r"A770B_<PROFILE>_MODEL"):
        resolve_mount("bad.gguf", "vulkan")


def test_exact_hit_does_not_read_a_later_directory(tmp_path, monkeypatch):
    first = tmp_path / "first"
    store = tmp_path / "store"
    first.mkdir()
    store.mkdir()
    (first / "a.gguf").write_bytes(b"a")
    (store / "later.gguf").write_bytes(b"b")
    store.chmod(0)
    touched: list[str] = []
    real_scandir = os.scandir

    def spy(path, *args, **kwargs):
        text = os.path.abspath(path)
        if text == str(store) or text.startswith(str(store) + os.sep):
            touched.append(text)
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", spy)
    monkeypatch.setenv("A770B_MODELS", str(first))
    monkeypatch.setenv("A770B_MODEL_STORE", str(store))
    try:
        assert resolve_name("a.gguf") == str(first / "a.gguf")
    finally:
        store.chmod(0o755)
    assert touched == []


def test_a_nested_hit_does_not_scan_a_later_directory(tmp_path, monkeypatch):
    first = tmp_path / "first" / "sub"
    store = tmp_path / "store"
    first.mkdir(parents=True)
    store.mkdir()
    (first / "a.gguf").write_bytes(b"a")
    (store / "a.gguf").write_bytes(b"b")
    scanned: list[str] = []
    real_scandir = os.scandir

    def spy(path, *args, **kwargs):
        scanned.append(os.path.abspath(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", spy)
    monkeypatch.setenv("A770B_MODELS", str(tmp_path / "first"))
    monkeypatch.setenv("A770B_MODEL_STORE", str(store))
    assert resolve_name("a.gguf") == str(first / "a.gguf")
    assert str(store) not in scanned
    assert scanned


def test_a_symlink_into_another_configured_directory_uses_that_copy(tmp_path, monkeypatch):
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    target = second / "x.gguf"
    target.write_bytes(b"x")
    (first / "x.gguf").symlink_to(target)
    monkeypatch.setenv("A770B_MODELS", f"{first}:{second}")
    assert resolve_name("x.gguf") == str(target)
    spec = resolve_mount("x.gguf", "vulkan")
    assert spec["mount"] == str(second)
    assert spec["resolved"] == str(target)


def test_a_list_mounts_only_the_directory_that_holds_the_file(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    weight = second / "m.gguf"
    weight.write_bytes(b"m")
    monkeypatch.setenv("A770B_MODELS", f"{first}:{second}")
    spec = resolve_mount("m.gguf", "vulkan")
    assert spec["mount"] == str(second)
    assert spec["resolved"] == str(weight)
    assert ":" not in str(spec["mount"])


def test_an_explicit_directory_is_mounted_itself(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    checkpoint = tmp_path / "checkpoint"
    checkpoint.mkdir()
    (checkpoint / "config.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("A770B_MODELS", str(models))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    spec = resolve_mount(str(checkpoint), "vllm", mountinfo_text=_EXT4)
    assert spec["mount"] == str(checkpoint)
    assert spec["volume"] == "ro,z"
    assert spec["mount"] != str(tmp_path)
    assert any(f"mounted {checkpoint}." == note for note in spec["notes"])


def test_a_split_gguf_outside_the_lists_mounts_each_shard_file(tmp_path, monkeypatch):
    models = tmp_path / "models"
    home = tmp_path / "home"
    models.mkdir()
    home.mkdir()
    first = home / "weights-00001-of-00002.gguf"
    second = home / "weights-00002-of-00002.gguf"
    (home / "token").write_text("secret\n", encoding="utf-8")
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    monkeypatch.setenv("A770B_MODELS", str(models))
    spec = resolve_mount(str(first), "vulkan", mountinfo_text=_EXT4)
    assert spec["mount"] == str(first)
    assert spec["mount"] != str(home)
    assert spec["volume"] == "ro,z"
    assert spec["container"] == "/models/" + first.name
    assert spec["binds"] == [
        {"source": str(second), "target": "/models/" + second.name, "volume": "ro,z"}
    ]
    assert all(str(home) != row["source"] for row in spec["binds"])
    assert any("parent directory is not mounted" in note for note in spec["notes"])
    assert any(str(second) in note for note in spec["notes"])


def test_a_malformed_sha256_does_not_fail_the_lookup(tmp_path, monkeypatch, capsys):
    models = tmp_path / "models"
    models.mkdir()
    (models / "a.gguf").write_bytes(b"a")
    monkeypatch.setenv("A770B_MODELS", str(models))
    monkeypatch.setenv("A770B_MODEL_SHA256", "not-a-digest")
    assert resolve_name("a.gguf") == str(models / "a.gguf")
    err = capsys.readouterr().err
    assert "A770B_MODEL_SHA256" in err
    assert "unset it or correct it" in err
    done = subprocess.run(
        [sys.executable, str(ROOT / "harness" / "model_resolve.py"), "path", "--name", "a.gguf", "--sha256", "zz"],
        capture_output=True,
        text=True,
        env={**os.environ, "A770B_MODELS": str(models), "A770B_MODEL_SHA256": ""},
        cwd=tmp_path,
        check=False,
    )
    assert done.returncode == 2
    assert "sha256" in done.stderr


def test_a_name_that_leaves_the_directory_lexically_is_refused(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setenv("A770B_MODELS", str(models))
    with pytest.raises(ResolveError, match="leaves"):
        resolve_name("../secret.gguf")


def test_path_place_names_working_storage_and_outside(tmp_path):
    models = tmp_path / "models"
    store = tmp_path / "store"
    outside = tmp_path / "outside"
    for path in (models, store, outside):
        path.mkdir()
    working = models / "weights.gguf"
    stored = store / "weights.gguf"
    other = outside / "weights.gguf"
    for path in (working, stored, other):
        path.write_bytes(b"weights")
    assert model_resolve.path_place(str(working), str(models), str(store)) == "working"
    assert model_resolve.path_place(str(stored), str(models), str(store)) == "store"
    assert model_resolve.path_place(str(other), str(models), str(store)) == "outside"
    # A repeated real path stays the earlier kind.
    assert model_resolve.path_place(str(working), f"{models}:{models}", str(models)) == "working"


def test_strata_directories_scan_as_single_model_dirs_without_leaking_inner_gguf(tmp_path, monkeypatch):
    models = tmp_path / "models"
    raw = models / "Foo-Raw"
    (raw / "tokenizer").mkdir(parents=True)
    (raw / "Foo-Balanced.strata").write_bytes(b"strata")
    (raw / "Foo-PLE-Q4.gguf").write_bytes(b"ple")
    (raw / "tokenizer" / "tokenizer.json").write_text("{}\n", encoding="utf-8")

    prepared = models / "Foo-Prepared"
    (prepared / "pack").mkdir(parents=True)
    (prepared / "Foo-main.gguf").write_bytes(b"main")
    (prepared / "pack" / "native_experts.txt").write_text("0\n", encoding="utf-8")
    (prepared / "profile.bin").write_bytes(b"prof")

    hf = models / "Foo-HF"
    hf.mkdir()
    (hf / "config.json").write_text("{}\n", encoding="utf-8")
    (hf / "model.safetensors").write_bytes(b"weights")

    # An escaping pack symlink must not mark a directory as a prepared Strata model dir.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "native_experts.txt").write_text("0\n", encoding="utf-8")
    outside_strata = outside / "outside.strata"
    outside_strata.write_bytes(b"strata")
    escaped = models / "Foo-Escaped"
    escaped.mkdir()
    (escaped / "pack").symlink_to(outside)

    # Escaping or dangling .strata symlinks inside a directory must not mark it as a model dir.
    strata_link = models / "Foo-Strata-Link"
    strata_link.mkdir()
    (strata_link / "fake.strata").symlink_to(outside_strata)
    (strata_link / "dangling.strata").symlink_to(outside / "missing.strata")

    monkeypatch.setenv("A770B_MODELS", str(models))
    expected = [str(hf), str(prepared), str(raw)]
    assert model_resolve.scan_tree(str(models)) == expected
    token = model_resolve.push_listing_index(str(models), "")
    try:
        assert model_resolve.scan_configured(str(models), "") == expected
    finally:
        model_resolve.pop_listing_index(token)
    assert resolve_name("Foo-Prepared") == str(prepared)
    assert resolve_name("Foo-Raw") == str(raw)
