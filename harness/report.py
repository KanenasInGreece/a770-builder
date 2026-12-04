#!/usr/bin/env python3
"""`local-build.sh report`: what this host can run now.

Standard input is the tab-separated records of local-build.sh's report_records, so the profiles, engines and
envelope values are the ones serve would use. This file only judges them: it reads local files and asks the
local container runtime `image inspect`. It starts, writes, pulls and downloads nothing, takes no lock, and
prints no key or token. It does not repeat what only a start can show (the image trust scan, the compose plugin,
the budget gate, the card's free VRAM).
"""

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

HARNESS = Path(__file__).resolve().parent
sys.path.insert(0, str(HARNESS))

import engine_state  # noqa: E402

ENGINES = (("llama.cpp", "vulkan"), ("llama.cpp", "sycl"), ("vllm", "vllm"), ("sglang", "sglang"),
           ("strata", "strata"))
IMAGE_VAR = {"vulkan": "A770B_LLAMA_IMAGE", "sycl": "A770B_LLAMA_IMAGE", "vllm": "A770B_VLLM_IMAGE",
             "sglang": "A770B_SGLANG_IMAGE"}
# The values serve_compose.sh needs before it starts each backend.
COMMON_VALUES = ("A770B_DRM_CARD", "A770B_DRM_RENDER", "A770B_RENDER_GID", "A770B_VIDEO_GID")
SGLANG_BINDS = tuple("A770B_SGLANG_" + name for name in (
    "PACK", "PLUGIN", "NVTIER", "MOE_PY", "MOE_SO", "QSA_SO", "HC", "N107QSA", "QSA_BASE", "QSA_OVERLAY", "TCACHE"))
BACKEND_VALUES = {"vulkan": (), "sycl": (), "vllm": ("A770B_BY_PATH_DIR",),
                  "sglang": ("A770B_SGLANG_CARD_NODE", "A770B_SGLANG_RENDER_NODE") + SGLANG_BINDS}
SHARD_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$")
# Arguments of a prepared Strata config that name weights on disk.
STRATA_ASSET_FLAGS = ("--native", "--model", "--pack", "--ple-gguf", "--draft-model")
SCAN_DEPTH = 4


def read_records(stream):
    host = {"settings": {}, "profiles": [], "envelopes": {}, "env_values": {}, "note": ""}
    for line in stream:
        kind, *rest = line.rstrip("\n").split("\t")
        if kind == "setting" and len(rest) == 2:
            host["settings"][rest[0]] = rest[1]
        elif kind == "note" and rest:
            host["note"] = rest[0]
        elif kind == "env_value" and len(rest) == 2:
            host["env_values"][rest[0]] = rest[1]
        elif kind == "profile" and len(rest) in (5, 6):
            if len(rest) == 5:
                rest.append("")
            host["profiles"].append(
                dict(zip(("name", "engine", "backend", "model", "image", "recipe"), rest))
            )
        elif kind == "envelope" and len(rest) == 3:
            host["envelopes"][rest[0]] = {"compose": rest[1], "env_file": rest[2], "values": {}}
        elif kind == "value" and len(rest) == 3 and rest[0] in host["envelopes"]:
            host["envelopes"][rest[0]]["values"][rest[1]] = rest[2]
    return host


def _number(text):
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


NOT_LOCAL = "so images were not listed"


def _remote_podman():
    """Why podman may talk to another machine, or "". What cannot be read counts as remote."""
    if os.environ.get("CONTAINER_CONNECTION"):
        return f"CONTAINER_CONNECTION names a podman connection, {NOT_LOCAL}"
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "containers"
    unsure = f"the podman configuration could select a remote connection, {NOT_LOCAL}"
    connections = Path(os.environ.get("PODMAN_CONNECTIONS_CONF") or config / "podman-connections.json")
    if connections.is_file():
        try:
            table = json.loads(connections.read_text(encoding="utf-8")).get("Connection") or {}
            name = table.get("Default")
            if name and not str(table["Connections"][name]["URI"]).startswith("unix://"):
                return unsure
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return unsure
    files = [Path("/usr/share/containers/containers.conf"), Path("/etc/containers/containers.conf"),
             config / "containers.conf"]
    for base in files[:]:
        files += sorted(Path(f"{base}.d").glob("*.conf"))
    files += [Path(os.environ[n]) for n in ("CONTAINERS_CONF", "CONTAINERS_CONF_OVERRIDE") if os.environ.get(n)]
    for path in files:
        if not path.is_file():
            continue
        try:
            engine = tomllib.loads(path.read_text(encoding="utf-8")).get("engine") or {}
            active = engine.get("active_service")
            if engine.get("remote") or (
                    active and not str(engine["service_destinations"][active]["uri"]).startswith("unix://")):
                return unsure
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return unsure
    return ""


