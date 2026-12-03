#!/usr/bin/env python3
"""Build, pull, verify, and list local engine images for supported recipes.

Implements `local-build.sh engine list|build|update` for `llama-vulkan`, `llama-sycl`,
and stock `vllm`, enforcing digest-only pulls, pinned-base source builds, offline
version extraction, and `serve_compose.sh gate` CA trust checks before updating
`$A770B_DATA/engines.lock.json`.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

HARNESS = Path(__file__).resolve().parent
if str(HARNESS) not in sys.path:
    sys.path.insert(0, str(HARNESS))

import engine_state  # noqa: E402

SUPPORTED_BUILD_RECIPES = {"llama-vulkan", "llama-sycl", "vllm"}
BUILD_ID_RE = engine_state.BUILD_ID_RE
COMMIT_RE = engine_state.COMMIT_RE
SHA256_RE = engine_state.SHA256_RE
PINNED_REF_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
_SYNTAX_DIRECTIVE_RE = re.compile(r"^\s*#\s*syntax\s*=\s*(\S+)\s*$", re.IGNORECASE)
_GIT_SHORTHAND_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# protocol.allow=never blocks ssh, git, and ext helpers; https and file stay open.
GIT_SAFE_FLAGS = (
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=",
    "-c", "filter.lfs.smudge=",
    "-c", "filter.lfs.clean=",
    "-c", "filter.lfs.process=",
    "-c", "filter.lfs.required=false",
    "-c", "protocol.allow=never",
    "-c", "protocol.https.allow=always",
    "-c", "protocol.file.allow=always",
)

_LEGACY_ENV_FILES = {
    "llama-vulkan": "a770-vulkan.env",
    "llama-sycl": "a770-sycl.env",
    "vllm": "vllm.env",
    "vllm-exl3": "vllm.env",
    "sglang": "b70-sglang.env",
}

_MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
_REGISTRY_TIMEOUT_S = 20.0
_MAX_MANIFEST_BYTES = 16 * 1024 * 1024
_MAX_TOKEN_BYTES = 1024 * 1024
_EMSIG_GATE_MARKER = "still trusts the compromised emSign ECC Root CA - G3 root"

_MODERN_VER_RE = re.compile(
    r"^\s*version:\s*\S+\s*\(build\s+(\d+),\s*commit\s+([0-9a-fA-F]{7,40})\)\s*$",
    re.IGNORECASE,
)
_LEGACY_VER_RE = re.compile(
    r"^\s*version:\s*(\d+)\s*\(([0-9a-fA-F]{7,40})\)\s*$",
    re.IGNORECASE,
)
_DIGEST_LINE_RE = re.compile(r"^\s*Digest:\s*(sha256:[0-9a-fA-F]{64})\s*$")
_ARG_LINE_RE = re.compile(
    r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?\s*$",
    re.IGNORECASE,
)
_FROM_LINE_RE = re.compile(
    r"^(\s*FROM\s+)((?:--[A-Za-z0-9_-]+=\S+\s+)*)(\S+)(.*)$",
    re.IGNORECASE,
)
_FROM_TAIL_AS_RE = re.compile(r"^\s+AS\s+([A-Za-z0-9_.-]+)\s*$", re.IGNORECASE)
_COPY_HEADER_RE = re.compile(r"^(\s*COPY\s+)(.*)$", re.IGNORECASE)
_ENV_VAR_BRACED_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:-|-)([^}]*))?\}")
_ENV_VAR_BARE_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
_AUTH_PARAM_RE = re.compile(r'([A-Za-z0-9_]+)="([^"]*)"')


class EngineBuildError(Exception):
    """Raised when validation, digest resolution, build, or CA trust checks fail."""


@dataclass(frozen=True)
class BuildPlan:
    """Resolved execution plan printed prior to any network, Docker, or lock action."""

    subcommand: str
    recipe: str
    channel: str
    target: str
    action: str
    upstream_ref: str
    commit: str | None
    dockerfile: str | None
    requested_build_id: str | None
    fallback_tag: str | None
    estimated_size_gb: int | float | None
    local_tag_prefix: str
    lock_path: Path


def _project_root(
    project_root: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    environ = env if env is not None else os.environ
    if project_root is not None:
        return Path(project_root)
    return Path(environ.get("A770B_PROJECT") or engine_state.REPO_ROOT)


def _data_dir(
    data_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    environ = env if env is not None else os.environ
    if data_dir is not None:
        return Path(data_dir)
    raw = environ.get("A770B_DATA")
    if raw:
        return Path(raw)
    return Path.home() / "local-ai"


def _resolve_executable(cmd: str, env: Mapping[str, str] | None = None) -> str | None:
    if not cmd or cmd.startswith("-"):
        return None
    environ = env if env is not None else os.environ
    path_env = environ.get("PATH")
    if os.path.isabs(cmd) or "/" in cmd:
        return cmd if os.path.isfile(cmd) and os.access(cmd, os.X_OK) else None
    return shutil.which(cmd, path=path_env)


def _run(
    argv: list[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        shell=False,
        capture_output=True,
        text=True,
        errors="replace",
        stdin=subprocess.DEVNULL,
        env=dict(env) if env is not None else None,
        cwd=str(cwd) if cwd is not None else None,
        timeout=timeout,
        check=False,
    )


def _validate_ref_safe(ref: str) -> str:
    if not isinstance(ref, str) or not ref or ref.startswith("-"):
        raise EngineBuildError(f"invalid container reference: {ref!r}")
    if any(ch.isspace() or ch == "\0" for ch in ref):
        raise EngineBuildError(f"invalid container reference: {ref!r}")
    return ref


def _split_image_ref(ref: str) -> tuple[str, str]:
    base = ref.split("@", 1)[0]
    last_slash = base.rfind("/")
    last_colon = base.rfind(":")
    if last_colon > last_slash:
        return base[:last_colon], base[last_colon + 1:]
    return base, ""


def _registry_and_path(repo: str) -> tuple[str, str]:
    parts = repo.split("/")
    if len(parts) == 1:
        return "registry-1.docker.io", f"library/{parts[0]}"
    first = parts[0]
    if "." not in first and ":" not in first and first != "localhost":
        return "registry-1.docker.io", repo
    host = "registry-1.docker.io" if first == "docker.io" else first
    rest = "/".join(parts[1:])
    if not rest:
        raise EngineBuildError(f"invalid image repository {repo!r}")
    return host, rest


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only and drop Authorization across origins."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        target = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlparse(target)
        if parsed.scheme != "https" or not parsed.netloc:
            raise EngineBuildError(
                f"refusing non-HTTPS redirect from {req.full_url!r} to {target!r}"
            )
        new_req = super().redirect_request(req, fp, code, msg, headers, target)
        if new_req is None:
            return None
        orig_host = urllib.parse.urlparse(req.full_url).netloc.lower()
        if parsed.netloc.lower() != orig_host:
            new_req.remove_header("Authorization")
            new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


def _build_https_opener() -> urllib.request.OpenerDirector:
    ctx = ssl.create_default_context()
    return urllib.request.build_opener(
        _HttpsOnlyRedirectHandler(),
        urllib.request.HTTPSHandler(context=ctx),
    )


def _read_bounded(resp: Any, limit: int, label: str) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise EngineBuildError(f"{label} exceeded {limit} byte limit")
    return data


def _fetch_anonymous_bearer(
    opener: urllib.request.OpenerDirector,
    www_auth: str,
    default_scope: str,
    timeout_s: float,
) -> str:
    stripped = www_auth.strip()
    if not stripped.lower().startswith("bearer "):
        raise EngineBuildError(
            "registry returned 401 without an anonymous Bearer auth challenge"
        )
    params = {k.lower(): v for k, v in _AUTH_PARAM_RE.findall(stripped[7:])}
    realm = params.get("realm", "")
    parsed = urllib.parse.urlparse(realm)
    if parsed.scheme != "https" or not parsed.netloc:
        raise EngineBuildError(
            f"refusing non-HTTPS registry Bearer realm {realm!r}"
        )
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    existing_keys = {k for k, _ in query_pairs}
    if params.get("service") and "service" not in existing_keys:
        query_pairs.append(("service", params["service"]))
    scope = params.get("scope") or default_scope
    if scope and "scope" not in existing_keys:
        query_pairs.append(("scope", scope))
    token_url = urllib.parse.urlunparse(
        parsed._replace(query=urllib.parse.urlencode(query_pairs))
    )
    req = urllib.request.Request(
        token_url,
        headers={"Accept": "application/json", "User-Agent": "a770-builder/1"},
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = _read_bounded(resp, _MAX_TOKEN_BYTES, "registry token response")
    except (urllib.error.URLError, OSError) as exc:
        raise EngineBuildError(
            f"anonymous registry token request failed: {exc}"
        ) from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EngineBuildError("registry token response was not valid JSON") from exc
    if not isinstance(doc, dict):
        raise EngineBuildError("registry token response was not a JSON object")
    token = doc.get("token") or doc.get("access_token")
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise EngineBuildError("registry token response omitted a valid Bearer token")
    return token


def _digest_from_headers(headers: Any) -> str | None:
    raw = headers.get("Docker-Content-Digest")
    if not raw:
        return None
    norm = raw.strip().lower()
    if SHA256_RE.fullmatch(norm):
        return norm
    raise EngineBuildError(f"invalid Docker-Content-Digest header: {raw!r}")


def _registry_v2_resolve_digest(
    repo: str,
    tag: str,
    *,
    timeout_s: float = _REGISTRY_TIMEOUT_S,
) -> str:
    registry, repo_path = _registry_and_path(repo)
    url = (
        f"https://{registry}/v2/{repo_path}/manifests/"
        f"{urllib.parse.quote(tag, safe='')}"
    )
    default_scope = f"repository:{repo_path}:pull"
    opener = _build_https_opener()
    token: str | None = None

    def _send(method: str, auth_token: str | None) -> tuple[int, Any, bytes]:
        hdrs = {"Accept": _MANIFEST_ACCEPT, "User-Agent": "a770-builder/1"}
        if auth_token:
            hdrs["Authorization"] = f"Bearer {auth_token}"
        req = urllib.request.Request(url, headers=hdrs, method=method)
        with opener.open(req, timeout=timeout_s) as resp:
            body = (
                b""
                if method == "HEAD"
                else _read_bounded(resp, _MAX_MANIFEST_BYTES, "registry manifest")
            )
            return resp.status, resp.headers, body

    for method in ("HEAD", "GET"):
        try:
            _, hdrs, body = _send(method, token)
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and token is None:
                www_auth = exc.headers.get("WWW-Authenticate", "") if exc.headers else ""
                token = _fetch_anonymous_bearer(
                    opener, www_auth, default_scope, timeout_s
                )
                try:
                    _, hdrs, body = _send(method, token)
                except urllib.error.HTTPError as retry_exc:
                    if method == "HEAD" and retry_exc.code == 405:
                        continue
                    raise EngineBuildError(
                        f"registry manifest lookup failed for {repo}:{tag} "
                        f"(HTTP {retry_exc.code})"
                    ) from retry_exc
                except (urllib.error.URLError, OSError) as retry_exc:
                    raise EngineBuildError(
                        f"registry manifest lookup failed for {repo}:{tag}: {retry_exc}"
                    ) from retry_exc
            elif method == "HEAD" and exc.code == 405:
                continue
            else:
                raise EngineBuildError(
                    f"registry manifest lookup failed for {repo}:{tag} (HTTP {exc.code})"
                ) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise EngineBuildError(
                f"registry manifest lookup failed for {repo}:{tag}: {exc}"
            ) from exc

        hdr_digest = _digest_from_headers(hdrs)
        if hdr_digest:
            return f"{repo}@{hdr_digest}"
        if method == "GET" and body:
            digest = "sha256:" + hashlib.sha256(body).hexdigest()
            return f"{repo}@{digest}"

    raise EngineBuildError(f"could not determine manifest digest for {repo}:{tag}")


def resolve_manifest_digest(
    ref: str,
    *,
    docker_bin: str = "docker",
    timeout_s: float = _REGISTRY_TIMEOUT_S,
) -> str:
    """Resolve an image reference to `<repo>@sha256:<64-hex>` via buildx or Registry v2."""
    _validate_ref_safe(ref)
    if PINNED_REF_RE.fullmatch(ref):
        return ref
    repo, tag = _split_image_ref(ref)
    if not repo:
        raise EngineBuildError(f"missing repository in image reference {ref!r}")

    docker_exe = _resolve_executable(docker_bin)
    if docker_exe is not None:
        # A timed-out buildx inspect is not fatal: the registry API is the fallback,
        # and that path raises EngineBuildError if it also cannot resolve the digest.
        try:
            res = _run(
                [docker_exe, "buildx", "imagetools", "inspect", ref],
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            res = None
        if res is not None and res.returncode == 0:
            for line in res.stdout.splitlines():
                if line.strip().lower().startswith("manifests:"):
                    break
                match = _DIGEST_LINE_RE.match(line)
                if match:
                    digest = match.group(1).lower()
                    if SHA256_RE.fullmatch(digest):
                        return f"{repo}@{digest}"

    return _registry_v2_resolve_digest(repo, tag or "latest", timeout_s=timeout_s)


def parse_llama_version(text: str) -> tuple[str, str]:
    """Parse `llama-server --version` output into `(f"b{num}", commit)`."""
    if not isinstance(text, str) or not text.strip():
        raise EngineBuildError("empty llama-server --version output")
    for line in text.splitlines():
        modern = _MODERN_VER_RE.match(line)
        if modern:
            num, commit = int(modern.group(1)), modern.group(2).lower()
            if num <= 0:
                break
            return f"b{num}", commit
        legacy = _LEGACY_VER_RE.match(line)
        if legacy:
            num, commit = int(legacy.group(1)), legacy.group(2).lower()
            if num <= 0:
                break
            return f"b{num}", commit
    raise EngineBuildError(
        f"could not parse llama.cpp version from output: {text.strip()[:200]!r}"
    )


def _expand_args(text: str, global_args: Mapping[str, str]) -> str:
    def _braced(match: re.Match[str]) -> str:
        name, op, default = match.group(1), match.group(2), match.group(3) or ""
        if op == ":-":
            val = global_args.get(name, "")
            return val if val else default
        if op == "-":
            return global_args[name] if name in global_args else default
        return global_args.get(name, match.group(0))

    expanded = _ENV_VAR_BRACED_RE.sub(_braced, text)
    return _ENV_VAR_BARE_RE.sub(
        lambda m: global_args.get(m.group(1), m.group(0)), expanded
    )


def _split_dockerfile_blocks(text: str) -> list[tuple[bool, list[str]]]:
    """Group Dockerfile lines into `(is_instruction, raw_lines)` preserving layout."""
    lines = text.splitlines(keepends=True)
    blocks: list[tuple[bool, list[str]]] = []
    idx = 0
    n = len(lines)
    while idx < n:
        line = lines[idx]
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            blocks.append((False, [line]))
            idx += 1
            continue
        chunk = [line]
        idx += 1
        while chunk[-1].rstrip("\r\n").rstrip(" \t").endswith("\\") and idx < n:
            nxt = lines[idx]
            chunk.append(nxt)
            idx += 1
            while nxt.lstrip().startswith("#") and idx < n:
                nxt = lines[idx]
                chunk.append(nxt)
                idx += 1
            if nxt.lstrip().startswith("#") or not nxt.rstrip("\r\n").rstrip(" \t").endswith("\\"):
                break
        blocks.append((True, chunk))
    return blocks


def _join_instruction(chunk: list[str]) -> str:
    parts: list[str] = []
    for raw in chunk:
        stripped = raw.lstrip()
        if stripped.startswith("#"):
            continue
        no_nl = raw.rstrip("\r\n")
        no_ws = no_nl.rstrip(" \t")
        if no_ws.endswith("\\"):
            parts.append(no_ws[:-1] + " ")
        else:
            parts.append(no_nl)
    return "".join(parts)


def _replace_raw_token(chunk: list[str], old: str, new: str) -> list[str]:
    joined = "".join(chunk)
    pos = joined.find(old)
    if pos < 0:
        raise EngineBuildError(f"cannot rewrite Dockerfile token {old!r}")
    updated = joined[:pos] + new + joined[pos + len(old):]
    return updated.splitlines(keepends=True)


def _resolve_external_base(
    expanded: str,
    resolve_fn: Callable[[str], str],
) -> str:
    if not expanded or "$" in expanded:
        raise EngineBuildError(f"unresolvable base image reference {expanded!r}")
    if PINNED_REF_RE.fullmatch(expanded):
        return expanded
    pinned = resolve_fn(expanded)
    if not isinstance(pinned, str) or not PINNED_REF_RE.fullmatch(pinned):
        raise EngineBuildError(
            f"base {expanded!r} was not pinned to <repo>@sha256:<64-hex>: {pinned!r}"
        )
    return pinned


def _collect_stages_and_pin(
    text: str,
    resolve_fn: Callable[[str], str] | None,
) -> tuple[str, set[str]]:
    blocks = _split_dockerfile_blocks(text)
    global_args: dict[str, str] = {}
    stages: set[str] = set()
    seen_from = False
    out_lines: list[str] = []

    for is_instr, chunk in blocks:
        if not is_instr:
            for line in chunk:
                _refuse_unpinned_syntax(line)
            out_lines.extend(chunk)
            continue
        logical = _join_instruction(chunk)
        words = logical.lstrip().split(None, 1)
        if not words:
            out_lines.extend(chunk)
            continue
        kw = words[0].upper()

        if kw == "ARG" and not seen_from:
            arg_m = _ARG_LINE_RE.match(logical)
            if arg_m:
                name = arg_m.group(1)
                raw_val = arg_m.group(2)
                if raw_val is not None:
                    val = raw_val.strip()
                    if len(val) >= 2 and (
                        (val[0] == '"' and val[-1] == '"')
                        or (val[0] == "'" and val[-1] == "'")
                    ):
                        val = val[1:-1]
                    global_args[name] = _expand_args(val, global_args)
            out_lines.extend(chunk)
            continue

        if kw == "FROM":
            seen_from = True
            fm = _FROM_LINE_RE.match(logical)
            if not fm:
                raise EngineBuildError(f"malformed FROM instruction: {logical!r}")
            raw_ref, tail = fm.group(3), fm.group(4)
            stage_name: str | None = None
            if tail.strip():
                tail_m = _FROM_TAIL_AS_RE.match(tail)
                if not tail_m:
                    raise EngineBuildError(f"malformed FROM AS clause: {logical!r}")
                stage_name = tail_m.group(1).lower()

            expanded = _expand_args(raw_ref, global_args)
            is_internal = (
                expanded.lower() == "scratch" or expanded.lower() in stages
            )
            if not is_internal:
                if resolve_fn is not None:
                    pinned = _resolve_external_base(expanded, resolve_fn)
                    if raw_ref != pinned:
                        chunk = _replace_raw_token(chunk, raw_ref, pinned)
                elif not PINNED_REF_RE.fullmatch(expanded) or "$" in expanded:
                    raise EngineBuildError(
                        f"unpinned external FROM remains: {logical.strip()!r}"
                    )

            if stage_name is not None:
                stages.add(stage_name)
            out_lines.extend(chunk)
            continue

        if kw == "COPY":
            cm = _COPY_HEADER_RE.match(logical)
            if cm:
                try:
                    tokens = shlex.split(cm.group(2))
                except ValueError:
                    tokens = cm.group(2).split()
                for tok in tokens:
                    if tok == "--" or not tok.startswith("--"):
                        break
                    if not tok.lower().startswith("--from="):
                        continue
                    raw_from = tok.split("=", 1)[1]
                    expanded = _expand_args(raw_from, global_args)
                    is_internal = (
                        expanded.lower() == "scratch"
                        or expanded.isdigit()
                        or expanded.lower() in stages
                    )
                    if is_internal:
                        continue
                    if resolve_fn is not None:
                        pinned = _resolve_external_base(expanded, resolve_fn)
                        if raw_from != pinned:
                            chunk = _replace_raw_token(chunk, tok, f"--from={pinned}")
                    elif not PINNED_REF_RE.fullmatch(expanded) or "$" in expanded:
                        raise EngineBuildError(
                            f"unpinned external COPY --from remains: {tok!r}"
                        )
            out_lines.extend(chunk)
            continue

        if kw == "RUN":
            _refuse_unpinned_run_mounts(logical, global_args, stages)

        out_lines.extend(chunk)

    return "".join(out_lines), stages


def _refuse_unpinned_syntax(line: str) -> None:
    """Refuse a `# syntax=` image that is not already `@sha256:` pinned.

    The directive is fetched by tag before any FROM rewrite runs, so an unpinned
    reference cannot be made safe by the later pinning pass.
    """
    match = _SYNTAX_DIRECTIVE_RE.match(line.rstrip("\r\n"))
    if not match:
        return
    ref = match.group(1)
    if "$" in ref or not PINNED_REF_RE.fullmatch(ref):
        raise EngineBuildError(
            f"refusing unpinned Dockerfile parser directive {line.strip()!r}"
        )


def _refuse_unpinned_run_mounts(
    logical: str,
    global_args: Mapping[str, str],
    stages: set[str],
) -> None:
    """Refuse RUN --mount from= that names an external image not pinned to @sha256:.

    BuildKit pulls that source by tag. An internal stage, scratch, or a numeric
    stage index is local to this Dockerfile and is allowed.
    """
    body = logical.lstrip().split(None, 1)
    if len(body) < 2:
        return
    try:
        tokens = shlex.split(body[1])
    except ValueError:
        tokens = body[1].split()
    for tok in tokens:
        if tok == "--" or not tok.startswith("--"):
            break
        if not tok.lower().startswith("--mount="):
            continue
        spec = tok.split("=", 1)[1]
        for pair in spec.split(","):
            if "=" not in pair:
                continue
            key, val = pair.split("=", 1)
            if key.lower() != "from":
                continue
            expanded = _expand_args(val, global_args)
            if (
                expanded.lower() == "scratch"
                or expanded.isdigit()
                or expanded.lower() in stages
            ):
                continue
            if "$" in expanded or not PINNED_REF_RE.fullmatch(expanded):
                raise EngineBuildError(
                    f"refusing unpinned RUN --mount from={expanded!r}"
                )


def pin_dockerfile_bases_with_stages(
    text: str,
    resolve_fn: Callable[[str], str],
) -> tuple[str, set[str]]:
    """Pin external FROM and COPY --from, then re-parse the result.

    The second pass has no resolver, so an unpinned external base, `# syntax=`
    image, or RUN --mount from= cannot reach `docker build`.
    """
    pinned_text, stages = _collect_stages_and_pin(text, resolve_fn)
    _collect_stages_and_pin(pinned_text, None)
    return pinned_text, stages


def pin_dockerfile_bases(
    text: str,
    resolve_fn: Callable[[str], str],
) -> str:
    """Pin every external FROM and COPY --from in a Dockerfile to `@sha256:`."""
    pinned_text, _ = pin_dockerfile_bases_with_stages(text, resolve_fn)
    return pinned_text


def _inspect_image_id(docker_exe: str, ref: str) -> str | None:
    res = _run([docker_exe, "image", "inspect", "-f", "{{.Id}}", ref])
    if res.returncode != 0:
        return None
    val = res.stdout.strip()
    return val if SHA256_RE.fullmatch(val) else None


def pull_by_digest(docker_exe: str, pinned_ref: str) -> str:
    """Pull `<repo>@sha256:<64-hex>` and return the local image id."""
    if not PINNED_REF_RE.fullmatch(pinned_ref) or pinned_ref.startswith("-"):
        raise EngineBuildError(
            f"refusing unpinned pull target (must be <repo>@sha256:<64-hex>): {pinned_ref!r}"
        )
    res = _run([docker_exe, "pull", pinned_ref])
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise EngineBuildError(f"docker pull {pinned_ref} failed: {detail}")
    image_id = _inspect_image_id(docker_exe, pinned_ref)
    if not image_id:
        raise EngineBuildError(
            f"pulled {pinned_ref} did not inspect to a valid sha256 image id"
        )
    return image_id


def _extract_version(
    docker_exe: str,
    recipe: str,
    image_id: str,
    *,
    fallback_tag: str | None = None,
    requested_build_id: str | None = None,
) -> tuple[str, str | None, str | None]:
    if recipe == "llama-vulkan":
        res = _run(
            [
                docker_exe,
                "run",
                "--rm",
                "--network=none",
                "--pull=never",
                "--entrypoint",
                "/app/llama-server",
                image_id,
                "--version",
            ]
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise EngineBuildError(
                f"offline version probe failed for {recipe} ({image_id}): {detail}"
            )
        build_id, commit = parse_llama_version(f"{res.stdout}\n{res.stderr}")
        return build_id, commit, None

    if recipe == "llama-sycl":
        cmd = (
            "if [ -f /opt/intel/oneapi/setvars.sh ]; then "
            "source /opt/intel/oneapi/setvars.sh --force >/dev/null || exit 1; "
            "fi; exec /app/llama-server --version"
        )
        res = _run(
            [
                docker_exe,
                "run",
                "--rm",
                "--network=none",
                "--pull=never",
                "--entrypoint",
                "/bin/bash",
                image_id,
                "-c",
                cmd,
            ]
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise EngineBuildError(
                f"offline version probe failed for {recipe} ({image_id}): {detail}"
            )
        build_id, commit = parse_llama_version(f"{res.stdout}\n{res.stderr}")
        return build_id, commit, None

    if recipe == "vllm":
        res = _run(
            [
                docker_exe,
                "run",
                "--rm",
                "--network=none",
                "--pull=never",
                "--entrypoint",
                "python3",
                image_id,
                "-c",
                "import vllm; print(vllm.__version__)",
            ]
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise EngineBuildError(
                f"offline version probe failed for {recipe} ({image_id}): {detail}"
            )
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        ver = lines[-1] if lines else ""
        engine_version = ver or None
        # The catalog id stays the lock key. The probed string is engine_version,
        # because a dev version must not replace default_tested.
        if requested_build_id is not None:
            if not BUILD_ID_RE.fullmatch(requested_build_id):
                raise EngineBuildError(
                    f"requested build id {requested_build_id!r} does not match "
                    f"{BUILD_ID_RE.pattern}"
                )
            return requested_build_id, None, engine_version
        if ver and BUILD_ID_RE.fullmatch(ver):
            return ver, None, engine_version
        if fallback_tag and BUILD_ID_RE.fullmatch(fallback_tag):
            return fallback_tag, None, engine_version
        raise EngineBuildError(
            f"invalid or empty vLLM version output {ver!r} and no valid fallback tag"
        )

    raise EngineBuildError(f"unsupported recipe for version probe: {recipe!r}")


def _run_serve_gate(
    *,
    project_root: Path,
    data_dir: Path,
    docker_bin: str,
    backend: str,
    image_var: str,
    candidate_ref: str,
    env: Mapping[str, str],
) -> subprocess.CompletedProcess[str]:
    # Empty image vars block builder.env values from a different backend. The
    # candidate is applied after, and XDG is masked so the child cannot read it.
    gate_env = {
        "A770B_SERVE": "compose",
        "A770B_SERVED_BACKEND": backend,
        "A770B_COMPOSE_ENV_FILE": "/nonexistent",
        "A770B_PROFILES_FILE": "",
        "A770B_CARD": "",
        "A770B_DEFER_DATA_DIRS": "1",
        "A770B_DOCKER": docker_bin,
        "A770B_PROJECT": str(project_root),
        "A770B_DATA": str(data_dir),
        "PATH": env.get("PATH", ""),
        "HOME": env.get("HOME", ""),
        "XDG_CONFIG_HOME": "/nonexistent",
        "A770B_LLAMA_IMAGE": "",
        "A770B_VLLM_IMAGE": "",
        "A770B_SGLANG_IMAGE": "",
        "A770B_IMAGE_SOURCE": "env",
        "A770B_IMAGE_SOURCE_VAR": image_var,
    }
    gate_env[image_var] = candidate_ref
    return _run(
        ["bash", str(project_root / "harness" / "serve_compose.sh"), "gate"],
        env=gate_env,
    )


def _run_ca_gate_and_refresh(
    *,
    project_root: Path,
    data_dir: Path,
    docker_bin: str,
    docker_exe: str,
    backend: str,
    image_var: str,
    candidate_id: str,
    base_ref: str,
    local_tag: str,
    raw_tag: str | None,
    env: Mapping[str, str],
) -> tuple[str, bool]:
    # The refresh image stays on tmp-<pid>-ca until the re-scan passes, so a
    # failed trust check cannot replace local_tag.
    tmp_ca_tag: str | None = None
    tmp_built = False
    try:
        gate_res = _run_serve_gate(
            project_root=project_root,
            data_dir=data_dir,
            docker_bin=docker_bin,
            backend=backend,
            image_var=image_var,
            candidate_ref=candidate_id,
            env=env,
        )
        if gate_res.returncode == 0:
            tag_res = _run([docker_exe, "tag", candidate_id, local_tag])
            if tag_res.returncode != 0:
                detail = (tag_res.stderr or tag_res.stdout).strip()
                raise EngineBuildError(
                    f"docker tag {candidate_id} {local_tag} failed: {detail}"
                )
            return candidate_id, False

        stderr_text = gate_res.stderr or ""
        if _EMSIG_GATE_MARKER not in stderr_text:
            detail = (stderr_text or gate_res.stdout).strip()
            raise EngineBuildError(
                f"CA trust gate failed for {candidate_id}: {detail}"
            )

        refresh_df = project_root / "compose" / "refresh-ca.Dockerfile"
        tmp_ca_tag = f"{local_tag.rsplit(':', 1)[0]}:tmp-{os.getpid()}-ca"
        build_res = _run(
            [
                docker_exe,
                "build",
                "-f",
                str(refresh_df),
                "--pull=false",
                "--build-arg",
                f"BASE={base_ref}",
                "-t",
                tmp_ca_tag,
                str(project_root),
            ]
        )
        if build_res.returncode != 0:
            detail = (build_res.stderr or build_res.stdout).strip()
            raise EngineBuildError(
                f"CA refresh build via compose/refresh-ca.Dockerfile failed: {detail}"
            )
        tmp_built = True
        refreshed_id = _inspect_image_id(docker_exe, tmp_ca_tag)
        if not refreshed_id:
            raise EngineBuildError(
                f"refreshed image {tmp_ca_tag} did not inspect to a valid sha256 image id"
            )
        recheck = _run_serve_gate(
            project_root=project_root,
            data_dir=data_dir,
            docker_bin=docker_bin,
            backend=backend,
            image_var=image_var,
            candidate_ref=refreshed_id,
            env=env,
        )
        if recheck.returncode != 0:
            detail = (recheck.stderr or recheck.stdout).strip()
            raise EngineBuildError(
                f"refreshed image {refreshed_id} failed CA trust re-scan: {detail}"
            )
        tag_res = _run([docker_exe, "tag", refreshed_id, local_tag])
        if tag_res.returncode != 0:
            detail = (tag_res.stderr or tag_res.stdout).strip()
            raise EngineBuildError(
                f"docker tag {refreshed_id} {local_tag} failed: {detail}"
            )
        return refreshed_id, True
    finally:
        if tmp_built and tmp_ca_tag:
            _run([docker_exe, "rmi", tmp_ca_tag])
        if raw_tag and raw_tag != local_tag:
            _run([docker_exe, "rmi", raw_tag])


def _repo_url(url: str) -> str:
    """Accept https://, file://, an absolute path, or an org/repo shorthand.

    ssh://, git://, ext::, and other schemes are refused so a catalog URL cannot
    start an external helper.
    """
    if not isinstance(url, str):
        raise EngineBuildError(f"invalid git url {url!r}")
    text = url.strip()
    if not text or text.startswith("-") or any(ch.isspace() or ch == "\0" for ch in text):
        raise EngineBuildError(f"invalid git url {text!r}")
    lowered = text.lower()
    if lowered.startswith(("https://", "file://")) or text.startswith("/"):
        return text
    if "://" in text or lowered.startswith("ext::") or ":" in text:
        raise EngineBuildError(
            f"refusing git url {text!r} "
            "(allowed: https://, file://, absolute path, org/repo)"
        )
    if not _GIT_SHORTHAND_RE.fullmatch(text):
        raise EngineBuildError(
            f"refusing git url {text!r} "
            "(allowed: https://, file://, absolute path, org/repo)"
        )
    return f"https://github.com/{text}.git"


def _source_repo_url(upstream: Mapping[str, Any]) -> str:
    """Resolve upstream git_url or repo through `_repo_url`."""
    git_url = upstream.get("git_url")
    if isinstance(git_url, str) and git_url.strip():
        return _repo_url(git_url)
    repo = upstream.get("repo", "")
    if not isinstance(repo, str) or not repo.strip():
        raise EngineBuildError(f"missing or invalid upstream repo {repo!r}")
    return _repo_url(repo)


def _build_from_pinned_commit(
    *,
    recipe: str,
    rec: Mapping[str, Any],
    commit: str,
    docker_exe: str,
    env: Mapping[str, str],
) -> tuple[str, str, str]:
    git_exe = _resolve_executable("git", env)
    if git_exe is None:
        raise EngineBuildError("git executable is required for pinned-commit source builds")
    upstream = rec["upstream"]
    df_rel = upstream.get("dockerfile")
    if not isinstance(df_rel, str) or not df_rel.strip():
        raise EngineBuildError(f"recipe {recipe!r} has no upstream.dockerfile configured")
    repo_url = _source_repo_url(upstream)
    raw_tag = f"{rec['local_tag_prefix']}:tmp-{os.getpid()}-raw"

    with tempfile.TemporaryDirectory(prefix="a770b-engine-src-") as tmpdir:
        tmp_path = Path(tmpdir)
        src_dir = tmp_path / "src"
        clone_res = _run(
            [
                git_exe,
                *GIT_SAFE_FLAGS,
                "clone",
                "--no-checkout",
                "--filter=blob:none",
                "--",
                repo_url,
                str(src_dir),
            ],
            env=env,
        )
        if clone_res.returncode != 0:
            detail = (clone_res.stderr or clone_res.stdout).strip()
            raise EngineBuildError(f"git clone {repo_url} failed: {detail}")

        co_res = _run(
            [git_exe, *GIT_SAFE_FLAGS, "-C", str(src_dir), "checkout", "--detach", commit],
            env=env,
        )
        if co_res.returncode != 0:
            fetch_res = _run(
                [
                    git_exe,
                    *GIT_SAFE_FLAGS,
                    "-C",
                    str(src_dir),
                    "fetch",
                    "--depth",
                    "1",
                    "origin",
                    commit,
                ],
                env=env,
            )
            if fetch_res.returncode != 0:
                detail = (fetch_res.stderr or fetch_res.stdout).strip()
                raise EngineBuildError(
                    f"git fetch origin {commit} failed: {detail}"
                )
            co_retry = _run(
                [
                    git_exe,
                    *GIT_SAFE_FLAGS,
                    "-C",
                    str(src_dir),
                    "checkout",
                    "--detach",
                    "FETCH_HEAD",
                ],
                env=env,
            )
            if co_retry.returncode != 0:
                detail = (co_retry.stderr or co_retry.stdout).strip()
                raise EngineBuildError(
                    f"git checkout --detach {commit} failed: {detail}"
                )

        rev_res = _run(
            [git_exe, *GIT_SAFE_FLAGS, "-C", str(src_dir), "rev-parse", "HEAD"],
            env=env,
        )
        if rev_res.returncode != 0:
            raise EngineBuildError("git rev-parse HEAD failed after checkout")
        head_sha = rev_res.stdout.strip().lower()
        if not head_sha.startswith(commit.lower()):
            raise EngineBuildError(
                f"checked-out HEAD {head_sha!r} does not match requested commit {commit!r}"
            )

        df_path = (src_dir / df_rel).resolve()
        src_resolved = src_dir.resolve()
        if df_path != src_resolved and src_resolved not in df_path.parents:
            raise EngineBuildError(f"dockerfile path escapes source tree: {df_rel!r}")
        if not df_path.is_file():
            raise EngineBuildError(f"dockerfile not found in source tree: {df_rel!r}")

        df_text = df_path.read_text(encoding="utf-8")
        pinned_text, stages = pin_dockerfile_bases_with_stages(
            df_text,
            lambda r: resolve_manifest_digest(r, docker_bin=docker_exe),
        )
        pinned_df = tmp_path / "pinned.Dockerfile"
        pinned_df.write_text(pinned_text, encoding="utf-8")

        build_cmd = [docker_exe, "build", "-f", str(pinned_df)]
        if "full" in stages:
            build_cmd.extend(["--target", "full"])
        build_cmd.extend(["-t", raw_tag, str(src_dir)])

        build_res = _run(build_cmd, env=env)
        if build_res.returncode != 0:
            detail = (build_res.stderr or build_res.stdout).strip()
            raise EngineBuildError(f"docker build failed for {recipe}@{commit}: {detail}")

        candidate_id = _inspect_image_id(docker_exe, raw_tag)
        if not candidate_id:
            _run([docker_exe, "rmi", raw_tag])
            raise EngineBuildError(
                f"source build {raw_tag} did not inspect to a valid sha256 image id"
            )
        return candidate_id, raw_tag, head_sha


def _require_supported_recipe(
    recipe: str,
    recipes: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    if recipe not in recipes:
        known = ", ".join(sorted(recipes))
        raise EngineBuildError(
            f"unknown engine recipe {recipe!r} (known recipes: {known})"
        )
    if recipe not in SUPPORTED_BUILD_RECIPES:
        raise EngineBuildError(
            f"recipe {recipe!r} is bring-your-own / deferred and is not yet automated "
            f"by `local-build.sh engine build` "
            f"(automated recipes: {', '.join(sorted(SUPPORTED_BUILD_RECIPES))})"
        )
    return recipes[recipe]


def _resolve_build_plan(
    recipe: str,
    rec: Mapping[str, Any],
    *,
    build_arg: str | None,
    data_dir: Path,
) -> BuildPlan:
    upstream = rec["upstream"]
    lock_path = data_dir / "engines.lock.json"
    local_tag_prefix = rec["local_tag_prefix"]
    est_size = rec.get("estimated_size_gb")
    tested_builds = rec.get("tested_builds") or {}

    target = build_arg if build_arg is not None else rec["default_channel"]
    if not isinstance(target, str) or not BUILD_ID_RE.fullmatch(target):
        raise EngineBuildError(
            f"invalid --build value {target!r} (must match {BUILD_ID_RE.pattern})"
        )

    if target == "latest":
        tag = "latest" if recipe == "vllm" else upstream["tag"]
        return BuildPlan(
            subcommand="build",
            recipe=recipe,
            channel="latest",
            target="latest",
            action="pull by manifest digest",
            upstream_ref=f"{upstream['image']}:{tag}",
            commit=None,
            dockerfile=None,
            requested_build_id=None,
            fallback_tag=tag,
            estimated_size_gb=est_size,
            local_tag_prefix=local_tag_prefix,
            lock_path=lock_path,
        )

    resolved_target = target
    if target == "tested":
        dt = rec.get("default_tested")
        if not isinstance(dt, str) or not dt:
            raise EngineBuildError(
                f"recipe {recipe!r} has no default_tested configured"
            )
        resolved_target = dt

    if resolved_target in tested_builds:
        meta = tested_builds[resolved_target]
        if "base_digest" in meta:
            return BuildPlan(
                subcommand="build",
                recipe=recipe,
                channel="tested",
                target=resolved_target,
                action="pull by pinned digest",
                upstream_ref=f"{upstream['image']}@{meta['base_digest']}",
                commit=meta.get("commit"),
                dockerfile=None,
                requested_build_id=resolved_target,
                fallback_tag=meta.get("tag") or resolved_target,
                estimated_size_gb=est_size,
                local_tag_prefix=local_tag_prefix,
                lock_path=lock_path,
            )
        if "tag" in meta:
            return BuildPlan(
                subcommand="build",
                recipe=recipe,
                channel="tested",
                target=resolved_target,
                action="pull by manifest digest",
                upstream_ref=f"{upstream['image']}:{meta['tag']}",
                commit=meta.get("commit"),
                dockerfile=None,
                requested_build_id=resolved_target,
                fallback_tag=meta["tag"],
                estimated_size_gb=est_size,
                local_tag_prefix=local_tag_prefix,
                lock_path=lock_path,
            )
        if "commit" in meta:
            return BuildPlan(
                subcommand="build",
                recipe=recipe,
                channel="tested",
                target=resolved_target,
                action="source build from pinned commit",
                upstream_ref=_source_repo_url(upstream),
                commit=meta["commit"],
                dockerfile=upstream.get("dockerfile"),
                requested_build_id=resolved_target,
                fallback_tag=None,
                estimated_size_gb=est_size,
                local_tag_prefix=local_tag_prefix,
                lock_path=lock_path,
            )
        raise EngineBuildError(
            f"tested_builds.{resolved_target} on {recipe!r} has no digest, tag, or commit"
        )

    if recipe == "vllm" and resolved_target == upstream.get("tag"):
        base_digest = upstream.get("base_digest")
        upstream_ref = (
            f"{upstream['image']}@{base_digest}"
            if base_digest
            else f"{upstream['image']}:{resolved_target}"
        )
        return BuildPlan(
            subcommand="build",
            recipe=recipe,
            channel="tested",
            target=resolved_target,
            action="pull by pinned digest" if base_digest else "pull by manifest digest",
            upstream_ref=upstream_ref,
            commit=None,
            dockerfile=None,
            requested_build_id=resolved_target,
            fallback_tag=resolved_target,
            estimated_size_gb=est_size,
            local_tag_prefix=local_tag_prefix,
            lock_path=lock_path,
        )

    if recipe in ("llama-vulkan", "llama-sycl") and COMMIT_RE.fullmatch(resolved_target):
        return BuildPlan(
            subcommand="build",
            recipe=recipe,
            channel="byo",
            target=resolved_target,
            action="source build from pinned commit",
            upstream_ref=_source_repo_url(upstream),
            commit=resolved_target,
            dockerfile=upstream.get("dockerfile"),
            requested_build_id=None,
            fallback_tag=None,
            estimated_size_gb=est_size,
            local_tag_prefix=local_tag_prefix,
            lock_path=lock_path,
        )

    if recipe in ("llama-vulkan", "llama-sycl") and re.fullmatch(r"b\d+", resolved_target):
        tag = f"{upstream['tag']}-{resolved_target}"
        return BuildPlan(
            subcommand="build",
            recipe=recipe,
            channel="byo",
            target=resolved_target,
            action="pull by manifest digest",
            upstream_ref=f"{upstream['image']}:{tag}",
            commit=None,
            dockerfile=None,
            requested_build_id=resolved_target,
            fallback_tag=tag,
            estimated_size_gb=est_size,
            local_tag_prefix=local_tag_prefix,
            lock_path=lock_path,
        )

    return BuildPlan(
        subcommand="build",
        recipe=recipe,
        channel="byo",
        target=resolved_target,
        action="pull by manifest digest",
        upstream_ref=f"{upstream['image']}:{resolved_target}",
        commit=None,
        dockerfile=None,
        requested_build_id=resolved_target,
        fallback_tag=resolved_target,
        estimated_size_gb=est_size,
        local_tag_prefix=local_tag_prefix,
        lock_path=lock_path,
    )


def _resolve_update_plan(
    recipe: str,
    rec: Mapping[str, Any],
    *,
    data_dir: Path,
) -> BuildPlan:
    upstream = rec["upstream"]
    tag = upstream["tag"]
    return BuildPlan(
        subcommand="update",
        recipe=recipe,
        channel=rec["default_channel"],
        target=tag,
        action="update from upstream manifest digest (no-op if active build matches)",
        upstream_ref=f"{upstream['image']}:{tag}",
        commit=None,
        dockerfile=None,
        requested_build_id=None if recipe != "vllm" else tag,
        fallback_tag=tag,
        estimated_size_gb=rec.get("estimated_size_gb"),
        local_tag_prefix=rec["local_tag_prefix"],
        lock_path=data_dir / "engines.lock.json",
    )


def format_plan(plan: BuildPlan) -> str:
    """Format a human-readable build/update plan prior to any side effects."""
    size_str = f"~{plan.estimated_size_gb} GB" if plan.estimated_size_gb else "unknown"
    lines = [
        f"Engine {plan.subcommand} plan:",
        f"  recipe:          {plan.recipe}",
        f"  channel:         {plan.channel}",
        f"  target:          {plan.target}",
        f"  action:          {plan.action}",
    ]
    if plan.commit and plan.action.startswith("source build"):
        lines.append(f"  upstream_repo:   {plan.upstream_ref}")
        lines.append(f"  commit:          {plan.commit}")
        if plan.dockerfile:
            lines.append(
                f"  dockerfile:      {plan.dockerfile} "
                "(external bases pinned to @sha256:)"
            )
    else:
        lines.append(f"  upstream:        {plan.upstream_ref}")
    lines.extend(
        [
            f"  estimated_size:  {size_str}",
            "  trust_gate:      scan via serve_compose.sh gate; "
            "conditional refresh via compose/refresh-ca.Dockerfile",
            f"  local_tag:       {plan.local_tag_prefix}:<build_id>",
            f"  lock_path:       {plan.lock_path}",
        ]
    )
    return "\n".join(lines)


def _record_lock_build(
    *,
    data_dir: Path,
    recipes: Mapping[str, dict[str, Any]],
    recipe: str,
    build_id: str,
    channel: str,
    image_id: str,
    ca_refreshed: bool,
    local_tag: str,
    base_digest: str | None = None,
    commit: str | None = None,
    engine_version: str | None = None,
) -> dict[str, Any]:
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry: dict[str, Any] = {
        "channel": channel,
        "built_at": built_at,
        "ca_refreshed": ca_refreshed,
        "image_id": image_id,
        "local_tag": local_tag,
    }
    if base_digest is not None:
        entry["base_digest"] = base_digest
    if commit:
        entry["commit"] = commit
    if engine_version:
        entry["engine_version"] = engine_version

    def _mutate(doc: dict[str, Any]) -> dict[str, Any]:
        rec_map = doc.setdefault("recipes", {})
        rec_entry = rec_map.setdefault(recipe, {"active_build": None, "builds": {}})
        builds = rec_entry.setdefault("builds", {})
        builds[build_id] = entry
        rec_entry["active_build"] = build_id
        return doc

    return engine_state.update_lock(data_dir, _mutate, recipes=recipes)


def list_engines(
    *,
    project_root: str | Path | None = None,
    data_dir: str | Path | None = None,
    engines_file: str | Path | None = None,
    docker_bin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return offline recipe, lock, legacy-pin, and local-image inventory."""
    environ = env if env is not None else os.environ
    proj = _project_root(project_root, environ)
    ddir = _data_dir(data_dir, environ)
    cat_path = engine_state.engines_file_path(
        project_root=proj, engines_file=engines_file, env=environ
    )
    catalog = engine_state.load_engines(cat_path, project_root=proj, env=environ)
    recipes = catalog["recipes"]
    lock_doc = engine_state.read_lock(ddir, recipes=recipes)

    docker_cmd = docker_bin if docker_bin is not None else (environ.get("A770B_DOCKER") or "docker")
    docker_exe = _resolve_executable(docker_cmd, environ)
    inspect_cache: dict[str, bool] = {}

    def _is_present(image_id: str | None) -> bool | None:
        if not image_id or docker_exe is None:
            return None
        if image_id not in inspect_cache:
            inspect_cache[image_id] = _inspect_image_id(docker_exe, image_id) is not None
        return inspect_cache[image_id]

    out_recipes: dict[str, Any] = {}
    lock_recipes = (lock_doc or {}).get("recipes") or {}
    for name, rec in recipes.items():
        lock_entry = lock_recipes.get(name) or {}
        active_build = lock_entry.get("active_build")
        raw_builds = lock_entry.get("builds") or {}
        builds_out: dict[str, Any] = {}
        for bid, bdata in raw_builds.items():
            bcopy = dict(bdata)
            bcopy["present"] = _is_present(bdata.get("image_id"))
            builds_out[bid] = bcopy
        active_image_id = (
            (raw_builds.get(active_build) or {}).get("image_id")
            if active_build
            else None
        )
        legacy_env_name = _LEGACY_ENV_FILES.get(name)
        legacy_pin = ""
        image_var = rec.get("image_var")
        if legacy_env_name and image_var:
            legacy_pin = engine_state.read_compose_env_var(
                proj / "compose" / legacy_env_name, image_var
            )
        out_recipes[name] = {
            "engine": rec["engine"],
            "backend": rec["backend"],
            "default_channel": rec["default_channel"],
            "default_tested": rec.get("default_tested"),
            "estimated_size_gb": rec.get("estimated_size_gb"),
            "bring_your_own": rec["bring_your_own"],
            "build_supported": name in SUPPORTED_BUILD_RECIPES,
            "image_var": image_var,
            "local_tag_prefix": rec.get("local_tag_prefix"),
            "active_build": active_build,
            "active_image_id": active_image_id,
            "active_present": _is_present(active_image_id),
            "builds": builds_out,
            "legacy_env_file": legacy_env_name,
            "legacy_pin": legacy_pin,
            "tested_builds": sorted((rec.get("tested_builds") or {}).keys()),
        }

    return {
        "schema": 1,
        "data_dir": str(ddir),
        "engines_file": str(cat_path),
        "lock_path": str(ddir / "engines.lock.json"),
        "lock_exists": lock_doc is not None,
        "docker_available": docker_exe is not None,
        "recipes": out_recipes,
    }


