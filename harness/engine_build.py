#!/usr/bin/env python3
"""Build, pull, verify, and list llama-vulkan, llama-sycl, vllm,
vllm-exl3, sglang, and a host checkout of strata.

Image pulls are digest-only, source builds pin external bases, the CA gate
runs before an image recipe changes engines.lock.json, and strata checks
its checkout and archive on the host without Docker.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
import copy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import hmac
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

HARNESS = Path(__file__).resolve().parent
if str(HARNESS) not in sys.path:
    sys.path.insert(0, str(HARNESS))

import engine_state  # noqa: E402

SUPPORTED_BUILD_RECIPES = {
    "llama-vulkan",
    "llama-sycl",
    "vllm",
    "vllm-exl3",
    "sglang",
    "strata",
}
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
# SHA-256 is updated in 1 MiB reads. The engine archive is refused past 1 GiB
# so a wrong URL cannot fill the disk before the digest is checked.
_HASH_CHUNK_BYTES = 1024 * 1024
_MAX_ENGINE_ASSET_BYTES = 1024 * 1024 * 1024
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
    local_tag_prefix: str | None
    lock_path: Path
    base_ref: str | None = None
    offload_commit: str | None = None
    offload_repo: str | None = None
    sycl_target: str | None = None
    asset_url: str | None = None
    asset_sha256: str | None = None
    install_dir: str | None = None
    host_note: str | None = None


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


def _clone_pinned_commit(
    git_exe: str,
    repo_url: str,
    commit: str,
    src_dir: Path,
    env: Mapping[str, str],
) -> str:
    """Clone `repo_url`, detach `commit`, and return the full lowercase HEAD.

    A missing commit is fetched at `--depth 1` from FETCH_HEAD, and HEAD must
    start with the requested commit so a moved branch cannot substitute.
    """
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
            raise EngineBuildError(f"git fetch origin {commit} failed: {detail}")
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
            raise EngineBuildError(f"git checkout --detach {commit} failed: {detail}")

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
    return head_sha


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
        head_sha = _clone_pinned_commit(git_exe, repo_url, commit, src_dir, env)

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


# Upstream qwen-serve lays the offload sources in this subdirectory. The name is
# theirs; this recipe does not treat it as a card id.
_QWEN_OFFLOAD_REL = "qwen3.8-flash-next/b70-offload"
_ONEAPI_PROBE_PREFIX = (
    "if [ -f /opt/intel/oneapi/setvars.sh ]; then "
    "source /opt/intel/oneapi/setvars.sh --force >/dev/null || exit 1; "
    "fi; "
)
_VLLM_EXL3_PROBE = (
    _ONEAPI_PROBE_PREFIX
    + "exec python3 -c \"import vllm, exl3xpu; "
    + "print(getattr(vllm, '__version__', ''))\""
)
_SGLANG_PROBE = (
    _ONEAPI_PROBE_PREFIX
    + "exec python3 -c \"import sglang; print(getattr(sglang, '__version__', ''))\""
)
# Host files compose/b70-sglang.yaml bind-mounts. The .so entries are build outputs.
_SGLANG_OVERLAY: tuple[tuple[str, str, bool], ...] = (
    ("A770B_SGLANG_PLUGIN", "sglang_plugin.py", False),
    ("A770B_SGLANG_NVTIER", "nvtier.py", False),
    ("A770B_SGLANG_MOE_PY", "moe_offload.py", False),
    ("A770B_SGLANG_MOE_SO", "_moe_a8.so", False),
    ("A770B_SGLANG_QSA_SO", "qsa_row_sycl.so", False),
    ("A770B_SGLANG_HC", "n107-hc", True),
    ("A770B_SGLANG_N107QSA", "n107-qsa", True),
    ("A770B_SGLANG_QSA_BASE", "qsa_xpu_base.py", False),
    ("A770B_SGLANG_QSA_OVERLAY", "qsa_xpu.py", False),
)
_OFFLOAD_SOURCE_FILES = (
    "plugin/sglang_plugin.tier.py",
    "plugin/exl3xpu/nvtier.py",
    "plugin/exl3xpu/moe_offload.py",
    "plugin/exl3xpu/exact_miss.py",
    "kernels/moe-a8/build.sh",
    "kernels/n107-qsa/csrc/build_sycl.sh",
    "kernels/n107-qsa/qsa_xpu_base.py",
    "kernels/n107-qsa/qsa_xpu_overlay.py",
)
_OFFLOAD_SOURCE_DIRS = ("kernels/n107-hc", "kernels/n107-qsa")
# build_*.sh live under xpu/scripts: the image runs them after `cd xpu`, and
# each script does `cd "$(dirname "$0")/.."` so csrc/ and exl3xpu/ sit beside it.
# core/ and xpu/ pyproject.toml are what `pip install -e core -e xpu` installs.
_TRELLIS_SOURCE_FILES = (
    "xpu/scripts/build_ext.sh",
    "xpu/scripts/build_moe.sh",
    "xpu/scripts/build_ngram_nvme.sh",
    "xpu/exl3xpu/qsa_xpu.py",
    "core/pyproject.toml",
    "xpu/pyproject.toml",
)


def _need_str(mapping: Mapping[str, Any], key: str, where: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val.strip():
        raise EngineBuildError(f"{where}.{key} is missing or empty")
    return val


def _commit_matches(found: Any, expected: Any) -> bool:
    """True when two commit strings are equal or one is a prefix of the other."""
    if not isinstance(found, str) or not isinstance(expected, str):
        return False
    got, want = found.lower(), expected.lower()
    if not got or not want:
        return False
    return got.startswith(want) or want.startswith(got)


def _validated_sycl_target(explicit: str | None, env: Mapping[str, str]) -> str:
    """Return the SYCL target for the sparse-attention kernel only.

    moe-a8/build.sh pins spir64 itself. This value is N108_TARGETS for
    kernels/n107-qsa/csrc/build_sycl.sh and must not name a card.
    """
    if explicit is not None:
        raw = explicit
    else:
        raw = env.get("A770B_SGLANG_SYCL_TARGET") or "spir64"
    if not isinstance(raw, str) or not engine_state.SYCL_TARGET_RE.fullmatch(raw):
        raise EngineBuildError(
            f"invalid SYCL target {raw!r} "
            f"(must match {engine_state.SYCL_TARGET_RE.pattern}; default spir64). "
            "It is passed only as N108_TARGETS to "
            "kernels/n107-qsa/csrc/build_sycl.sh"
        )
    return raw


def _apply_sycl_target(
    recipe: str,
    plan: BuildPlan,
    explicit: str | None,
    env: Mapping[str, str],
) -> BuildPlan:
    if recipe != "sglang":
        return plan
    return replace(plan, sycl_target=_validated_sycl_target(explicit, env))


def _git_exe(env: Mapping[str, str]) -> str:
    git_exe = _resolve_executable("git", env)
    if git_exe is None:
        raise EngineBuildError(
            "git executable is required for pinned-commit source builds"
        )
    return git_exe


def _git_ls_remote_head(git_exe: str, repo_url: str, env: Mapping[str, str]) -> str:
    res = _run(
        [git_exe, *GIT_SAFE_FLAGS, "ls-remote", repo_url, "HEAD"],
        env=env,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise EngineBuildError(f"git ls-remote {repo_url} HEAD failed: {detail}")
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    if not lines:
        raise EngineBuildError(f"git ls-remote {repo_url} HEAD returned no commit")
    sha = lines[0].split()[0].strip().lower()
    if not COMMIT_RE.fullmatch(sha):
        raise EngineBuildError(f"git ls-remote HEAD is not a commit: {sha!r}")
    return sha


def _mapped_base_ref(
    ref: str,
    base_image: str,
    base_tag: str,
    pinned_ref: str,
) -> str | None:
    """Map the catalog base tag, or the bare name, onto the pinned digest."""
    if ref == f"{base_image}:{base_tag}" or ref == base_image:
        return pinned_ref
    return None


def _base_resolve_fn(
    base_image: str,
    base_tag: str,
    pinned_digest: str,
    docker_exe: str,
) -> Callable[[str], str]:
    if not isinstance(pinned_digest, str) or not pinned_digest.startswith("sha256:"):
        raise EngineBuildError(
            f"base digest must be sha256:<64-hex>, got {pinned_digest!r}"
        )
    pinned_ref = f"{base_image}@{pinned_digest}"
    if not PINNED_REF_RE.fullmatch(pinned_ref):
        raise EngineBuildError(f"invalid pinned base {pinned_ref!r}")

    def resolve(ref: str) -> str:
        mapped = _mapped_base_ref(ref, base_image, base_tag, pinned_ref)
        if mapped is not None:
            return mapped
        return resolve_manifest_digest(ref, docker_bin=docker_exe)

    return resolve


def _probe_python(docker_exe: str, image_id: str, script: str, label: str) -> str | None:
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
            script,
        ]
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise EngineBuildError(
            f"offline version probe failed for {label} ({image_id}): {detail}"
        )
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    return lines[-1] if lines else None


def _require_rel_paths(
    root: Path,
    label: str,
    files: tuple[str, ...],
    dirs: tuple[str, ...] = (),
) -> None:
    for rel in files:
        if not (root / rel).is_file():
            raise EngineBuildError(f"{label} is missing {rel}")
    for rel in dirs:
        if not (root / rel).is_dir():
            raise EngineBuildError(f"{label} is missing directory {rel}")


def _dockerfile_in_tree(src_dir: Path, df_rel: str) -> Path:
    df_path = (src_dir / df_rel).resolve()
    src_resolved = src_dir.resolve()
    if df_path != src_resolved and src_resolved not in df_path.parents:
        raise EngineBuildError(f"dockerfile path escapes source tree: {df_rel!r}")
    if not df_path.is_file():
        raise EngineBuildError(f"dockerfile not found in source tree: {df_rel!r}")
    return df_path


def _drop_git_metadata(src_dir: Path) -> None:
    """Remove `.git` after the commit check so the image build cannot fetch."""
    git_dir = src_dir / ".git"
    if git_dir.is_symlink():
        raise EngineBuildError(f"refusing symlinked git metadata {git_dir}")
    if git_dir.is_dir():
        shutil.rmtree(git_dir)
    elif git_dir.exists():
        git_dir.unlink()


def _lexical_abs(path: Path) -> Path:
    """Absolute form of `path` that does not resolve symlinks."""
    return Path(os.path.abspath(os.fspath(path)))


def _refuse_symlink_chain(path: Path, data_dir: Path, label: str) -> None:
    """Refuse a symlink on any component from `data_dir` down to `path`.

    Existing directories are checked too. Stopping at the first real directory
    would miss a symlinked data directory above an engine tree that is already
    there. A symlink above the data directory is the operator's layout and is
    not examined, so the install stays inside the directory they named.
    """
    root = _lexical_abs(data_dir)
    target = _lexical_abs(path)
    if target != root and root not in target.parents:
        raise EngineBuildError(
            f"{label} {path} is outside the data directory {data_dir}"
        )
    current = root
    while True:
        if current.is_symlink():
            raise EngineBuildError(
                f"refusing symlinked {label} ({current}); "
                "a redirected path would publish outside the data directory"
            )
        if current == target:
            return
        current = current / target.relative_to(current).parts[0]


def _mkdir_no_follow(path: Path, data_dir: Path, label: str) -> None:
    """Create `path` without following a symlink at or below `data_dir`.

    Parents above the data directory are the operator's layout, including a
    symlink, so the data directory itself can be a real directory there.
    """
    root = _lexical_abs(data_dir)
    target = _lexical_abs(path)
    under = target == root or root in target.parents
    if under:
        _refuse_symlink_chain(path, data_dir, label)
    if path.exists():
        if path.is_symlink() and not under:
            if not path.is_dir():
                raise EngineBuildError(
                    f"{label} exists and is not a directory: {path}"
                )
            return
        if path.is_symlink() or not path.is_dir():
            raise EngineBuildError(
                f"{label} exists and is not a directory: {path}"
            )
        return
    parent = path.parent
    if parent != path:
        _mkdir_no_follow(parent, data_dir, f"parent of {label}")
    path.mkdir()


def _promote_staged_dir(stage: Path, final: Path, label: str) -> Path | None:
    """Move `final` aside and put `stage` in its place, keeping the old tree.

    The caller deletes the previous directory only after the new tree is
    recorded. Until then a failed venv, probe, or lock write can put it back,
    so a half-built install does not replace a working one.
    """
    if final.is_symlink():
        raise EngineBuildError(f"refusing symlinked {label} {final}")
    if final.exists() and not final.is_dir():
        raise EngineBuildError(f"{label} is not a directory: {final}")
    old: Path | None = None
    try:
        if final.exists():
            old = final.parent / f".old-{os.getpid()}-{final.name}"
            if old.is_symlink() or (old.exists() and not old.is_dir()):
                raise EngineBuildError(f"refusing unexpected previous {label} {old}")
            if old.exists():
                shutil.rmtree(old)
            os.rename(final, old)
        os.rename(stage, final)
    except BaseException:
        if old is not None and old.exists() and not final.exists():
            os.rename(old, final)
        raise
    return old


def _restore_replaced_dir(final: Path, previous: Path | None) -> None:
    """Delete the half-built `final` and rename `previous` back onto it.

    `previous` stays untouched until this runs, including on interrupt, so
    the earlier install returns exactly as it was.
    """
    if final.is_symlink() or (final.exists() and not final.is_dir()):
        raise EngineBuildError(
            f"refusing to restore {final}: the new path is not a directory"
        )
    if final.exists():
        shutil.rmtree(final)
    if previous is None:
        return
    if previous.is_symlink() or not previous.is_dir():
        raise EngineBuildError(f"refusing unexpected previous install {previous}")
    os.rename(previous, final)


def _discard_replaced_dir(previous: Path | None) -> None:
    """Remove the previous directory after the new tree has been recorded."""
    if previous is None:
        return
    if previous.is_symlink():
        raise EngineBuildError(f"refusing symlinked previous install {previous}")
    if previous.exists():
        shutil.rmtree(previous)


def _run_docker_build(
    docker_exe: str,
    env: Mapping[str, str],
    *,
    dockerfile_text: str,
    context: Path,
    raw_tag: str,
    resolve_fn: Callable[[str], str],
    build_args: list[str] | None = None,
) -> str:
    """Pin external bases, build `raw_tag`, and return its image id."""
    pinned_text, _stages = pin_dockerfile_bases_with_stages(
        dockerfile_text, resolve_fn
    )
    fd, name = tempfile.mkstemp(prefix="a770b-pinned-", suffix=".Dockerfile")
    os.close(fd)
    pinned_df = Path(name)
    try:
        pinned_df.write_text(pinned_text, encoding="utf-8")
        cmd = [docker_exe, "build", "-f", str(pinned_df)]
        for arg in build_args or []:
            cmd.extend(["--build-arg", arg])
        cmd.extend(["-t", raw_tag, str(context)])
        build_res = _run(cmd, env=env)
        if build_res.returncode != 0:
            detail = (build_res.stderr or build_res.stdout).strip()
            raise EngineBuildError(f"docker build failed: {detail}")
    finally:
        pinned_df.unlink(missing_ok=True)
    image_id = _inspect_image_id(docker_exe, raw_tag)
    if not image_id:
        _run([docker_exe, "rmi", raw_tag])
        raise EngineBuildError(
            f"source build {raw_tag} did not inspect to a valid sha256 image id"
        )
    return image_id


def _sglang_dockerfile(pinned_from: str) -> str:
    """One image: trellis-serve on the digest-pinned base, then the offload kernels.

    The cloned trees are copied in. The image build does not git-fetch them.
    It does run apt-get and an unhashed pip install, which download packages.
    `--sycl-target` is N108_TARGETS for build_sycl.sh only, moe-a8/build.sh
    keeps spir64, and Compose sets the environment, so this file has no
    entrypoint. After the plugin files are copied, one process loads
    `_moe_a8.so` through `EXL3_MOE_LIB` and `qsa_row_sycl.so`, then imports
    `exl3xpu.nvtier`. That process sets every `EXL3_NVTIER_*` value from the
    upstream image environment on that step: `EXL3_NVTIER`,
    `EXL3_NVTIER_STORE`, `EXL3_NVTIER_LAYERS`, `EXL3_NVTIER_PRIOR`,
    `EXL3_NVTIER_SVM_PREFETCH`, `EXL3_NVTIER_STAGE`, `EXL3_NVTIER_NO_VICTIM`,
    `EXL3_NVTIER_ASYNC`, `EXL3_NVTIER_STAGE_PROF`, `EXL3_NVTIER_PREFILL_M`,
    `EXL3_NVTIER_KERNEL_PREFILL_M`, `EXL3_NVTIER_PROF_EVERY` and
    `EXL3_NVTIER_FILL_THREADS`. `EXL3_NVTIER_ASYNC` selects the step method
    the check asserts. `MOE_EXACT=1` builds `_moe_a8x.so` for the
    exact-miss path (`EXL3_EXACT_MISS`). No full build of this recipe has
    been run.
    """
    if not PINNED_REF_RE.fullmatch(pinned_from):
        raise EngineBuildError(f"sglang base is not digest-pinned: {pinned_from!r}")
    offload = _QWEN_OFFLOAD_REL
    return "\n".join(
        (
            f"FROM {pinned_from}",
            'SHELL ["/bin/bash", "-o", "pipefail", "-c"]',
            "COPY trellis-serve /opt/trellis-serve",
            f"COPY qwen-serve/{offload} /opt/qwen-b70",
            "RUN apt-get update \\",
            " && apt-get install -y --no-install-recommends libavutil58 libavcodec60 \\",
            "      libavformat60 libavdevice60 libavfilter9 libswscale7 libswresample4 \\",
            " && rm -rf /var/lib/apt/lists/* \\",
            " && python3 -c \"import torchcodec.decoders; print('torchcodec loads FFmpeg')\"",
            "RUN pip install --no-deps onednn==2026.0.0 onednn-devel==2026.0.0",
            "RUN cd /opt/trellis-serve/xpu \\",
            " && X=/opt/trellis-serve/xpu/exl3xpu \\",
            " && EXL3_DNNL_DIR=\"$(python3 -c 'import sys; print(sys.prefix)')\" \\",
            "      EXL3_OUT=$X/_C_sgl.so bash scripts/build_ext.sh \\",
            " && EXL3_MOE_OUT=$X/_moe_sgl.so bash scripts/build_moe.sh \\",
            " && sed -i 's/-march=native/-march=x86-64-v3 -mclflushopt/' \\",
            "      scripts/build_ngram_nvme.sh \\",
            " && bash scripts/build_ngram_nvme.sh \\",
            " && test -s $X/_C_sgl.so && test -s $X/_moe_sgl.so \\",
            " && test -s $X/exl3xpu_ngram_nvme.so \\",
            " && (readelf -d $X/_C_sgl.so | grep -q 'libdnnl.so' \\",
            "      || { echo \"_C_sgl.so built without oneDNN\"; exit 1; })",
            "RUN cd /opt/trellis-serve \\",
            " && pip install --no-deps --no-build-isolation -e core -e xpu \\",
            " && python3 -c \"from importlib.metadata import entry_points as e; \\",
            "assert any(x.name == 'exl3xpu' for x in e(group='sglang.srt.plugins')); \\",
            "print('exl3xpu sglang plugin registered')\"",
            "ENV EXL3_LIB=/opt/trellis-serve/xpu/exl3xpu/_C_sgl.so \\",
            "    EXL3_MOE_LIB=/opt/trellis-serve/xpu/exl3xpu/_moe_sgl.so \\",
            "    TORCHINDUCTOR_COMPILE_THREADS=1",
            "RUN python3 -c \"import os, torch, importlib.util as u; \\",
            "torch.ops.load_library(os.environ['EXL3_LIB']); \\",
            "torch.ops.load_library(os.environ['EXL3_MOE_LIB']); \\",
            "p='/opt/trellis-serve/xpu/exl3xpu/exl3xpu_ngram_nvme.so'; \\",
            "s=u.spec_from_file_location('exl3xpu_ngram_nvme', p); \\",
            "s.loader.exec_module(u.module_from_spec(s)); \\",
            "print('exl3xpu libraries load')\"",
            "RUN bash /opt/qwen-b70/kernels/moe-a8/build.sh \\",
            " && test -s /opt/qwen-b70/kernels/moe-a8/_moe_a8.so \\",
            " && MOE_EXACT=1 bash /opt/qwen-b70/kernels/moe-a8/build.sh \\",
            " && test -s /opt/qwen-b70/kernels/moe-a8/_moe_a8x.so",
            "ARG SYCL_TARGET=spir64",
            "RUN N108_TARGETS=\"${SYCL_TARGET}\" \\",
            "      bash /opt/qwen-b70/kernels/n107-qsa/csrc/build_sycl.sh \\",
            " && test -s /opt/qwen-b70/kernels/n107-qsa/build/qsa_row_sycl.so",
            "RUN P=/opt/trellis-serve/xpu/exl3xpu \\",
            " && cp /opt/qwen-b70/plugin/sglang_plugin.tier.py $P/sglang_plugin.py \\",
            " && cp /opt/qwen-b70/plugin/exl3xpu/nvtier.py $P/nvtier.py \\",
            " && cp /opt/qwen-b70/plugin/exl3xpu/exact_miss.py $P/exact_miss.py \\",
            " && cp $P/qsa_xpu.py $P/qsa_xpu_stock.py \\",
            " && cp /opt/qwen-b70/kernels/n107-qsa/qsa_xpu_base.py $P/qsa_xpu_base.py \\",
            " && cp /opt/qwen-b70/kernels/n107-qsa/qsa_xpu_overlay.py $P/qsa_xpu.py",
            "RUN EXL3_MOE_LIB=/opt/qwen-b70/kernels/moe-a8/_moe_a8.so \\",
            "    EXL3_NVTIER=1 \\",
            "    EXL3_NVTIER_STORE=/nvx/qwen_experts.bin \\",
            "    EXL3_NVTIER_LAYERS=48 \\",
            "    EXL3_NVTIER_PRIOR=/opt/qwen-b70/serve/qwen_expert_prior.json \\",
            "    EXL3_NVTIER_SVM_PREFETCH=1 \\",
            "    EXL3_NVTIER_STAGE=1 \\",
            "    EXL3_NVTIER_NO_VICTIM=0 \\",
            "    EXL3_NVTIER_ASYNC=1 \\",
            "    EXL3_NVTIER_STAGE_PROF=0 \\",
            "    EXL3_NVTIER_PREFILL_M=5 \\",
            "    EXL3_NVTIER_KERNEL_PREFILL_M=5 \\",
            "    EXL3_NVTIER_PROF_EVERY=48 \\",
            "    EXL3_NVTIER_FILL_THREADS=32 \\",
            "    python3 -c \"import os, torch; \\",
            "torch.ops.load_library(os.environ['EXL3_MOE_LIB']); \\",
            "torch.ops.load_library("
            "'/opt/qwen-b70/kernels/n107-qsa/build/qsa_row_sycl.so'); \\",
            "import exl3xpu.nvtier as n; \\",
            "assert hasattr(n.NvTierAsync, 'step') and \\",
            "n.NvTierAsync.step.__name__ == '_async_step_admit'; \\",
            "print('qwen-b70 libraries load, nvtier N130 installed')\"",
            "RUN mkdir -p /opt/sglang-overlay/n107-hc /opt/sglang-overlay/n107-qsa \\",
            " && cp /opt/qwen-b70/plugin/sglang_plugin.tier.py \\",
            "      /opt/sglang-overlay/sglang_plugin.py \\",
            " && cp /opt/qwen-b70/plugin/exl3xpu/nvtier.py /opt/sglang-overlay/nvtier.py \\",
            " && cp /opt/qwen-b70/plugin/exl3xpu/moe_offload.py \\",
            "      /opt/sglang-overlay/moe_offload.py \\",
            " && cp /opt/qwen-b70/kernels/moe-a8/_moe_a8.so /opt/sglang-overlay/_moe_a8.so \\",
            " && cp /opt/qwen-b70/kernels/n107-qsa/build/qsa_row_sycl.so \\",
            "      /opt/sglang-overlay/qsa_row_sycl.so \\",
            " && cp -a /opt/qwen-b70/kernels/n107-hc/. /opt/sglang-overlay/n107-hc/ \\",
            " && cp -a /opt/qwen-b70/kernels/n107-qsa/. /opt/sglang-overlay/n107-qsa/ \\",
            " && cp /opt/qwen-b70/kernels/n107-qsa/qsa_xpu_base.py \\",
            "      /opt/sglang-overlay/qsa_xpu_base.py \\",
            " && cp /opt/qwen-b70/kernels/n107-qsa/qsa_xpu_overlay.py \\",
            "      /opt/sglang-overlay/qsa_xpu.py",
            "",
        )
    )


def _plan_common(
    rec: Mapping[str, Any],
    *,
    subcommand: str,
    recipe: str,
    channel: str,
    target: str,
    action: str,
    upstream_ref: str,
    commit: str | None,
    requested_build_id: str | None,
    data_dir: Path,
    base_ref: str | None = None,
    dockerfile: str | None = None,
    offload_commit: str | None = None,
    offload_repo: str | None = None,
    fallback_tag: str | None = None,
) -> BuildPlan:
    return BuildPlan(
        subcommand=subcommand,
        recipe=recipe,
        channel=channel,
        target=target,
        action=action,
        upstream_ref=upstream_ref,
        commit=commit,
        dockerfile=dockerfile,
        requested_build_id=requested_build_id,
        fallback_tag=fallback_tag,
        estimated_size_gb=rec.get("estimated_size_gb"),
        local_tag_prefix=rec["local_tag_prefix"],
        lock_path=data_dir / "engines.lock.json",
        base_ref=base_ref,
        offload_commit=offload_commit,
        offload_repo=offload_repo,
    )


def _plan_vllm_exl3(
    recipe: str,
    rec: Mapping[str, Any],
    *,
    build_arg: str | None,
    data_dir: Path,
    subcommand: str,
) -> BuildPlan:
    upstream = rec["upstream"]
    base_image = _need_str(upstream, "base_image", "upstream")
    base_tag = _need_str(upstream, "base_tag", "upstream")
    base_digest = _need_str(upstream, "base_digest", "upstream")
    tested_commit = _need_str(upstream, "commit", "upstream")
    dockerfile = _need_str(upstream, "dockerfile", "upstream")
    default_tested = _need_str(rec, "default_tested", recipe)
    repo = _source_repo_url(upstream)
    pinned_base = f"{base_image}@{base_digest}"
    tested_action = "source build from pinned commit"
    if subcommand == "update":
        tested_action += " (no-op when the active build matches these pins)"

    if build_arg is None or build_arg in ("tested", default_tested):
        return _plan_common(
            rec,
            subcommand=subcommand,
            recipe=recipe,
            channel="tested",
            target=default_tested,
            action=tested_action,
            upstream_ref=repo,
            commit=tested_commit,
            requested_build_id=default_tested,
            data_dir=data_dir,
            base_ref=pinned_base,
            dockerfile=dockerfile,
            fallback_tag=base_tag,
        )
    if build_arg == "latest":
        return _plan_common(
            rec,
            subcommand=subcommand,
            recipe=recipe,
            channel="latest",
            target="latest",
            action=(
                "resolve HEAD, then source build from the Dockerfile's "
                "pinned final FROM"
            ),
            upstream_ref=repo,
            commit=None,
            requested_build_id=None,
            data_dir=data_dir,
            base_ref=_VLLM_EXL3_FROM_PLAN,
            dockerfile=dockerfile,
            fallback_tag=base_tag,
        )
    if COMMIT_RE.fullmatch(build_arg):
        if _commit_matches(build_arg, tested_commit):
            build_id = default_tested
        else:
            build_id = f"{base_tag}-{build_arg[:7].lower()}"
        return _plan_common(
            rec,
            subcommand=subcommand,
            recipe=recipe,
            channel="byo",
            target=build_id,
            action="source build from pinned commit",
            upstream_ref=repo,
            commit=build_arg,
            requested_build_id=build_id,
            data_dir=data_dir,
            base_ref=_VLLM_EXL3_FROM_PLAN,
            dockerfile=dockerfile,
            fallback_tag=base_tag,
        )
    raise EngineBuildError(
        f"invalid --build {build_arg!r} for {recipe} "
        f"(use tested, latest, {default_tested}, or a commit)"
    )


def _plan_sglang(
    recipe: str,
    rec: Mapping[str, Any],
    *,
    build_arg: str | None,
    data_dir: Path,
    subcommand: str,
) -> BuildPlan:
    upstream = rec["upstream"]
    base_image = _need_str(upstream, "base_image", "upstream")
    base_tag = _need_str(upstream, "base_tag", "upstream")
    base_digest = _need_str(upstream, "base_digest", "upstream")
    plugin_commit = _need_str(upstream, "plugin_commit", "upstream")
    offload_commit = _need_str(upstream, "offload_commit", "upstream")
    default_tested = _need_str(rec, "default_tested", recipe)
    plugin_repo = _repo_url(_need_str(upstream, "plugin_repo", "upstream"))
    offload_repo = _repo_url(_need_str(upstream, "offload_repo", "upstream"))
    pinned_base = f"{base_image}@{base_digest}"
    tested_action = "source build from pinned commit"
    if subcommand == "update":
        tested_action += " (no-op when the active build matches these pins)"

    if build_arg is None or build_arg in ("tested", default_tested):
        return _plan_common(
            rec,
            subcommand=subcommand,
            recipe=recipe,
            channel="tested",
            target=default_tested,
            action=tested_action,
            upstream_ref=plugin_repo,
            commit=plugin_commit,
            requested_build_id=default_tested,
            data_dir=data_dir,
            base_ref=pinned_base,
            offload_commit=offload_commit,
            offload_repo=offload_repo,
            fallback_tag=base_tag,
        )
    if build_arg == "latest":
        return _plan_common(
            rec,
            subcommand=subcommand,
            recipe=recipe,
            channel="latest",
            target="latest",
            action="resolve HEAD and base digest, then source build",
            upstream_ref=plugin_repo,
            commit=None,
            requested_build_id=None,
            data_dir=data_dir,
            base_ref=f"{base_image}:{base_tag}",
            offload_repo=offload_repo,
            fallback_tag=base_tag,
        )
    if COMMIT_RE.fullmatch(build_arg):
        build_id = f"{base_tag}-{build_arg[:7].lower()}"
        return _plan_common(
            rec,
            subcommand=subcommand,
            recipe=recipe,
            channel="byo",
            target=build_id,
            action="source build from pinned commit",
            upstream_ref=plugin_repo,
            commit=build_arg,
            requested_build_id=build_id,
            data_dir=data_dir,
            base_ref=pinned_base,
            offload_commit=offload_commit,
            offload_repo=offload_repo,
            fallback_tag=base_tag,
        )
    raise EngineBuildError(
        f"invalid --build {build_arg!r} for {recipe} "
        f"(use tested, latest, {default_tested}, or a commit)"
    )


def _finish_probed_image(
    *,
    docker_exe: str,
    raw_tag: str,
    image_id: str,
    probe: str,
    label: str,
    project_root: Path,
    data_dir: Path,
    docker_bin: str,
    backend: str,
    image_var: str,
    local_tag: str,
    env: Mapping[str, str],
) -> tuple[str, bool, str | None]:
    """Probe offline, then CA-gate. A failed probe removes `raw_tag`."""
    try:
        version = _probe_python(docker_exe, image_id, probe, label)
    except Exception:
        _run([docker_exe, "rmi", raw_tag])
        raise
    final_id, ca_refreshed = _run_ca_gate_and_refresh(
        project_root=project_root,
        data_dir=data_dir,
        docker_bin=docker_bin,
        docker_exe=docker_exe,
        backend=backend,
        image_var=image_var,
        candidate_id=image_id,
        base_ref=raw_tag,
        local_tag=local_tag,
        raw_tag=raw_tag,
        env=env,
    )
    return final_id, ca_refreshed, version


def _print_built(
    plan: BuildPlan,
    build_id: str,
    final_id: str,
    ca_refreshed: bool,
    local_tag: str,
) -> None:
    verb = "updated" if plan.subcommand == "update" else "built"
    print(
        f"✓ {verb} {plan.recipe} {build_id} ({final_id}, "
        f"ca_refreshed={str(ca_refreshed).lower()}, tag={local_tag})"
    )


# Shown for --build latest and --build <commit>: the digest is read from the
# cloned Dockerfile's final FROM, which may not be the catalog pin.
_VLLM_EXL3_FROM_PLAN = (
    "final external FROM in the cloned Dockerfile "
    "(an already-pinned FROM is not rewritten)"
)


def _final_stage_base_digest(dockerfile_text: str) -> str:
    """Digest of the external image the final stage is built FROM.

    A named stage is followed back to its external FROM. This reads the
    Dockerfile docker build receives, so an already-pinned FROM is kept.
    """
    stages: dict[str, str] = {}
    last_ref: str | None = None
    for is_instr, chunk in _split_dockerfile_blocks(dockerfile_text):
        if not is_instr:
            continue
        logical = _join_instruction(chunk)
        if not logical.lstrip().upper().startswith("FROM"):
            continue
        match = _FROM_LINE_RE.match(logical)
        if not match:
            raise EngineBuildError(f"malformed FROM instruction: {logical!r}")
        ref = match.group(3)
        tail = match.group(4)
        last_ref = ref
        if tail.strip():
            tail_match = _FROM_TAIL_AS_RE.match(tail)
            if not tail_match:
                raise EngineBuildError(f"malformed FROM AS clause: {logical!r}")
            stages[tail_match.group(1).lower()] = ref
    if last_ref is None:
        raise EngineBuildError("dockerfile has no FROM for the final stage")
    seen: set[str] = set()
    ref = last_ref
    while ref.lower() in stages:
        key = ref.lower()
        if key in seen:
            raise EngineBuildError(f"dockerfile stage cycle at {ref!r}")
        seen.add(key)
        ref = stages[key]
    if ref.lower() == "scratch" or not PINNED_REF_RE.fullmatch(ref):
        raise EngineBuildError(
            f"final stage base is not a pinned external image: {ref!r}"
        )
    return ref.split("@", 1)[1]


def _build_vllm_exl3(
    *,
    plan: BuildPlan,
    rec: Mapping[str, Any],
    recipes: Mapping[str, dict[str, Any]],
    project_root: Path,
    data_dir: Path,
    docker_bin: str,
    docker_exe: str,
    env: Mapping[str, str],
) -> int:
    upstream = rec["upstream"]
    base_image = _need_str(upstream, "base_image", "upstream")
    base_tag = _need_str(upstream, "base_tag", "upstream")
    dockerfile = _need_str(upstream, "dockerfile", "upstream")
    git_exe = _git_exe(env)
    # Catalog digest only rewrites a FROM that is still a tag. latest does not
    # look up the registry tag: the lock records the final stage's own FROM.
    catalog_digest = _need_str(upstream, "base_digest", "upstream")
    if plan.channel == "latest":
        commit = _git_ls_remote_head(git_exe, plan.upstream_ref, env)
        build_id = f"{base_tag}-{commit[:7]}"
    else:
        commit = plan.commit or ""
        build_id = plan.requested_build_id or ""
    if not COMMIT_RE.fullmatch(commit):
        raise EngineBuildError(f"invalid vllm-exl3 commit {commit!r}")
    if not BUILD_ID_RE.fullmatch(build_id):
        raise EngineBuildError(f"invalid vllm-exl3 build id {build_id!r}")
    raw_tag = f"{rec['local_tag_prefix']}:tmp-{os.getpid()}-raw"
    local_tag = f"{rec['local_tag_prefix']}:{build_id}"
    with tempfile.TemporaryDirectory(prefix="a770b-engine-src-") as tmpdir:
        src_dir = Path(tmpdir) / "src"
        head_sha = _clone_pinned_commit(
            git_exe, plan.upstream_ref, commit, src_dir, env
        )
        df_path = _dockerfile_in_tree(src_dir, dockerfile)
        df_text = df_path.read_text(encoding="utf-8")
        _drop_git_metadata(src_dir)
        resolve_fn = _base_resolve_fn(
            base_image, base_tag, catalog_digest, docker_exe
        )
        # Record the final stage's pinned FROM. An already-pinned line is
        # left unchanged, so a registry lookup of the tag would store a
        # digest the image was not built from.
        pinned_text = pin_dockerfile_bases(df_text, resolve_fn)
        base_digest = _final_stage_base_digest(pinned_text)
        image_id = _run_docker_build(
            docker_exe,
            env,
            dockerfile_text=pinned_text,
            context=src_dir,
            raw_tag=raw_tag,
            resolve_fn=resolve_fn,
        )
    final_id, ca_refreshed, version = _finish_probed_image(
        docker_exe=docker_exe,
        raw_tag=raw_tag,
        image_id=image_id,
        probe=_VLLM_EXL3_PROBE,
        label="vllm-exl3",
        project_root=project_root,
        data_dir=data_dir,
        docker_bin=docker_bin,
        backend=rec["backend"],
        image_var=rec["image_var"],
        local_tag=local_tag,
        env=env,
    )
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
        commit=head_sha,
        engine_version=version,
    )
    _print_built(plan, build_id, final_id, ca_refreshed, local_tag)
    print(
        "BYO remains accepted: A770B_VLLM_IMAGE overrides this build "
        "(env beats engines.lock.json)."
    )
    return 0


def _stage_sglang_overlay(
    *,
    docker_exe: str,
    data_dir: Path,
    image_id: str,
    build_id: str,
) -> tuple[str, Path | None]:
    """Copy `/opt/sglang-overlay` out of `image_id` and publish it under the data dir.

    `docker create` passes `--network=none --pull=never` and `/bin/true` so the
    copy cannot dial out, and an image with no default command still creates.
    """
    parent = data_dir / "engines" / "sglang"
    final = parent / build_id
    stage = parent / f".tmp-{os.getpid()}-{build_id}"
    _mkdir_no_follow(parent, data_dir, "engines/sglang")
    _refuse_symlink_chain(final, data_dir, "overlay directory")
    _refuse_symlink_chain(stage, data_dir, "overlay stage")
    if stage.exists():
        if stage.is_symlink() or not stage.is_dir():
            raise EngineBuildError(f"refusing unexpected overlay stage {stage}")
        shutil.rmtree(stage)
    stage.mkdir()
    previous: Path | None = None
    promoted = False
    cid = ""
    try:
        created = _run(
            [
                docker_exe,
                "create",
                "--network=none",
                "--pull=never",
                image_id,
                "/bin/true",
            ]
        )
        cid = created.stdout.strip()
        if (
            created.returncode != 0
            or not cid
            or cid.startswith("-")
            or any(ch.isspace() for ch in cid)
        ):
            detail = (created.stderr or created.stdout).strip()
            raise EngineBuildError(f"docker create {image_id} failed: {detail}")
        copied = _run(
            [docker_exe, "cp", f"{cid}:/opt/sglang-overlay/.", str(stage)]
        )
        if copied.returncode != 0:
            detail = (copied.stderr or copied.stdout).strip()
            raise EngineBuildError(f"docker cp overlay failed: {detail}")
        for _var, rel, is_dir in _SGLANG_OVERLAY:
            path = stage / rel
            if is_dir and not path.is_dir():
                raise EngineBuildError(f"overlay missing directory {rel}")
            if not is_dir and not path.is_file():
                raise EngineBuildError(f"overlay missing file {rel}")
        lines = [
            f"{var}={engine_state._sh_single_quote(str(final / rel))}"
            for var, rel, _is_dir in _SGLANG_OVERLAY
        ]
        tmp_env = stage / ".overlay.env.tmp"
        tmp_env.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp_env, stage / "overlay.env")
        # Remove the container before the rename. An interrupt during `docker
        # rm` then leaves the previous overlay in place.
        if cid:
            try:
                _run([docker_exe, "rm", "-f", cid])
            finally:
                cid = ""
        previous = _promote_staged_dir(stage, final, "overlay directory")
        promoted = True
    finally:
        if cid:
            _run([docker_exe, "rm", "-f", cid])
        if not promoted and stage.exists() and stage.is_dir() and not stage.is_symlink():
            shutil.rmtree(stage)
    return str(final), previous


def _build_sglang(
    *,
    plan: BuildPlan,
    rec: Mapping[str, Any],
    recipes: Mapping[str, dict[str, Any]],
    project_root: Path,
    data_dir: Path,
    docker_bin: str,
    docker_exe: str,
    env: Mapping[str, str],
) -> int:
    upstream = rec["upstream"]
    # Before any clone or image build, including when engines/sglang already
    # exists. A symlink from the data directory down would publish the overlay
    # outside the directory the operator named.
    _refuse_symlink_chain(
        data_dir / "engines" / "sglang", data_dir, "overlay directory"
    )
    base_image = _need_str(upstream, "base_image", "upstream")
    base_tag = _need_str(upstream, "base_tag", "upstream")
    sycl_target = plan.sycl_target or _validated_sycl_target(None, env)
    git_exe = _git_exe(env)
    if plan.channel == "latest":
        plugin_commit = _git_ls_remote_head(git_exe, plan.upstream_ref, env)
        offload_repo = plan.offload_repo or ""
        offload_commit = _git_ls_remote_head(git_exe, offload_repo, env)
        build_id = f"{base_tag}-{plugin_commit[:7]}"
    else:
        plugin_commit = plan.commit or ""
        offload_commit = plan.offload_commit or ""
        offload_repo = plan.offload_repo or ""
        build_id = plan.requested_build_id or ""
    if not COMMIT_RE.fullmatch(plugin_commit) or not COMMIT_RE.fullmatch(offload_commit):
        raise EngineBuildError(
            f"invalid sglang commits plugin={plugin_commit!r} offload={offload_commit!r}"
        )
    if not BUILD_ID_RE.fullmatch(build_id):
        raise EngineBuildError(f"invalid sglang build id {build_id!r}")
    _refuse_symlink_chain(
        data_dir / "engines" / "sglang" / build_id,
        data_dir,
        "overlay directory",
    )
    # The manifest lookup is a download, so it waits until the destination
    # path has been refused or accepted.
    if plan.channel == "latest":
        pinned = resolve_manifest_digest(
            f"{base_image}:{base_tag}", docker_bin=docker_exe
        )
        base_digest = pinned.split("@", 1)[1]
    else:
        base_digest = _need_str(upstream, "base_digest", "upstream")
    raw_tag = f"{rec['local_tag_prefix']}:tmp-{os.getpid()}-raw"
    local_tag = f"{rec['local_tag_prefix']}:{build_id}"
    pinned_from = f"{base_image}@{base_digest}"
    with tempfile.TemporaryDirectory(prefix="a770b-engine-src-") as tmpdir:
        root = Path(tmpdir)
        trellis = root / "trellis-serve"
        qwen = root / "qwen-serve"
        plugin_head = _clone_pinned_commit(
            git_exe, plan.upstream_ref, plugin_commit, trellis, env
        )
        offload_head = _clone_pinned_commit(
            git_exe, offload_repo, offload_commit, qwen, env
        )
        offload_root = qwen / _QWEN_OFFLOAD_REL
        if not offload_root.is_dir():
            raise EngineBuildError(
                f"qwen-serve checkout is missing {_QWEN_OFFLOAD_REL}"
            )
        _require_rel_paths(trellis, "trellis-serve", _TRELLIS_SOURCE_FILES)
        _require_rel_paths(
            offload_root,
            _QWEN_OFFLOAD_REL,
            _OFFLOAD_SOURCE_FILES,
            _OFFLOAD_SOURCE_DIRS,
        )
        _drop_git_metadata(trellis)
        _drop_git_metadata(qwen)
        image_id = _run_docker_build(
            docker_exe,
            env,
            dockerfile_text=_sglang_dockerfile(pinned_from),
            context=root,
            raw_tag=raw_tag,
            resolve_fn=_base_resolve_fn(base_image, base_tag, base_digest, docker_exe),
            build_args=[f"SYCL_TARGET={sycl_target}"],
        )
    final_id, ca_refreshed, version = _finish_probed_image(
        docker_exe=docker_exe,
        raw_tag=raw_tag,
        image_id=image_id,
        probe=_SGLANG_PROBE,
        label="sglang",
        project_root=project_root,
        data_dir=data_dir,
        docker_bin=docker_bin,
        backend=rec["backend"],
        image_var=rec["image_var"],
        local_tag=local_tag,
        env=env,
    )
    overlay_dir, previous_overlay = _stage_sglang_overlay(
        docker_exe=docker_exe,
        data_dir=data_dir,
        image_id=final_id,
        build_id=build_id,
    )
    # The previous overlay comes back only when this recipe's lock entry is
    # still the one from before the write. A failure after the file was
    # replaced keeps the new tree with that new entry.
    entry_before = _lock_recipe_entry(data_dir, recipes, plan.recipe)
    try:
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
            commit=plugin_head,
            engine_version=version,
            offload_commit=offload_head,
            sycl_target=sycl_target,
            overlay_dir=overlay_dir,
        )
    except BaseException:
        if _lock_recipe_entry(data_dir, recipes, plan.recipe) == entry_before:
            _restore_replaced_dir(Path(overlay_dir), previous_overlay)
        else:
            _discard_replaced_dir(previous_overlay)
        raise
    _discard_replaced_dir(previous_overlay)
    _print_built(plan, build_id, final_id, ca_refreshed, local_tag)
    print(f"Host overlay: {overlay_dir}")
    print(
        "overlay.env lists the nine A770B_SGLANG_* bindings. Nothing reads "
        "overlay.env automatically; copy those lines into the SGLang env file. "
        "overlay.env does not set A770B_SGLANG_PACK or A770B_SGLANG_TCACHE "
        "(those paths are user data)."
    )
    print(
        "BYO remains accepted: A770B_SGLANG_IMAGE overrides this build "
        "(env beats engines.lock.json)."
    )
    return 0


def _active_build(
    lock_doc: dict[str, Any] | None,
    recipe: str,
) -> dict[str, Any] | None:
    if not lock_doc:
        return None
    entry = (lock_doc.get("recipes") or {}).get(recipe) or {}
    active = entry.get("active_build")
    builds = entry.get("builds") or {}
    if not isinstance(active, str) or active not in builds:
        return None
    meta = builds[active]
    return meta if isinstance(meta, dict) else None


def _update_vllm_exl3(
    *,
    plan: BuildPlan,
    rec: Mapping[str, Any],
    recipes: Mapping[str, dict[str, Any]],
    project_root: Path,
    data_dir: Path,
    docker_bin: str,
    docker_exe: str,
    env: Mapping[str, str],
    lock_doc: dict[str, Any] | None,
) -> int:
    upstream = rec["upstream"]
    current = _active_build(lock_doc, plan.recipe)
    want_digest = upstream.get("base_digest")
    want_commit = upstream.get("commit")
    if current is not None:
        image_id = current.get("image_id")
        if (
            current.get("base_digest") == want_digest
            and _commit_matches(current.get("commit"), want_commit)
            and isinstance(image_id, str)
            and _inspect_image_id(docker_exe, image_id) is not None
        ):
            active = (lock_doc or {}).get("recipes", {}).get(plan.recipe, {}).get(
                "active_build"
            )
            print(f"✓ vllm-exl3 is already up to date ({active}, {want_digest})")
            return 0
    return _build_vllm_exl3(
        plan=plan,
        rec=rec,
        recipes=recipes,
        project_root=project_root,
        data_dir=data_dir,
        docker_bin=docker_bin,
        docker_exe=docker_exe,
        env=env,
    )


def _update_sglang(
    *,
    plan: BuildPlan,
    rec: Mapping[str, Any],
    recipes: Mapping[str, dict[str, Any]],
    project_root: Path,
    data_dir: Path,
    docker_bin: str,
    docker_exe: str,
    env: Mapping[str, str],
    lock_doc: dict[str, Any] | None,
) -> int:
    upstream = rec["upstream"]
    current = _active_build(lock_doc, plan.recipe)
    want_digest = upstream.get("base_digest")
    overlay = current.get("overlay_dir") if current else None
    image_id = current.get("image_id") if current else None
    if (
        current is not None
        and current.get("base_digest") == want_digest
        and _commit_matches(current.get("commit"), upstream.get("plugin_commit"))
        and _commit_matches(current.get("offload_commit"), upstream.get("offload_commit"))
        and current.get("sycl_target") == plan.sycl_target
        and isinstance(overlay, str)
        and Path(overlay).is_dir()
        and isinstance(image_id, str)
        and _inspect_image_id(docker_exe, image_id) is not None
    ):
        active = (lock_doc or {}).get("recipes", {}).get(plan.recipe, {}).get(
            "active_build"
        )
        print(f"✓ sglang is already up to date ({active}, {want_digest})")
        return 0
    return _build_sglang(
        plan=plan,
        rec=rec,
        recipes=recipes,
        project_root=project_root,
        data_dir=data_dir,
        docker_bin=docker_bin,
        docker_exe=docker_exe,
        env=env,
    )


def _host_requirements_note(rec: Mapping[str, Any]) -> str:
    """Join catalog host requirements, which name the Level Zero packages."""
    reqs = rec.get("host_requirements")
    if isinstance(reqs, list):
        text = "; ".join(item for item in reqs if isinstance(item, str) and item.strip())
        if text:
            return text
    return "Host Intel Level Zero runtime (libze1, libze-intel-gpu1)"


def _resolve_strata_pin(
    rec: Mapping[str, Any], build_arg: str | None
) -> tuple[str, dict[str, Any]]:
    """Resolve a requested Strata build against upstream and tested_builds."""
    upstream = rec["upstream"]
    up_ver = _need_str(upstream, "version", "upstream")
    up_commit = _need_str(upstream, "commit", "upstream")
    default_tested = _need_str(rec, "default_tested", "strata")
    if build_arg in (None, "tested", default_tested, up_ver) or (
        isinstance(build_arg, str) and build_arg.lower() == up_commit.lower()
    ):
        return up_ver, dict(upstream)
    tested_builds = rec.get("tested_builds")
    if isinstance(tested_builds, dict) and isinstance(build_arg, str) and build_arg:
        for bid, bmeta in tested_builds.items():
            if not isinstance(bmeta, dict):
                continue
            raw_commit = bmeta.get("commit")
            if build_arg == bid or (
                isinstance(raw_commit, str)
                and raw_commit
                and build_arg.lower() == raw_commit.lower()
            ):
                repo = _need_str(upstream, "repo", "upstream")
                resolved = {**bmeta, "repo": repo, "version": bid}
                for key in (
                    "commit",
                    "engine_version",
                    "engine_asset_url",
                    "engine_asset_sha256",
                    "engine_sha256",
                ):
                    _need_str(resolved, key, f"tested_builds.{bid}")
                return bid, resolved
    if isinstance(tested_builds, dict) and any(k != up_ver for k in tested_builds):
        allowed = ", ".join(
            [up_ver, *(k for k in tested_builds if k != up_ver)]
        )
        pin_msg = (
            f"Strata is pinned to {up_ver} ({up_commit}); "
            f"allowed tested builds: {allowed}"
        )
    else:
        pin_msg = f"Strata is pinned to {up_ver} ({up_commit})"
    raise EngineBuildError(
        f"{pin_msg}; refusing --build {build_arg!r}. Bring your own checkout with "
        "A770B_STRATA_ROOT, A770B_STRATA_PYTHON, and "
        "A770B_STRATA_ENGINE_SHA256."
    )


def _plan_strata(
    recipe: str,
    rec: Mapping[str, Any],
    *,
    build_arg: str | None,
    data_dir: Path,
    subcommand: str,
) -> BuildPlan:
    """Plan the pinned host checkout. Any other target is refused first.

    Strata has no image, so the plan names the archive and install paths
    instead of a tag or a CA refresh.
    """
    version, upstream = _resolve_strata_pin(rec, build_arg)
    commit = _need_str(upstream, "commit", "upstream")
    install = data_dir / "engines" / "strata" / version
    action = "host checkout of pinned commit"
    if subcommand == "update":
        action += " (no-op when the active build matches these pins)"
    return replace(
        _plan_common(
            rec,
            subcommand=subcommand,
            recipe=recipe,
            channel="tested",
            target=version,
            action=action,
            upstream_ref=_source_repo_url(upstream),
            commit=commit,
            requested_build_id=version,
            data_dir=data_dir,
        ),
        asset_url=_need_str(upstream, "engine_asset_url", "upstream"),
        asset_sha256=_need_str(upstream, "engine_asset_sha256", "upstream"),
        install_dir=str(install),
        host_note=_host_requirements_note(rec),
    )


def _format_strata_plan(plan: BuildPlan, size_str: str) -> str:
    """Show the host pins. Strata does not pull an image or refresh CA trust."""
    return "\n".join(
        [
            f"Engine {plan.subcommand} plan:",
            f"  recipe:          {plan.recipe}",
            f"  channel:         {plan.channel}",
            f"  target:          {plan.target}",
            f"  action:          {plan.action}",
            f"  upstream_repo:   {plan.upstream_ref}",
            f"  commit:          {plan.commit}",
            f"  engine_asset:    {plan.asset_url}",
            f"  engine_asset_sha256: {plan.asset_sha256}",
            f"  install_dir:     {plan.install_dir}",
            f"  venv:            {plan.install_dir}/venv",
            f"  estimated_size:  {size_str}",
            f"  host_requirements: {plan.host_note}",
            f"  lock_path:       {plan.lock_path}",
        ]
    )


def _sha256_file(path: Path) -> str:
    """Hash a regular file. A symlink is refused so the digest is of that path."""
    if path.is_symlink() or not path.is_file():
        raise EngineBuildError(f"refusing to hash non-regular file {path}")
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _download_https_file(url: str, dest: Path) -> str:
    """Stream an HTTPS body to `dest` and return its SHA-256.

    The opener rejects a non-HTTPS redirect. The read stops past 1 GiB so the
    digest check cannot be skipped by a huge response.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise EngineBuildError(f"refusing non-HTTPS engine asset {url!r}")
    opener = _build_https_opener()
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "a770-builder/1"},
        method="GET",
    )
    hasher = hashlib.sha256()
    total = 0
    try:
        with opener.open(req, timeout=_REGISTRY_TIMEOUT_S) as resp:
            with dest.open("wb") as handle:
                while True:
                    chunk = resp.read(_HASH_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_ENGINE_ASSET_BYTES:
                        raise EngineBuildError(
                            "engine asset exceeded "
                            f"{_MAX_ENGINE_ASSET_BYTES} byte limit"
                        )
                    hasher.update(chunk)
                    handle.write(chunk)
    except EngineBuildError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise EngineBuildError(f"engine asset download failed: {exc}") from exc
    return hasher.hexdigest()


def _tar_destination(root: Path, name: str) -> Path:
    """Return `root / name` or refuse an absolute path or a `..` segment."""
    if not name or "\0" in name:
        raise EngineBuildError(f"refusing tar member {name!r}")
    if name.startswith("/") or name.startswith(os.sep):
        raise EngineBuildError(f"refusing absolute tar member {name!r}")
    parts: list[str] = []
    for part in name.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise EngineBuildError(f"refusing tar member that escapes: {name!r}")
        parts.append(part)
    if not parts:
        raise EngineBuildError(f"refusing tar member {name!r}")
    dest = root.joinpath(*parts)
    if dest != root and root not in dest.parents:
        raise EngineBuildError(f"refusing tar member that escapes: {name!r}")
    return dest


def _link_stays_inside(root: Path, member: tarfile.TarInfo) -> None:
    """Refuse a symlink or hardlink whose target leaves `root`.

    A relative symlink is resolved from the member's directory, the same way
    extraction does, so a target that stays inside keeps working.
    """
    link = member.linkname or ""
    if not link or "\0" in link or link.startswith("/") or link.startswith(os.sep):
        raise EngineBuildError(
            f"refusing tar link {member.name!r} -> {link!r}"
        )
    if member.issym():
        current = _tar_destination(root, member.name).parent
    else:
        current = root
    for part in link.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if current == root or (current != root and root not in current.parents):
                raise EngineBuildError(
                    f"refusing tar link that escapes {member.name!r} -> {link!r}"
                )
            current = current.parent
            continue
        current = current / part
    if current != root and root not in current.parents:
        raise EngineBuildError(
            f"refusing tar link that escapes {member.name!r} -> {link!r}"
        )


def _check_tar_member(root: Path, member: tarfile.TarInfo) -> None:
    """Refuse a member that is special, absolute, or linked outside `root`."""
    _tar_destination(root, member.name)
    if member.issym() or member.islnk():
        _link_stays_inside(root, member)
        return
    if member.isdir() or member.isreg():
        return
    raise EngineBuildError(f"refusing special tar member {member.name!r}")


def _refuse_member_through_symlink(
    root: Path,
    member_path: Path,
    member_name: str,
    earlier_symlinks: set[Path],
) -> None:
    """Refuse `member_path` when an ancestor is a symlink member seen earlier.

    Without `filter="data"`, extraction follows that symlink, so a later
    member can be written outside `root` even when its name stays inside.
    """
    parent = member_path.parent
    while parent != root:
        if parent in earlier_symlinks:
            rel = parent.relative_to(root)
            raise EngineBuildError(
                f"refusing tar member {member_name!r} under earlier symlink {rel}"
            )
        if root not in parent.parents:
            break
        parent = parent.parent


def _refuse_links_without_data_filter(members: list[tarfile.TarInfo]) -> None:
    """Refuse every symlink and hardlink before any member is written.

    Python 3.12, and the patch releases 3.8.17, 3.9.17, 3.10.12 and 3.11.4,
    give tarfile a data filter. This interpreter has none, so a link is not
    extracted.
    """
    for member in members:
        if not (member.issym() or member.islnk()):
            continue
        raise EngineBuildError(
            f"refusing tar link {member.name!r}: this Python's tarfile has no "
            "data filter; use Python 3.12, or 3.8.17 / 3.9.17 / 3.10.12 / "
            "3.11.4 or a later patch release"
        )


def _extract_engine_archive(archive: Path, dest: Path) -> None:
    """Extract `archive` into `dest` after every member has been checked.

    When this Python's tarfile has no data filter, any symlink or hardlink
    is refused before a member is written. The message says to use Python
    3.12, or 3.8.17 / 3.9.17 / 3.10.12 / 3.11.4 or a later patch release.
    An archive with no symlink or hardlink is extracted after the same
    member checks as before.

    When the filter is present, the checks are the ones already used with
    it: a member under an earlier symlink is refused, a link whose target
    leaves `dest` is refused, and `filter="data"` is passed.
    """
    try:
        with tarfile.open(archive, "r:gz") as handle:
            members = handle.getmembers()
            has_data_filter = (
                "filter" in inspect.signature(handle.extractall).parameters
            )
            if not has_data_filter:
                _refuse_links_without_data_filter(members)
                for member in members:
                    _check_tar_member(dest, member)
                dest.mkdir()
                handle.extractall(dest, members=members)
                return
            dest.mkdir()
            earlier_symlinks: set[Path] = set()
            for member in members:
                member_path = _tar_destination(dest, member.name)
                _refuse_member_through_symlink(
                    dest, member_path, member.name, earlier_symlinks
                )
                _check_tar_member(dest, member)
                if member.issym():
                    earlier_symlinks.add(member_path)
            try:
                handle.extractall(dest, members=members, filter="data")
            except KeyError as exc:
                # A hardlink whose target is not already in the archive makes
                # the data filter raise KeyError. That is a refused archive.
                # KeyError from any other step is left alone.
                raise EngineBuildError(f"refusing engine archive: {exc}") from exc
    except EngineBuildError:
        raise
    except (tarfile.TarError, OSError) as exc:
        raise EngineBuildError(f"refusing engine archive: {exc}") from exc


def _find_engine_binary(root: Path) -> Path:
    """Return the one regular file named `strata`, leaving its siblings in place.

    The archive prefix is not fixed, so the tree is searched: a symlink named
    `strata` does not count, and zero or several matches fail closed.
    """
    found: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        if "strata" not in filenames:
            continue
        path = Path(dirpath) / "strata"
        if path.is_symlink() or not path.is_file():
            continue
        found.append(path)
    if len(found) != 1:
        raise EngineBuildError(
            f"expected exactly one regular file named strata under {root}, "
            f"found {len(found)}"
        )
    binary = found[0]
    binary.chmod(binary.stat().st_mode | 0o755)
    if not os.access(binary, os.X_OK):
        raise EngineBuildError(f"engine binary is not executable: {binary}")
    return binary


def _require_clean_terminal(
    git_exe: str,
    checkout: Path,
    env: Mapping[str, str],
) -> None:
    """Require the clean terminal tree `source_inputs` will later accept.

    `git status -- terminal` must be empty and `terminal/serve/server.py` must
    be a file, matching the seat's checkout contract.
    """
    res = _run(
        [
            git_exe,
            *GIT_SAFE_FLAGS,
            "-C",
            str(checkout),
            "status",
            "--porcelain",
            "--untracked-files=normal",
            "--",
            "terminal",
        ],
        env=env,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise EngineBuildError(f"git status of terminal failed: {detail}")
    dirty = res.stdout.strip()
    if dirty:
        raise EngineBuildError(f"Strata terminal checkout is not clean: {dirty}")
    server = checkout / "terminal" / "serve" / "server.py"
    if server.is_symlink() or not server.is_file():
        raise EngineBuildError("Strata checkout is missing terminal/serve/server.py")


_PIP_FLOOR = (26, 2, 2)
_PIP_TRUST_PROBE = (
    "import pip\n"
    "from pathlib import Path\n"
    "root = Path(pip.__file__).resolve().parent\n"
    "vendored = root / '_vendor' / 'certifi' / 'cacert.pem'\n"
    "print(pip.__version__)\n"
    "print('vendored' if vendored.is_file() else 'system')\n"
)


def _pip_version_older_than(text: str, floor: tuple[int, int, int]) -> bool:
    """True when `text` is older than `floor`, or is not a dotted version.

    A pre-release of the floor is older than the floor. `26.2.2rc1` is older
    than `26.2.2`. A pre-release of a later release, such as `26.2.3rc1`, is not.
    """
    base = text.strip().split("+", 1)[0]
    match = re.fullmatch(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?([0-9A-Za-z.]*)", base)
    if match is None:
        return True
    nums = tuple(int(match.group(index) or 0) for index in (1, 2, 3))
    suffix = match.group(4) or ""
    if not suffix or re.fullmatch(r"\.post\d+", suffix, re.IGNORECASE):
        pre = False
    elif re.fullmatch(
        r"\.?(?:rc|alpha|beta|preview|dev|a|b|c)\d*",
        suffix,
        re.IGNORECASE,
    ):
        pre = True
    else:
        return True
    if nums < floor:
        return True
    if nums > floor:
        return False
    return pre


def _refuse_old_vendored_pip(python_bin: Path, env: Mapping[str, str]) -> None:
    """Refuse a venv pip older than 26.2.2 that vendors its own certifi bundle.

    A distribution pip patched onto the system store has no
    `pip/_vendor/certifi/cacert.pem` and is still used. A pre-release of
    26.2.2, such as 26.2.2rc1, is older than 26.2.2. The way forward is
    uv 0.13.4 or newer, which this install prefers when it is on PATH.
    """
    probe = _run([str(python_bin), "-c", _PIP_TRUST_PROBE], env=env)
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout).strip()
        extra = f": {detail}" if detail else ""
        raise EngineBuildError(
            f"could not check the venv pip{extra}. "
            "Install uv 0.13.4 or newer and re-run."
        )
    lines = [ln.strip() for ln in probe.stdout.splitlines() if ln.strip()]
    if len(lines) != 2 or lines[1] not in ("vendored", "system"):
        raise EngineBuildError(
            "could not check the venv pip. Install uv 0.13.4 or newer and re-run."
        )
    if lines[1] != "vendored":
        return
    if _pip_version_older_than(lines[0], _PIP_FLOOR):
        raise EngineBuildError(
            f"venv pip {lines[0]} is older than 26.2.2 and vendors "
            "pip/_vendor/certifi/cacert.pem. Install uv 0.13.4 or newer and re-run."
        )


def _install_strata_requirements(
    checkout: Path,
    venv_dir: Path,
    env: Mapping[str, str],
) -> Path:
    """Create the venv at its final path and install `terminal/requirements.txt`.

    `uv pip install --python` is used when `uv` is on PATH, otherwise the venv
    pip. That pip is refused before the install when it is older than 26.2.2
    and vendors `pip/_vendor/certifi/cacert.pem`. A pre-release of 26.2.2,
    such as 26.2.2rc1, is older. A distribution pip with no vendored bundle
    is used. The install is never editable, so it cannot write into the checkout.
    """
    if venv_dir.is_symlink() or (venv_dir.exists() and not venv_dir.is_dir()):
        raise EngineBuildError(f"refusing unexpected venv path {venv_dir}")
    if venv_dir.exists():
        shutil.rmtree(venv_dir)
    child = dict(env)
    child["PYTHONDONTWRITEBYTECODE"] = "1"
    created = _run([sys.executable, "-m", "venv", str(venv_dir)], env=child)
    if created.returncode != 0:
        detail = (created.stderr or created.stdout).strip()
        raise EngineBuildError(f"venv creation failed: {detail}")
    python_bin = venv_dir / "bin" / "python"
    req = checkout / "terminal" / "requirements.txt"
    if req.is_file():
        uv = _resolve_executable("uv", env)
        if uv:
            cmd = [
                uv,
                "pip",
                "install",
                "--python",
                str(python_bin),
                "-r",
                str(req),
            ]
        else:
            _refuse_old_vendored_pip(python_bin, child)
            cmd = [str(python_bin), "-m", "pip", "install", "-r", str(req)]
        installed = _run(cmd, env=child)
        if installed.returncode != 0:
            detail = (installed.stderr or installed.stdout).strip()
            raise EngineBuildError(f"requirements install failed: {detail}")
    return python_bin


def _probe_offline_python(python_bin: Path, env: Mapping[str, str]) -> None:
    """Run `import sys` with `-I -s` so the venv python stays offline."""
    child = dict(env)
    child["PYTHONDONTWRITEBYTECODE"] = "1"
    probe = _run(
        [str(python_bin), "-I", "-s", "-c", "import sys"],
        env=child,
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout).strip()
        raise EngineBuildError(f"venv python failed offline import sys: {detail}")


def _strata_digest_matches(found: Any, expected: str) -> bool:
    return (
        isinstance(found, str)
        and bool(expected)
        and hmac.compare_digest(found, expected)
    )


def _engine_bin_matches(path: Path, expected: str) -> bool:
    """True when `path` is executable and its SHA-256 is `expected`.

    A missing, symlinked, or replaced binary is not treated as the pinned engine.
    """
    if (
        not isinstance(expected, str)
        or not expected
        or path.is_symlink()
        or not path.is_file()
        or not os.access(path, os.X_OK)
    ):
        return False
    return hmac.compare_digest(_sha256_file(path), expected)


def _strata_already_installed(
    *,
    lock_doc: dict[str, Any] | None,
    recipe: str,
    upstream: Mapping[str, Any],
    version: str,
    git_exe: str,
    env: Mapping[str, str],
) -> bool:
    """True when the active pin matches and the on-disk engine hash still matches.

    The check is local: git status and a file hash, with no clone or download.
    """
    current = _active_build(lock_doc, recipe)
    if current is None or lock_doc is None:
        return False
    active = (lock_doc.get("recipes") or {}).get(recipe, {}).get("active_build")
    if active != version:
        return False
    if not _commit_matches(current.get("commit"), upstream.get("commit")):
        return False
    asset = upstream.get("engine_asset_sha256")
    if not _strata_digest_matches(current.get("engine_asset_sha256"), str(asset or "")):
        return False
    checkout = current.get("checkout_dir")
    python_bin = current.get("python_bin")
    engine_bin = current.get("engine_bin")
    if not all(isinstance(value, str) and os.path.isabs(value) for value in (
        checkout, python_bin, engine_bin
    )):
        return False
    checkout_path = Path(str(checkout))
    python_path = Path(str(python_bin))
    engine_path = Path(str(engine_bin))
    # venv/bin/python points at the interpreter that created the venv, so this
    # check still accepts that symlink.
    if checkout_path.is_symlink() or not python_path.is_file() or not os.access(
        python_path, os.X_OK
    ):
        return False
    want_engine = str(upstream.get("engine_sha256") or current.get("engine_sha256") or "")
    if not _engine_bin_matches(engine_path, want_engine):
        return False
    if not _strata_digest_matches(current.get("engine_sha256"), want_engine):
        return False
    try:
        _require_clean_terminal(git_exe, checkout_path, env)
    except EngineBuildError:
        return False
    return True


def _lock_recipe_entry(
    data_dir: Path,
    recipes: Mapping[str, dict[str, Any]],
    recipe: str,
) -> dict[str, Any] | None:
    """Return a copy of `recipes.<recipe>` from the lock, or None."""
    try:
        doc = engine_state.read_lock(
            data_dir, recipes=recipes, recipe_hint=recipe
        )
    except engine_state.EngineStateError:
        return None
    if not doc:
        return None
    entry = (doc.get("recipes") or {}).get(recipe)
    if not isinstance(entry, dict):
        return None
    return copy.deepcopy(entry)


def _lock_build_meta(
    data_dir: Path,
    recipes: Mapping[str, dict[str, Any]],
    recipe: str,
    version: str,
) -> dict[str, Any] | None:
    """Return a copy of `recipes.<recipe>.builds[version]`, or None."""
    entry = _lock_recipe_entry(data_dir, recipes, recipe)
    if entry is None:
        return None
    meta = (entry.get("builds") or {}).get(version)
    if not isinstance(meta, dict):
        return None
    return meta


def _recover_strata_tree(
    *,
    data_dir: Path,
    recipes: Mapping[str, dict[str, Any]],
    recipe: str,
    version: str,
    final: Path,
    previous: Path | None,
    previous_path: Path,
    placed: bool,
    promotion_started: bool,
    entry_before: dict[str, Any] | None,
    built_at: str,
) -> None:
    """Put the previous Strata tree back unless this attempt recorded it.

    The tree counts as recorded only when `builds[version]` differs from the
    snapshot taken before promotion, names `final/src`, and carries this
    attempt's `built_at`. Another recipe's write does not. A rewrite of this
    entry by another run does not either. `previous_path` is consulted only
    after this run has started promotion, and never when it is a symlink.
    """
    old: Path | None = None
    if previous is not None and previous.exists() and not previous.is_symlink():
        old = previous
    elif (
        promotion_started
        and previous_path.exists()
        and not previous_path.is_symlink()
    ):
        old = previous_path
    current = _lock_build_meta(data_dir, recipes, recipe, version)
    recorded = (
        isinstance(current, dict)
        and current != entry_before
        and current.get("checkout_dir") == str(final / "src")
        and current.get("built_at") == built_at
    )
    if recorded:
        if old is not None:
            _discard_replaced_dir(old)
        return
    if old is not None or placed:
        _restore_replaced_dir(final, old if old is not None and old.exists() else None)


def _build_strata(
    *,
    plan: BuildPlan,
    rec: Mapping[str, Any],
    recipes: Mapping[str, dict[str, Any]],
    data_dir: Path,
    env: Mapping[str, str],
) -> int:
    """Install the pinned checkout and archive, then record the host paths.

    Both digests are checked before promotion. The previous directory is
    removed only once this attempt's `builds[version]` entry differs from
    the snapshot taken before promotion, names this install, and carries
    this attempt's `built_at`. A write by another recipe does not count.
    Neither does another run rewriting that strata entry. A failure or
    interrupt before the entry is this attempt's, including between the two
    renames, removes the half-built tree and puts the previous directory
    back.
    """
    version, upstream = _resolve_strata_pin(rec, plan.requested_build_id)
    commit = _need_str(upstream, "commit", "upstream")
    asset_url = _need_str(upstream, "engine_asset_url", "upstream")
    asset_sha = _need_str(upstream, "engine_asset_sha256", "upstream")
    engine_version = _need_str(upstream, "engine_version", "upstream")
    expected_engine = upstream.get("engine_sha256")
    if expected_engine is not None and (
        not isinstance(expected_engine, str) or not engine_state.HEX64_RE.fullmatch(expected_engine)
    ):
        raise EngineBuildError(
            f"upstream.engine_sha256 must match {engine_state.HEX64_RE.pattern}"
        )
    parent = data_dir / "engines" / "strata"
    final = parent / version
    stage = parent / f".tmp-{os.getpid()}-{version}"
    # Before the clone and the archive download, including when an install
    # directory is already present under a symlinked data directory.
    _refuse_symlink_chain(final, data_dir, "strata install directory")
    _refuse_symlink_chain(stage, data_dir, "strata stage")
    _mkdir_no_follow(parent, data_dir, "engines/strata")
    git_exe = _git_exe(env)
    if stage.exists():
        if stage.is_symlink() or not stage.is_dir():
            raise EngineBuildError(f"refusing unexpected strata stage {stage}")
        shutil.rmtree(stage)
    stage.mkdir()
    previous: Path | None = None
    previous_path = final.parent / f".old-{os.getpid()}-{final.name}"
    placed = False
    promotion_started = False
    entry_before: dict[str, Any] | None = None
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    try:
        checkout = stage / "src"
        head_sha = _clone_pinned_commit(
            git_exe, plan.upstream_ref, commit, checkout, env
        )
        if head_sha != commit.lower():
            raise EngineBuildError(
                f"checked-out HEAD {head_sha} != pinned commit {commit}"
            )
        _require_clean_terminal(git_exe, checkout, env)
        archive = stage / "engine-asset.tar.gz"
        actual_asset = _download_https_file(asset_url, archive)
        if not hmac.compare_digest(actual_asset, asset_sha):
            raise EngineBuildError(
                f"engine asset sha256 {actual_asset} != expected {asset_sha}"
            )
        engine_root = stage / "engine"
        _extract_engine_archive(archive, engine_root)
        archive.unlink()
        binary = _find_engine_binary(engine_root)
        binary_rel = binary.relative_to(engine_root)
        actual_engine = _sha256_file(binary)
        if isinstance(expected_engine, str) and not hmac.compare_digest(
            actual_engine, expected_engine
        ):
            raise EngineBuildError(
                f"engine binary sha256 {actual_engine} != expected {expected_engine}"
            )
        entry_before = _lock_build_meta(
            data_dir, recipes, plan.recipe, version
        )
        promotion_started = True
        previous = _promote_staged_dir(stage, final, "strata install directory")
        placed = True
        venv_dir = final / "venv"
        python_bin = _install_strata_requirements(
            final / "src", venv_dir, env
        )
        _require_clean_terminal(git_exe, final / "src", env)
        _probe_offline_python(python_bin, env)
        engine_bin = final / "engine" / binary_rel
        if not _engine_bin_matches(engine_bin, actual_engine):
            raise EngineBuildError(f"promoted engine binary missing: {engine_bin}")
        _record_lock_build(
            data_dir=data_dir,
            recipes=recipes,
            recipe=plan.recipe,
            build_id=version,
            channel="tested",
            ca_refreshed=False,
            commit=head_sha,
            engine_version=engine_version,
            engine_asset_sha256=asset_sha,
            engine_sha256=actual_engine,
            checkout_dir=str(final / "src"),
            python_bin=str(python_bin),
            engine_bin=str(engine_bin),
            built_at=built_at,
        )
        _discard_replaced_dir(previous)
    except BaseException:
        _recover_strata_tree(
            data_dir=data_dir,
            recipes=recipes,
            recipe=plan.recipe,
            version=version,
            final=final,
            previous=previous,
            previous_path=previous_path,
            placed=placed,
            promotion_started=promotion_started,
            entry_before=entry_before,
            built_at=built_at,
        )
        raise
    finally:
        if (
            not placed
            and stage.exists()
            and stage.is_dir()
            and not stage.is_symlink()
        ):
            shutil.rmtree(stage)
    print(
        "Strata host install is ready. Point the seat at it with "
        f"A770B_STRATA_ROOT={final / 'src'} "
        f"A770B_STRATA_PYTHON={final / 'venv' / 'bin' / 'python'} "
        f"A770B_STRATA_ENGINE_SHA256={actual_engine}."
    )
    print(
        "The host still needs the Level Zero packages libze1 and "
        "libze-intel-gpu1."
    )
    print(
        "The venv python links to the interpreter that ran this install "
        f"({sys.executable})."
    )
    print(f"✓ installed strata {version} ({head_sha})")
    return 0


def _update_strata(
    *,
    plan: BuildPlan,
    rec: Mapping[str, Any],
    recipes: Mapping[str, dict[str, Any]],
    data_dir: Path,
    env: Mapping[str, str],
    lock_doc: dict[str, Any] | None,
) -> int:
    """Keep the pinned install when its hashes still match; otherwise install."""
    version, upstream = _resolve_strata_pin(rec, plan.requested_build_id)
    if _strata_already_installed(
        lock_doc=lock_doc,
        recipe=plan.recipe,
        upstream=upstream,
        version=version,
        git_exe=_git_exe(env),
        env=env,
    ):
        active = (lock_doc or {}).get("recipes", {}).get(plan.recipe, {}).get(
            "active_build"
        )
        print(f"✓ strata is already up to date ({active}, {upstream.get('commit')})")
        return 0
    return _build_strata(
        plan=plan,
        rec=rec,
        recipes=recipes,
        data_dir=data_dir,
        env=env,
    )


def _host_checkout_present(bdata: Mapping[str, Any]) -> bool:
    """True when a host install has its server, Python, and engine binary."""
    checkout = bdata.get("checkout_dir")
    python_bin = bdata.get("python_bin")
    engine_bin = bdata.get("engine_bin")
    if not all(
        isinstance(value, str) and os.path.isabs(value)
        for value in (checkout, python_bin, engine_bin)
    ):
        return False
    server = Path(checkout) / "terminal" / "serve" / "server.py"
    py_path = Path(python_bin)
    engine_path = Path(engine_bin)
    return (
        server.is_file()
        and py_path.is_file()
        and os.access(py_path, os.X_OK)
        and engine_path.is_file()
        and os.access(engine_path, os.X_OK)
    )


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
    if recipe == "vllm-exl3":
        return _plan_vllm_exl3(
            recipe, rec, build_arg=build_arg, data_dir=data_dir, subcommand="build"
        )
    if recipe == "sglang":
        return _plan_sglang(
            recipe, rec, build_arg=build_arg, data_dir=data_dir, subcommand="build"
        )
    if recipe == "strata":
        return _plan_strata(
            recipe, rec, build_arg=build_arg, data_dir=data_dir, subcommand="build"
        )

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
    if recipe == "vllm-exl3":
        return _plan_vllm_exl3(
            recipe, rec, build_arg="tested", data_dir=data_dir, subcommand="update"
        )
    if recipe == "sglang":
        return _plan_sglang(
            recipe, rec, build_arg="tested", data_dir=data_dir, subcommand="update"
        )
    if recipe == "strata":
        return _plan_strata(
            recipe, rec, build_arg=None, data_dir=data_dir, subcommand="update"
        )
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
    if plan.recipe == "strata":
        return _format_strata_plan(plan, size_str)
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
    elif plan.action.startswith("resolve HEAD"):
        lines.append(f"  upstream_repo:   {plan.upstream_ref}")
        lines.append("  commit:          git ls-remote HEAD, resolved when --yes runs")
        if plan.dockerfile:
            lines.append(
                f"  dockerfile:      {plan.dockerfile} "
                "(external bases pinned to @sha256:)"
            )
        if plan.offload_repo:
            lines.append(f"  offload_repo:    {plan.offload_repo}")
            lines.append(
                "  offload_commit:  git ls-remote HEAD, resolved when --yes runs"
            )
    else:
        lines.append(f"  upstream:        {plan.upstream_ref}")
    if plan.base_ref:
        lines.append(f"  base_image:      {plan.base_ref}")
    if (
        plan.offload_commit
        and plan.offload_repo
        and not plan.action.startswith("resolve HEAD")
    ):
        lines.append(f"  offload_repo:    {plan.offload_repo}")
        lines.append(f"  offload_commit:  {plan.offload_commit}")
    if plan.recipe == "sglang":
        lines.append(
            "  dockerfile:      generated; copies the verified trees and does not git fetch"
        )
    if plan.sycl_target:
        lines.append(f"  sycl_target:     {plan.sycl_target}")
        lines.append(
            "  sycl_scope:      N108_TARGETS for kernels/n107-qsa/csrc/build_sycl.sh "
            "only; kernels/moe-a8/build.sh stays spir64"
        )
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
    image_id: str | None = None,
    ca_refreshed: bool,
    local_tag: str | None = None,
    base_digest: str | None = None,
    commit: str | None = None,
    engine_version: str | None = None,
    offload_commit: str | None = None,
    sycl_target: str | None = None,
    overlay_dir: str | None = None,
    engine_asset_sha256: str | None = None,
    engine_sha256: str | None = None,
    checkout_dir: str | None = None,
    python_bin: str | None = None,
    engine_bin: str | None = None,
    built_at: str | None = None,
) -> dict[str, Any]:
    if built_at is None:
        built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry: dict[str, Any] = {
        "channel": channel,
        "built_at": built_at,
        "ca_refreshed": ca_refreshed,
    }
    if image_id is not None:
        entry["image_id"] = image_id
    if local_tag is not None:
        entry["local_tag"] = local_tag
    if base_digest is not None:
        entry["base_digest"] = base_digest
    if commit:
        entry["commit"] = commit
    if engine_version:
        entry["engine_version"] = engine_version
    if offload_commit:
        entry["offload_commit"] = offload_commit
    if sycl_target:
        entry["sycl_target"] = sycl_target
    if overlay_dir:
        entry["overlay_dir"] = overlay_dir
    if engine_asset_sha256:
        entry["engine_asset_sha256"] = engine_asset_sha256
    if engine_sha256:
        entry["engine_sha256"] = engine_sha256
    if checkout_dir:
        entry["checkout_dir"] = checkout_dir
    if python_bin:
        entry["python_bin"] = python_bin
    if engine_bin:
        entry["engine_bin"] = engine_bin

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
        is_host = rec.get("build_mode") == "host_checkout"
        for bid, bdata in raw_builds.items():
            bcopy = dict(bdata)
            if is_host:
                bcopy["present"] = _host_checkout_present(bdata)
            else:
                bcopy["present"] = _is_present(bdata.get("image_id"))
            builds_out[bid] = bcopy
        active_image_id = (
            (raw_builds.get(active_build) or {}).get("image_id")
            if active_build
            else None
        )
        if is_host:
            active_present = (
                _host_checkout_present(raw_builds.get(active_build) or {})
                if active_build
                else None
            )
        else:
            active_present = _is_present(active_image_id)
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
            "build_mode": rec.get("build_mode"),
            "image_var": image_var,
            "local_tag_prefix": rec.get("local_tag_prefix"),
            "active_build": active_build,
            "active_image_id": active_image_id,
            "active_present": active_present,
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
        if info.get("build_mode") == "host_checkout" and active:
            active_meta = (info.get("builds") or {}).get(active) or {}
            if active_meta.get("commit"):
                parts.append(f"commit={active_meta['commit']}")
            sha = active_meta.get("engine_sha256")
            if isinstance(sha, str) and len(sha) >= 12:
                parts.append(f"engine_sha256={sha[:12]}")
            if active_meta.get("checkout_dir"):
                parts.append(f"checkout_dir={active_meta['checkout_dir']}")
        lines.append("  " + " · ".join(parts))
        for bid, binfo in info.get("builds", {}).items():
            mark = "*" if bid == active else " "
            pres = binfo.get("present")
            if info.get("build_mode") == "host_checkout":
                detail = [str(bid)]
                if binfo.get("commit"):
                    detail.append(f"commit={binfo['commit']}")
                sha = binfo.get("engine_sha256")
                if isinstance(sha, str) and len(sha) >= 12:
                    detail.append(f"engine_sha256={sha[:12]}")
                if binfo.get("checkout_dir"):
                    detail.append(f"checkout_dir={binfo['checkout_dir']}")
                pres_txt = (
                    "present"
                    if pres is True
                    else ("missing locally" if pres is False else "unchecked")
                )
                lines.append(f"    {mark} {' '.join(detail)} ({pres_txt})")
                continue
            ca_str = "ca-refreshed" if binfo.get("ca_refreshed") else "ca-clean"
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


def _refuse_moved_vllm_tested_tag(rec: Mapping[str, Any], digest: str) -> None:
    """Refuse a stock vLLM update whose tag is no longer the tested image.

    llama.cpp compares the binary's build and, when the catalog stores one,
    its commit. Stock vLLM stores neither a version nor a commit for the
    tested tag, only `upstream.base_digest`. A resolved digest other than
    that value is not pulled and is not recorded under the tested id.
    """
    upstream = rec.get("upstream") or {}
    tag = upstream.get("tag")
    stored = upstream.get("base_digest")
    if isinstance(stored, str) and digest == stored:
        return
    stored_text = stored if isinstance(stored, str) else "missing"
    raise EngineBuildError(
        f"upstream tag {tag!r} resolved to {digest}, not the tested image "
        f"{stored_text}. The catalog has no vLLM version or commit to "
        "compare, so this image is not recorded as the tested build. "
        "Run `local-build.sh engine build vllm --yes` to pull the stored "
        "digest, or `local-build.sh engine build vllm --build <tag> --yes` "
        "to pull another tag under its own id."
    )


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
    sycl_target: str | None = None,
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
    plan = _apply_sycl_target(
        recipe,
        _resolve_build_plan(recipe, rec, build_arg=build_arg, data_dir=ddir),
        sycl_target,
        environ,
    )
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

    engine_state.read_lock(ddir, recipes=recipes, recipe_hint=recipe)
    if rec.get("build_mode") == "host_checkout":
        return _build_strata(
            plan=plan,
            rec=rec,
            recipes=recipes,
            data_dir=ddir,
            env=environ,
        )

    docker_cmd = docker_bin if docker_bin is not None else (environ.get("A770B_DOCKER") or "docker")
    docker_exe = _resolve_executable(docker_cmd, environ)
    if docker_exe is None:
        raise EngineBuildError(f"docker executable not found: {docker_cmd!r}")

    if recipe == "vllm-exl3":
        return _build_vllm_exl3(
            plan=plan,
            rec=rec,
            recipes=recipes,
            project_root=proj,
            data_dir=ddir,
            docker_bin=docker_cmd,
            docker_exe=docker_exe,
            env=environ,
        )
    if recipe == "sglang":
        return _build_sglang(
            plan=plan,
            rec=rec,
            recipes=recipes,
            project_root=proj,
            data_dir=ddir,
            docker_bin=docker_cmd,
            docker_exe=docker_exe,
            env=environ,
        )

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
    sycl_target: str | None = None,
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
    plan = _apply_sycl_target(
        recipe,
        _resolve_update_plan(recipe, rec, data_dir=ddir),
        sycl_target,
        environ,
    )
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

    lock_doc = engine_state.read_lock(ddir, recipes=recipes, recipe_hint=recipe)
    if rec.get("build_mode") == "host_checkout":
        return _update_strata(
            plan=plan,
            rec=rec,
            recipes=recipes,
            data_dir=ddir,
            env=environ,
            lock_doc=lock_doc,
        )

    docker_cmd = docker_bin if docker_bin is not None else (environ.get("A770B_DOCKER") or "docker")
    docker_exe = _resolve_executable(docker_cmd, environ)
    if docker_exe is None:
        raise EngineBuildError(f"docker executable not found: {docker_cmd!r}")

    if recipe == "vllm-exl3":
        return _update_vllm_exl3(
            plan=plan,
            rec=rec,
            recipes=recipes,
            project_root=proj,
            data_dir=ddir,
            docker_bin=docker_cmd,
            docker_exe=docker_exe,
            env=environ,
            lock_doc=lock_doc,
        )
    if recipe == "sglang":
        return _update_sglang(
            plan=plan,
            rec=rec,
            recipes=recipes,
            project_root=proj,
            data_dir=ddir,
            docker_bin=docker_cmd,
            docker_exe=docker_exe,
            env=environ,
            lock_doc=lock_doc,
        )
    pinned_ref = resolve_manifest_digest(plan.upstream_ref, docker_bin=docker_exe)
    digest = pinned_ref.split("@", 1)[1]
    if recipe == "vllm":
        _refuse_moved_vllm_tested_tag(rec, digest)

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


def _strata_build_help() -> str:
    base = "Target: tested, latest, b<N>, or a commit."
    try:
        catalog = json.loads((_project_root() / "config" / "engines.json").read_text(encoding="utf-8"))
        strata = catalog["recipes"]["strata"]
        default_tested = strata.get("default_tested")
        tested_builds = strata.get("tested_builds")
        if isinstance(tested_builds, dict) and tested_builds:
            if isinstance(default_tested, str) and default_tested in tested_builds:
                ordered = [f"{default_tested} by default", *(k for k in tested_builds if k != default_tested)]
            else:
                ordered = list(tested_builds)
            return f"{base} Strata accepts its tested builds ({', '.join(ordered)}) and their commits."
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return f"{base} Strata accepts its tested builds and their commits."


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-build.sh engine",
        description=(
            "List, build, and update local engines. Image recipes use Docker; "
            "strata is a pinned host checkout and does not."
        ),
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
        help=_strata_build_help(),
    )
    build_p.add_argument("--yes", action="store_true", help="Confirm network/Docker mutations.")
    build_p.add_argument("--plan", action="store_true", help="Print plan offline and exit 0.")
    build_p.add_argument(
        "--sycl-target",
        default=None,
        help=(
            "SYCL target for the sglang sparse-attention kernel only "
            "(default: A770B_SGLANG_SYCL_TARGET or spir64)."
        ),
    )

    upd_p = sub.add_parser("update", help="Update a supported engine recipe from upstream.")
    upd_p.add_argument("recipe", help="Recipe name from config/engines.json.")
    upd_p.add_argument("--yes", action="store_true", help="Confirm network/Docker mutations.")
    upd_p.add_argument("--plan", action="store_true", help="Print plan offline and exit 0.")
    upd_p.add_argument(
        "--sycl-target",
        default=None,
        help=(
            "SYCL target for the sglang sparse-attention kernel only "
            "(default: A770B_SGLANG_SYCL_TARGET or spir64)."
        ),
    )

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
                sycl_target=args.sycl_target,
            )
        if args.subcommand == "update":
            return run_update(
                args.recipe,
                yes=args.yes,
                plan_only=args.plan,
                sycl_target=args.sycl_target,
            )
        return 2
    except (EngineBuildError, engine_state.EngineStateError) as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