def _remote_runtime(docker):
    """Why the container runtime's endpoint is not local, or "". Asking a remote daemon would be a network call."""
    for name in ("DOCKER_HOST", "CONTAINER_HOST"):
        value = os.environ.get(name, "")
        if value and not value.startswith("unix://"):
            return f"{name} is not a local socket, {NOT_LOCAL}"
    if "podman" in os.path.basename(os.path.realpath(shutil.which(docker) or docker)) or "podman" in docker:
        return _remote_podman()
    context = os.environ.get("DOCKER_CONTEXT", "")
    if not context and (os.environ.get("DOCKER_HOST") or os.environ.get("CONTAINER_HOST")):
        return ""
    config = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
    if not context:
        try:
            context = json.loads((config / "config.json").read_text(encoding="utf-8")).get("currentContext") or ""
        except (OSError, ValueError, AttributeError):
            context = ""
    if context in ("", "default"):
        return ""
    meta = config / "contexts" / "meta" / hashlib.sha256(context.encode()).hexdigest() / "meta.json"
    try:
        endpoint = json.loads(meta.read_text(encoding="utf-8"))["Endpoints"]["docker"]["Host"]
    except (OSError, ValueError, KeyError, TypeError):
        endpoint = ""
    if str(endpoint).startswith("unix://"):
        return ""
    return f"the selected docker context is not a local socket, {NOT_LOCAL}"


class Images:
    """Local image presence, one `image inspect` per name."""

    def __init__(self, docker):
        self.docker = docker
        self.seen = {}

    def _old_trust(self, text):
        return subprocess.run(["bash", "-c", '. "$1"; old_trust_image "$2"', "bash",
                               str(HARNESS / "serve_envelope.sh"), text], check=False).returncode == 0

    @staticmethod
    def _refused(name):
        return f"image {name} still trusts a compromised root certificate; serve refuses it"

    def refused_name(self, name):
        """The name alone is refused, with no question to the runtime."""
        return self._refused(name) if name and self._old_trust(name) else ""

    def _look(self, name):
        refused = self._refused(name)
        if self._old_trust(name):
            return refused
        if name.startswith("-"):
            return f"image name {name} is not usable"
        got = subprocess.run([self.docker, "image", "inspect", "-f", "{{.Id}} {{range .RepoDigests}}{{.}} {{end}}",
                              name], capture_output=True, text=True, errors="replace",
                             stdin=subprocess.DEVNULL, check=False)
        if got.returncode != 0:
            if "no such" in got.stderr.lower():
                return f"image {name} is not present locally"
            return f"{self.docker} could not list images (daemon down, or no permission)"
        if not got.stdout.startswith("sha256:"):
            return f"image {name} did not resolve to an image id"
        return refused if self._old_trust(got.stdout) else ""

    def problem(self, name):
        if name not in self.seen:
            self.seen[name] = self._look(name)
        return self.seen[name]


def common_problems(settings):
    found = []
    if not settings.get("A770B_CARD"):
        found.append("A770B_CARD is not set")
    if _number(settings.get("A770B_VRAM_CAP_GIB", "")) is None:
        found.append("A770B_VRAM_CAP_GIB is not set to a positive number")
    if not settings.get("A770B_GPU_MATCH"):
        found.append("A770B_GPU_MATCH is not set")
    if settings.get("A770B_ALLOW_NO_NVTOP") != "1" and not shutil.which("nvtop"):
        found.append("nvtop is not on PATH")
    return found


def _cap_problem(settings):
    cap = _number(settings.get("A770B_VRAM_CAP_GIB", ""))
    total = _number(settings.get("A770B_CARD_VRAM_TOTAL", ""))
    if total is None:
        return ["the card's total VRAM is unknown (A770B_CARD_VRAM_TOTAL)"]
    return ["A770B_VRAM_CAP_GIB is larger than the card's VRAM"] if cap is not None and cap > total else []