def _format_list_human(summary: Mapping[str, Any]) -> str:
    lines = [
        f"Engines (data={summary['data_dir']}, "
        f"lock={'present' if summary['lock_exists'] else 'none'}, "
        f"docker={'available' if summary['docker_available'] else 'unavailable'}):"
    ]
    for name, info in summary["recipes"].items():
        status_tag = "supported" if info["build_supported"] else "byo / deferred"
        size_note = (
            f"~{info['estimated_size_gb']} GB"
            if info.get("estimated_size_gb")
            else "size unknown"
        )
        active = info.get("active_build")
        if active:
            present = info.get("active_present")
            pres_str = (
                "present"
                if present is True
                else ("missing locally" if present is False else "unchecked")
            )
            active_str = f"active={active} ({pres_str})"
        else:
            active_str = "active=none"
        parts = [
            f"- {name}: {info['engine']}/{info['backend']}",
            f"[{status_tag}]",
            f"default={info['default_channel']}",
            size_note,
            active_str,
        ]
        if info.get("tested_builds"):
            parts.append(f"tested={','.join(info['tested_builds'])}")
        if info.get("legacy_pin"):
            parts.append(f"legacy_pin={info['legacy_pin']} ({info['legacy_env_file']})")
        lines.append("  " + " · ".join(parts))
        for bid, binfo in info.get("builds", {}).items():
            mark = "*" if bid == active else " "
            ca_str = "ca-refreshed" if binfo.get("ca_refreshed") else "ca-clean"
            pres = binfo.get("present")
            pres_txt = "present" if pres is True else ("missing" if pres is False else "unchecked")
            lines.append(
                f"    {mark} {bid}: {binfo.get('image_id', '')} ({ca_str}, {pres_txt})"
            )
    return "\n".join(lines)


