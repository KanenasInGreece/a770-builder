"""Static checks for the local-build skill documents and trigger prompts."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "skills" / "local-build"
SKILL_MD = SKILL_DIR / "SKILL.md"
SETUP_MD = SKILL_DIR / "SETUP.md"
SCRIPT = SKILL_DIR / "scripts" / "local-build.sh"
PROMPTS_JSON = ROOT / "tests" / "data" / "skill_trigger_prompts.json"

_INLINE_CASE_RE = re.compile(r'case\s+"\$\{1:-\}"\s+in\s+([^\n]+?)\besac\b')
_BRANCH_RE = re.compile(r"^  ([A-Za-z0-9_|-]+)\)")
_HEREDOC_START_RE = re.compile(r"<<-?\s*'?([A-Za-z_][A-Za-z0-9_]*)'?")
_SCRIPT_CMD_RE = re.compile(
    r"local-build\.sh\s+([a-z0-9][a-z0-9-]*|--[a-z0-9-]+|-[A-Za-z])\b"
)
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_BACKTICK_PATH_RE = re.compile(
    r"`(?:[^`]*?\s)?(<(?:project|skill-dir)>/[^\s`]+)"
)
_BACKTICK_SPAN_RE = re.compile(r"`([^`]+)`")


def _split_frontmatter(text: str) -> tuple[str, str]:
    lines = text.splitlines()
    assert lines and lines[0].strip() == "---", "SKILL.md must open with YAML frontmatter"
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    assert end is not None, "SKILL.md frontmatter is missing its closing ---"
    return "\n".join(lines[1:end]), "\n".join(lines[end + 1 :])


def _parse_description(frontmatter: str) -> str:
    lines = frontmatter.splitlines()
    for idx, line in enumerate(lines):
        match = re.match(r"^description:\s*(.*)$", line)
        if not match:
            continue
        raw = match.group(1).strip()
        if raw in (">", ">-", "|", "|-"):
            collected: list[str] = []
            for follow in lines[idx + 1 :]:
                if follow and not follow[0].isspace():
                    break
                collected.append(follow.strip())
            while collected and collected[-1] == "":
                collected.pop()
            if raw.startswith(">"):
                return " ".join(part for part in collected if part)
            return "\n".join(collected)
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            return raw[1:-1]
        return raw
    raise AssertionError("description field not found in SKILL.md frontmatter")


def _script_dispatch_commands(script_text: str) -> set[str]:
    commands: set[str] = set()
    for match in _INLINE_CASE_RE.finditer(script_text):
        for clause in match.group(1).split(";;"):
            if ")" not in clause:
                continue
            head = clause.split(")", 1)[0].strip()
            for token in head.split("|"):
                token = token.strip()
                if token and token != "*":
                    commands.add(token)

    in_dispatch = False
    heredoc_end: str | None = None
    for line in script_text.splitlines():
        if not in_dispatch:
            if line == 'case "${1:-}" in':
                in_dispatch = True
            continue
        if heredoc_end is not None:
            if line.strip() == heredoc_end:
                heredoc_end = None
            continue
        if line == "esac":
            break
        hd = _HEREDOC_START_RE.search(line)
        if hd:
            heredoc_end = hd.group(1)
        branch = _BRANCH_RE.match(line)
        if branch:
            for token in branch.group(1).split("|"):
                token = token.strip()
                if token and token != "*":
                    commands.add(token)
    return commands


def _commands_table_entries(markdown: str) -> set[str]:
    found: set[str] = set()
    in_section = False
    for line in markdown.splitlines():
        if line.startswith("## "):
            in_section = line.strip() == "## Commands"
            continue
        if not in_section or not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not cells or cells[0] in ("Command", "---") or set(cells[0]) <= {"-", ":"}:
            continue
        for span in _BACKTICK_SPAN_RE.findall(cells[0]):
            token = span.split()[0]
            if token:
                found.add(token)
    return found


def _relative_file_targets(markdown: str) -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        cleaned = raw.split("#", 1)[0].strip().rstrip(".,;:")
        if not cleaned or cleaned in seen:
            return
        if cleaned.startswith(("http://", "https://", "mailto:")):
            return
        if cleaned.startswith("<project>/"):
            rel = cleaned[len("<project>/") :]
            if "<" in rel or "..." in rel:
                return
            seen.add(cleaned)
            targets.append((cleaned, ROOT / rel))
            return
        if cleaned.startswith("<skill-dir>/"):
            rel = cleaned[len("<skill-dir>/") :]
            if "<" in rel or "..." in rel:
                return
            seen.add(cleaned)
            targets.append((cleaned, SKILL_DIR / rel))
            return
        if "<" in cleaned or "..." in cleaned or cleaned.startswith(("/", "$", "~")):
            return
        seen.add(cleaned)
        targets.append((cleaned, SKILL_DIR / cleaned))

    for match in _MD_LINK_RE.finditer(markdown):
        _add(match.group(1))
    for match in _BACKTICK_PATH_RE.finditer(markdown):
        _add(match.group(1))
    return targets


def test_skill_description_within_limit() -> None:
    frontmatter, _body = _split_frontmatter(SKILL_MD.read_text(encoding="utf-8"))
    description = _parse_description(frontmatter)
    assert description.startswith("Use this skill ")
    assert len(description) <= 1024, f"description is {len(description)} chars (limit 1024)"


def test_skill_body_under_500_lines() -> None:
    _frontmatter, body = _split_frontmatter(SKILL_MD.read_text(encoding="utf-8"))
    body_lines = body.splitlines()
    assert 0 < len(body_lines) < 500, f"SKILL.md body has {len(body_lines)} lines (limit < 500)"


def test_setup_doc_under_100_lines() -> None:
    assert SETUP_MD.is_file(), "skills/local-build/SETUP.md is missing"
    lines = SETUP_MD.read_text(encoding="utf-8").splitlines()
    assert 0 < len(lines) < 100, f"SETUP.md has {len(lines)} lines (limit < 100)"


def test_skill_and_setup_commands_exist_in_dispatch() -> None:
    dispatched = _script_dispatch_commands(SCRIPT.read_text(encoding="utf-8"))
    assert {"setup", "uninstall", "doctor", "run", "version"} <= dispatched

    skill_text = SKILL_MD.read_text(encoding="utf-8")
    setup_text = SETUP_MD.read_text(encoding="utf-8")

    skill_cmds = set(_SCRIPT_CMD_RE.findall(skill_text)) | _commands_table_entries(skill_text)
    setup_cmds = set(_SCRIPT_CMD_RE.findall(setup_text))
    assert skill_cmds, "no commands parsed from SKILL.md"
    assert setup_cmds, "no commands parsed from SETUP.md"

    unknown_skill = sorted(skill_cmds - dispatched)
    unknown_setup = sorted(setup_cmds - dispatched)
    assert not unknown_skill, f"SKILL.md names unknown commands: {unknown_skill}"
    assert not unknown_setup, f"SETUP.md names unknown commands: {unknown_setup}"


def test_skill_relative_files_exist() -> None:
    _frontmatter, body = _split_frontmatter(SKILL_MD.read_text(encoding="utf-8"))
    targets = _relative_file_targets(body)
    names = {raw for raw, _path in targets}
    assert "SETUP.md" in names
    assert "references/engine-labels.md" in names

    missing = [f"{raw} -> {path}" for raw, path in targets if not path.exists()]
    assert not missing, f"SKILL.md points to missing files: {missing}"


def test_trigger_prompts_has_both_lists() -> None:
    assert PROMPTS_JSON.is_file(), "tests/data/skill_trigger_prompts.json is missing"
    data = json.loads(PROMPTS_JSON.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert set(data.keys()) == {"should", "should_not"}
    seen: set[str] = set()
    for key in ("should", "should_not"):
        items = data[key]
        assert isinstance(items, list), f"{key} must be a list"
        assert len(items) >= 10, f"{key} needs at least 10 prompts (got {len(items)})"
        for item in items:
            assert isinstance(item, str) and item.strip(), f"{key} contains an empty or non-string entry"
            norm = item.strip().lower()
            assert norm not in seen, f"duplicate prompt: {item!r}"
            seen.add(norm)