def container_problems(backend, host, runtime):
    """Everything but the image that stops this backend's container from starting here."""
    settings = host["settings"]
    envelope = host["envelopes"].get(backend, {"compose": "", "env_file": "", "values": {}})
    values = envelope["values"]
    found = list(runtime)
    if not Path(envelope["compose"]).is_file():
        found.append(f"compose file {envelope['compose']} is missing")
    needed = COMMON_VALUES + BACKEND_VALUES[backend]
    unset = [name for name in needed if not values.get(name)]
    if unset:
        found.append(f"not set in {envelope['env_file']} or the environment: {', '.join(unset)}")
    paths = ("A770B_DRM_CARD", "A770B_DRM_RENDER")
    if backend == "vllm":
        paths += ("A770B_BY_PATH_DIR",)
        found += _cap_problem(settings)
    if backend == "sglang":
        # TCACHE is a writable cache the runtime creates, so it only has to be named.
        paths += tuple(name for name in SGLANG_BINDS if name != "A770B_SGLANG_TCACHE")
        found += _cap_problem(settings)
        if values.get("EXL3_NVTIER_NO_VICTIM") == "1" or os.environ.get("NOVICT") == "1":
            found.append("NOVICT=1 or EXL3_NVTIER_NO_VICTIM=1 is refused")
        for source, target in (("A770B_DRM_CARD", "A770B_SGLANG_CARD_NODE"),
                               ("A770B_DRM_RENDER", "A770B_SGLANG_RENDER_NODE")):
            if values.get(source) and values.get(target) and os.path.realpath(values[source]) != values[target]:
                found.append(f"{source} does not resolve to {target}")
    found += [f"{name} does not exist: {values[name]}" for name in paths
              if values.get(name) and not os.path.exists(values[name])]
    if backend == "vulkan" and not settings.get("A770B_VK_DEVICE_SELECT"):
        found.append("A770B_VK_DEVICE_SELECT is not set")
    return found


def strata_host_problems(settings):
    found = _cap_problem(settings)
    if settings.get("A770B_HOST") != "127.0.0.1":
        found.append("managed Strata needs A770B_HOST=127.0.0.1")
    if settings.get("A770B_PORT") in settings.get("A770B_FRAMEWORK_PORTS", "").split():
        found.append("A770B_PORT is one of A770B_FRAMEWORK_PORTS")
    return found


def strata_config(path):
    """(weight paths the prepared config names, why serve would refuse the config or "")."""
    import strata_managed

    assets = []
    try:
        doc = json.loads(Path(path).read_bytes())
        cwd = Path(str(doc.get("cwd", "")))
        args = strata_managed.split_joined_args(doc.get("args", []))
        for i, item in enumerate(args):
            flag, equal, inline = str(item).partition("=")
            value = inline if equal else str(args[i + 1]) if i + 1 < len(args) else ""
            if flag in STRATA_ASSET_FLAGS and value and not value.startswith("-"):
                assets.append(str(cwd / value))
        tokenizer = doc.get("tokenizer")
        used = [str(tokenizer)] if isinstance(tokenizer, str) and tokenizer else []
    except (OSError, ValueError, TypeError, AttributeError):
        return [], [], "the prepared Strata config could not be read as a JSON object"
    try:
        strata_managed.prepare_config(Path(path).resolve())
    except (OSError, ValueError) as exc:
        return assets, used, f"prepared config refused: {exc}"
    except Exception as exc:  # a malformed config must not end the report
        return assets, used, f"prepared config refused ({type(exc).__name__})"
    return assets, used, ""


def shards(path):
    """Every file of the split GGUF `path` belongs to, or just `path`."""
    match = SHARD_RE.search(path)
    if not match:
        return [path]
    stem, total = path[:match.start()], int(match.group(2))
    return [f"{stem}-{n:05d}-of-{total:05d}.gguf" for n in range(1, total + 1)]


def missing_weights(engine, model):
    """The paths a profile row needs and this host does not have."""
    if not model:
        return ["(the row names no model)"]
    path = Path(model)
    if engine in ("vllm", "sglang"):
        return [] if (path / "config.json").is_file() else [model]
    wanted = [model] if engine == "strata" else shards(model)
    return [p for p in wanted if not (os.path.isfile(p) and os.access(p, os.R_OK))]


def scan_weights(root):
    """Model files and model directories under A770B_MODELS, a split GGUF counted once."""
    found, visited = [], set()

    def walk(directory, depth):
        real = os.path.realpath(directory)
        if real in visited or depth > SCAN_DEPTH:
            return
        visited.add(real)
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                try:
                    names = os.listdir(entry.path)
                except OSError:
                    continue
                if (entry.name.endswith(".strata") or "config.json" in names
                        or any(n.endswith(".safetensors") for n in names)):
                    found.append(entry.path)
                else:
                    walk(entry.path, depth + 1)
            elif entry.is_file() and (entry.name.endswith(".strata.json") or entry.name.endswith(".gguf")):
                match = SHARD_RE.search(entry.name)
                if not match or int(match.group(1)) == 1:
                    found.append(entry.path)

    walk(root, 0)
    return found