def _execute_pull_and_gate(
    *,
    plan: BuildPlan,
    rec: Mapping[str, Any],
    recipes: Mapping[str, dict[str, Any]],
    project_root: Path,
    data_dir: Path,
    docker_bin: str,
    docker_exe: str,
    env: Mapping[str, str],
) -> tuple[str, str, bool]:
    pinned_ref = resolve_manifest_digest(plan.upstream_ref, docker_bin=docker_exe)
    base_digest = pinned_ref.split("@", 1)[1]
    candidate_id = pull_by_digest(docker_exe, pinned_ref)
    build_id, extracted_commit, engine_version = _extract_version(
        docker_exe,
        plan.recipe,
        candidate_id,
        fallback_tag=plan.fallback_tag,
        requested_build_id=plan.requested_build_id,
    )
    if not BUILD_ID_RE.fullmatch(build_id):
        raise EngineBuildError(f"invalid extracted build id {build_id!r}")
    _require_pulled_llama_identity(plan, rec, build_id, extracted_commit)
    local_tag = f"{rec['local_tag_prefix']}:{build_id}"
    final_id, ca_refreshed = _run_ca_gate_and_refresh(
        project_root=project_root,
        data_dir=data_dir,
        docker_bin=docker_bin,
        docker_exe=docker_exe,
        backend=rec["backend"],
        image_var=rec["image_var"],
        candidate_id=candidate_id,
        base_ref=pinned_ref,
        local_tag=local_tag,
        raw_tag=None,
        env=env,
    )
    commit = extracted_commit or plan.commit
    _record_lock_build(
        data_dir=data_dir,
        recipes=recipes,
        recipe=plan.recipe,
        build_id=build_id,
        channel=plan.channel,
        image_id=final_id,
        ca_refreshed=ca_refreshed,
        local_tag=local_tag,
        base_digest=base_digest,
        commit=commit,
        engine_version=engine_version,
    )
    return build_id, final_id, ca_refreshed