def _is_used(candidate, used):
    real = os.path.realpath(candidate)
    return any(real == u or real.startswith(u + os.sep) or u.startswith(real + os.sep) for u in used)


def ignored_recipe_reason(row_recipe, notice):
    """Why a row recipe was not used, or "" when this notice is about something else.

    resolve_image says `note: row recipe <name> is catalog backend <a>, not served
    backend <b>` when the recipe belongs to another backend. Other notices stay out
    of this line.
    """
    if not row_recipe or not notice:
        return ""
    prefix = f"note: row recipe {row_recipe} is "
    for part in str(notice).split("; "):
        if part.startswith(prefix):
            return f"recipe {row_recipe} ignored: {part[len(prefix):]}"
    return ""


def build_report(host):
    settings = host["settings"]
    docker = settings.get("A770B_DOCKER") or "docker"
    runtime = []
    if not shutil.which(docker):
        runtime.append(f"{docker} is not on PATH")
    elif _remote_runtime(docker):
        runtime.append(_remote_runtime(docker))
    images = Images(docker)
    common = common_problems(settings)
    engines_file = settings.get("A770B_ENGINES_FILE") or (
        str(Path(settings["A770B_PROJECT"]) / "config" / "engines.json")
        if settings.get("A770B_PROJECT")
        else None
    )
    data_dir = settings.get("A770B_DATA", "")
    env_values = host.get("env_values")
    if env_values:
        explicit_env = {k: v for k, v in env_values.items() if v}
    else:
        explicit_env = {}
        for be, envelope in host["envelopes"].items():
            var = IMAGE_VAR.get(be, "")
            val = (envelope.get("values") or {}).get(var, "")
            if not var or not val:
                continue
            env_file = envelope.get("env_file", "")
            if env_file and Path(env_file).is_file():
                if val != engine_state.read_compose_env_var(env_file, var):
                    explicit_env[var] = val
            else:
                explicit_env[var] = val

    def image_problem(backend, row_image="", row_recipe="", engine=""):
        envelope = host["envelopes"].get(backend, {"env_file": "", "values": {}})
        values = dict(envelope["values"])
        try:
            resolved = engine_state.resolve_image(
                backend,
                data_dir=data_dir,
                compose_env_file=envelope["env_file"],
                engine=engine,
                row_recipe=row_recipe,
                row_vllm_image=row_image,
                env=explicit_env,
                engines_file=engines_file,
            )
        except engine_state.EngineStateError as exc:
            return [str(exc)], ""
        # env > lock > row > legacy decides the active backend's image without letting
        # a row image override an explicit environment setting.
        values[IMAGE_VAR[backend]] = resolved["image"]
        # serve's trust gate refuses a start when any of the three names a refused image, selected or not.
        found = [images.refused_name(values.get(var, "")) for var in dict.fromkeys(IMAGE_VAR.values())]
        found = [problem for problem in found if problem]
        name = values.get(IMAGE_VAR[backend], "")
        if not name:
            found.append(f"{IMAGE_VAR[backend]} is not set in {envelope['env_file']} or the environment")
        elif not runtime and not images.refused_name(name):
            problem = images.problem(name)
            found += [problem] if problem else []
        return found, resolved.get("notice") or ""

    container = {be: common + container_problems(be, host, runtime) for be in IMAGE_VAR}
    strata_common = common + strata_host_problems(settings)
    groups = {"runnable": [], "engine_unusable": [], "weights_missing": []}
    row_problems = {backend: [] for _, backend in ENGINES}
    used = set()

    for row in host["profiles"]:
        name, engine, model = row["name"], row["engine"], row["model"]
        backend = row["backend"] or "vulkan"
        notice = ""
        missing = missing_weights(engine, model)
        if model:
            used.update(os.path.realpath(p) for p in shards(model))
        if (engine, backend) not in ENGINES:
            reasons = ["the row's engine and backend are not ones this skill serves"]
        elif engine == "strata":
            reasons = list(strata_common)
            if not missing:
                assets, extra, refused = strata_config(model)
                used.update(os.path.realpath(p) for a in assets for p in shards(a))
                used.update(os.path.realpath(p) for p in extra)
                missing = [p for a in assets for p in shards(a) if not os.path.exists(p)]
                reasons += [refused] if refused else []
                row_problems["strata"].append(reasons)
        else:
            problems, notice = image_problem(
                backend, row["image"], row.get("recipe", ""), engine
            )
            reasons = container[backend] + problems
            row_problems[backend].append(reasons)
        entry = {"profile": name, "engine": engine, "backend": backend, "model": model}
        if (engine, backend) in ENGINES and engine != "strata":
            ignored = ignored_recipe_reason(row.get("recipe", ""), notice)
            if ignored:
                entry["recipe_ignored"] = ignored
        if missing:
            variable = f"A770B_{name.upper().replace('-', '_')}_MODEL"
            groups["weights_missing"].append(dict(entry, expected=missing, override=variable, engine_reasons=reasons))
        elif reasons:
            groups["engine_unusable"].append(dict(entry, reasons=reasons))
        else:
            groups["runnable"].append(entry)

    engines = []
    for engine, backend in ENGINES:
        rows = row_problems[backend]
        if backend == "strata":
            if not rows:
                reasons = strata_common + ["no prepared config of a Strata profile is present to check"]
            elif any(not r for r in rows):
                reasons = []
            else:
                reasons = list(dict.fromkeys(x for r in rows for x in r))
        else:
            problems, _notice = image_problem(backend)
            reasons = container[backend] + problems
            # A row may name its own image, which makes the engine usable without the default one.
            if reasons and any(not r for r in rows):
                reasons = []
        engines.append({"engine": engine, "backend": backend, "usable": not reasons, "reasons": reasons})

    models = settings.get("A770B_MODELS", "")
    present = os.path.isdir(models)
    return {
        "card": settings.get("A770B_CARD", ""),
        "mode": settings.get("A770B_CARD_MODE", ""),
        "card_vram_gib": settings.get("A770B_CARD_VRAM_TOTAL", ""),
        "vram_cap_gib": settings.get("A770B_VRAM_CAP_GIB", ""),
        "registry": settings.get("A770B_PROFILES_FILE", ""),
        "note": host["note"],
        "models_dir": models,
        "models_dir_present": present,
        "engines": engines,
        "profiles": groups,
        "unprofiled_weights": [p for p in scan_weights(models) if not _is_used(p, used)] if present else [],
    }