def _require_pulled_llama_identity(
    plan: BuildPlan,
    rec: Mapping[str, Any],
    build_id: str,
    extracted_commit: str | None,
) -> None:
    """Fail when a pulled llama image is not the tested build that was requested.

    A moved tag would otherwise be recorded under a different id. `--build <commit>`
    is the path that builds that commit instead of trusting the tag.
    """
    if plan.recipe not in ("llama-vulkan", "llama-sycl") or not plan.requested_build_id:
        return
    want_id = plan.requested_build_id
    problems: list[str] = []
    if build_id != want_id:
        problems.append(f"build {build_id!r} != requested {want_id!r}")
    tested = rec.get("tested_builds") or {}
    meta = tested.get(want_id) if isinstance(tested, dict) else None
    want_commit = meta.get("commit") if isinstance(meta, dict) else None
    if want_commit and extracted_commit:
        got = extracted_commit.lower()
        want = str(want_commit).lower()
        if not (got.startswith(want) or want.startswith(got)):
            problems.append(f"commit {extracted_commit!r} != tested {want_commit!r}")
    if problems:
        raise EngineBuildError(
            f"pulled image does not match tested build {want_id!r} ("
            + "; ".join(problems)
            + "). Use --build <commit> for a pinned source build."
        )


def run_build(
    recipe: str,
    *,
    build_arg: str | None = None,
    yes: bool = False,
    plan_only: bool = False,
    project_root: str | Path | None = None,
    data_dir: str | Path | None = None,
    engines_file: str | Path | None = None,
    docker_bin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Plan or execute `engine build <recipe>`."""
    environ = env if env is not None else os.environ
    proj = _project_root(project_root, environ)
    ddir = _data_dir(data_dir, environ)
    catalog = engine_state.load_engines(
        engines_file, project_root=proj, env=environ
    )
    recipes = catalog["recipes"]
    rec = _require_supported_recipe(recipe, recipes)
    plan = _resolve_build_plan(recipe, rec, build_arg=build_arg, data_dir=ddir)
    print(format_plan(plan))

    if plan_only:
        return 0
    if not yes:
        retry = f"local-build.sh engine build {recipe}"
        if build_arg is not None:
            retry += f" --build {build_arg}"
        retry += " --yes"
        print(
            f"⛔ refusing to pull or build {recipe} without --yes — re-run with: {retry}",
            file=sys.stderr,
        )
        return 2

    docker_cmd = docker_bin if docker_bin is not None else (environ.get("A770B_DOCKER") or "docker")
    docker_exe = _resolve_executable(docker_cmd, environ)
    if docker_exe is None:
        raise EngineBuildError(f"docker executable not found: {docker_cmd!r}")

    engine_state.read_lock(ddir, recipes=recipes, recipe_hint=recipe)

    if plan.action == "source build from pinned commit":
        assert plan.commit is not None
        candidate_id, raw_tag, head_sha = _build_from_pinned_commit(
            recipe=recipe,
            rec=rec,
            commit=plan.commit,
            docker_exe=docker_exe,
            env=environ,
        )
        try:
            extracted_build, extracted_commit, _probed = _extract_version(
                docker_exe, recipe, candidate_id
            )
            if extracted_commit and not (
                extracted_commit.lower().startswith(plan.commit.lower())
                or plan.commit.lower().startswith(extracted_commit.lower())
            ):
                raise EngineBuildError(
                    f"built binary commit {extracted_commit!r} does not match requested "
                    f"commit {plan.commit!r}"
                )
            if extracted_build == "b1":
                if plan.requested_build_id:
                    build_id = plan.requested_build_id
                else:
                    build_id = f"g{plan.commit[:9].lower()}"
            else:
                build_id = extracted_build
            if not BUILD_ID_RE.fullmatch(build_id):
                raise EngineBuildError(f"invalid build id {build_id!r}")
        except Exception:
            _run([docker_exe, "rmi", raw_tag])
            raise
        local_tag = f"{rec['local_tag_prefix']}:{build_id}"
        final_id, ca_refreshed = _run_ca_gate_and_refresh(
            project_root=proj,
            data_dir=ddir,
            docker_bin=docker_cmd,
            docker_exe=docker_exe,
            backend=rec["backend"],
            image_var=rec["image_var"],
            candidate_id=candidate_id,
            base_ref=raw_tag,
            local_tag=local_tag,
            raw_tag=raw_tag,
            env=environ,
        )
        commit_rec = extracted_commit or head_sha[:9]
        _record_lock_build(
            data_dir=ddir,
            recipes=recipes,
            recipe=recipe,
            build_id=build_id,
            channel=plan.channel,
            image_id=final_id,
            ca_refreshed=ca_refreshed,
            local_tag=local_tag,
            base_digest=None,
            commit=commit_rec,
        )
        print(
            f"✓ built {recipe} {build_id} ({final_id}, "
            f"ca_refreshed={str(ca_refreshed).lower()}, tag={local_tag})"
        )
        return 0

    build_id, final_id, ca_refreshed = _execute_pull_and_gate(
        plan=plan,
        rec=rec,
        recipes=recipes,
        project_root=proj,
        data_dir=ddir,
        docker_bin=docker_cmd,
        docker_exe=docker_exe,
        env=environ,
    )
    print(
        f"✓ built {recipe} {build_id} ({final_id}, "
        f"ca_refreshed={str(ca_refreshed).lower()}, "
        f"tag={rec['local_tag_prefix']}:{build_id})"
    )
    return 0


def run_update(
    recipe: str,
    *,
    yes: bool = False,
    plan_only: bool = False,
    project_root: str | Path | None = None,
    data_dir: str | Path | None = None,
    engines_file: str | Path | None = None,
    docker_bin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Plan or execute `engine update <recipe>`."""
    environ = env if env is not None else os.environ
    proj = _project_root(project_root, environ)
    ddir = _data_dir(data_dir, environ)
    catalog = engine_state.load_engines(
        engines_file, project_root=proj, env=environ
    )
    recipes = catalog["recipes"]
    rec = _require_supported_recipe(recipe, recipes)
    plan = _resolve_update_plan(recipe, rec, data_dir=ddir)
    print(format_plan(plan))

    if plan_only:
        return 0
    if not yes:
        print(
            f"⛔ refusing to pull or build {recipe} without --yes — "
            f"re-run with: local-build.sh engine update {recipe} --yes",
            file=sys.stderr,
        )
        return 2

    docker_cmd = docker_bin if docker_bin is not None else (environ.get("A770B_DOCKER") or "docker")
    docker_exe = _resolve_executable(docker_cmd, environ)
    if docker_exe is None:
        raise EngineBuildError(f"docker executable not found: {docker_cmd!r}")

    lock_doc = engine_state.read_lock(ddir, recipes=recipes, recipe_hint=recipe)
    pinned_ref = resolve_manifest_digest(plan.upstream_ref, docker_bin=docker_exe)
    digest = pinned_ref.split("@", 1)[1]

    if lock_doc is not None:
        rec_entry = (lock_doc.get("recipes") or {}).get(recipe) or {}
        active_build = rec_entry.get("active_build")
        builds = rec_entry.get("builds") or {}
        if active_build and active_build in builds:
            bmeta = builds[active_build]
            existing_id = bmeta.get("image_id")
            if (
                bmeta.get("base_digest") == digest
                and existing_id
                and _inspect_image_id(docker_exe, existing_id) is not None
            ):
                print(f"✓ {recipe} is already up to date ({active_build}, {digest})")
                return 0

    pinned_plan = BuildPlan(
        subcommand=plan.subcommand,
        recipe=plan.recipe,
        channel=plan.channel,
        target=plan.target,
        action=plan.action,
        upstream_ref=pinned_ref,
        commit=plan.commit,
        dockerfile=plan.dockerfile,
        requested_build_id=plan.requested_build_id,
        fallback_tag=plan.fallback_tag,
        estimated_size_gb=plan.estimated_size_gb,
        local_tag_prefix=plan.local_tag_prefix,
        lock_path=plan.lock_path,
    )
    build_id, final_id, ca_refreshed = _execute_pull_and_gate(
        plan=pinned_plan,
        rec=rec,
        recipes=recipes,
        project_root=proj,
        data_dir=ddir,
        docker_bin=docker_cmd,
        docker_exe=docker_exe,
        env=environ,
    )
    print(
        f"✓ updated {recipe} to {build_id} ({final_id}, "
        f"ca_refreshed={str(ca_refreshed).lower()}, "
        f"tag={rec['local_tag_prefix']}:{build_id})"
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-build.sh engine",
        description="List, build, and update local engine images.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    list_p = sub.add_parser("list", help="List engine recipes and local build state.")
    list_p.add_argument("--json", action="store_true", help="Emit JSON summary.")

    build_p = sub.add_parser("build", help="Pull or build a supported engine recipe.")
    build_p.add_argument("recipe", help="Recipe name from config/engines.json.")
    build_p.add_argument(
        "--build",
        dest="build_target",
        default=None,
        help="Target channel or build id: tested, latest, b<N>, or commit SHA.",
    )
    build_p.add_argument("--yes", action="store_true", help="Confirm network/Docker mutations.")
    build_p.add_argument("--plan", action="store_true", help="Print plan offline and exit 0.")

    upd_p = sub.add_parser("update", help="Update a supported engine recipe from upstream.")
    upd_p.add_argument("recipe", help="Recipe name from config/engines.json.")
    upd_p.add_argument("--yes", action="store_true", help="Confirm network/Docker mutations.")
    upd_p.add_argument("--plan", action="store_true", help="Print plan offline and exit 0.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        if args.subcommand == "list":
            summary = list_engines()
            if args.json:
                print(json.dumps(summary, indent=2))
            else:
                print(_format_list_human(summary))
            return 0
        if args.subcommand == "build":
            return run_build(
                args.recipe,
                build_arg=args.build_target,
                yes=args.yes,
                plan_only=args.plan,
            )
        if args.subcommand == "update":
            return run_update(
                args.recipe,
                yes=args.yes,
                plan_only=args.plan,
            )
        return 2
    except (EngineBuildError, engine_state.EngineStateError) as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