def _clean(text):
    """A file or image name must not drive the terminal."""
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))


def render_text(report):
    out = [f"card: {report['card'] or '(not set)'} · mode {report['mode']} · "
           f"VRAM {report['card_vram_gib'] or '?'} GiB · cap {report['vram_cap_gib'] or '(not set)'}",
           f"registry: {report['registry'] or '(none)'}",
           f"models: {report['models_dir']}" + ("" if report["models_dir_present"] else " (not a directory)")]
    if report["note"]:
        out.append(report["note"])
    out += ["", "engines"]
    for engine in report["engines"]:
        out.append(f"  {engine['engine']} ({engine['backend']}): {'usable' if engine['usable'] else 'not usable'}")
        out += [f"    - {reason}" for reason in engine["reasons"]]
    groups = report["profiles"]

    def rows(title, key):
        out.extend(["", f"{title} ({len(groups[key])})"])
        for row in groups[key]:
            out.append(f"  {row['profile']} · {row['engine'] or '?'} ({row['backend']})")
            if row.get("recipe_ignored"):
                out.append(f"    {row['recipe_ignored']}")
            yield row

    for row in rows("runnable now", "runnable"):
        out.append(f"    {row['model']}")
    if groups["engine_unusable"]:
        for row in rows("weights present, engine not usable here", "engine_unusable"):
            out.append(f"    {row['model']}")
            out += [f"    - {reason}" for reason in row["reasons"]]
    for row in rows("profiled, weights not present", "weights_missing"):
        out += [f"    expected: {path}" for path in row["expected"][:3]]
        if len(row["expected"]) > 3:
            out.append(f"    and {len(row['expected']) - 3} more")
        out.append(f"    (or name another path in {row['override']})")
    out += ["", f"weights with no profile row ({len(report['unprofiled_weights'])})"]
    out += [f"  {path}" for path in report["unprofiled_weights"]]
    out += ["", "A start checks more than this report does (image trust scan, compose plugin, memory budget): "
            "run doctor."]
    return "\n".join(_clean(line) for line in out)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="local-build.sh report",
        description="Show this host's target card and mode, which serving engines are usable here, and which "
                    "profiles can run now. Reads local files and local image listings only: it starts, writes and "
                    "downloads nothing and takes no lock.",
        epilog="Exit status: 0 when the report was printed, whatever it found; 2 on a bad argument or refused "
               "configuration.")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    report = build_report(read_records(sys.stdin))
    print(json.dumps(report, indent=2) if args.json else render_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
