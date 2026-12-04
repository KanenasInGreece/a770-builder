#!/usr/bin/env python3
"""Build docs/*.html from docs/src/*.md, the profiles registry and kit/suite.json.

usage: docs_pages.py [--check] [--root DIR]

Every docs/src/<name>.md becomes docs/<name>.html. A line `<!-- generated: catalogue -->` is replaced by the table of
registry rows with its filters, and `<!-- generated: kit-stages -->` by the stages of kit/suite.json, so no number is
typed into a source. --check writes nothing and exits 1 when a committed page differs from a fresh build, is missing,
or has no source. A source, registry or link the builder cannot handle exits 2.

Only the Markdown the sources use is rendered: headings, paragraphs, `-` and numbered lists (nested), pipe tables,
fenced code, inline code, **bold** and [links](url). Other constructs are refused rather than passed through as text:
quotes, `*` and `+` lists, `*` and `_` emphasis, `__bold__`, strikethrough, raw HTML and entities, images, footnotes,
brackets that are not a link (so reference definitions and shortcut references), setext underlines and rules, closing
hashes on a heading, indented code, and a pipe inside a code span in a table cell unless written `\\|`. Standard
library only; the output depends on the inputs alone.
"""

import argparse
import contextlib
import html
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import profiles  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
# Navigation order. A source not named here is still built and listed after these.
NAV = ("catalogue", "profiling", "kit-tests", "running", "security", "prerequisites", "measurements")


class BuildError(Exception):
    """A construct, link or input the builder refuses to render."""


def esc(value) -> str:
    return html.escape(str(value), quote=True)


# ── inline ──────────────────────────────────────────────────────────────────────────────────────────────────

_LINK_TARGET = re.compile(r"(?:https?://[^\s()]+|#[A-Za-z0-9_-]+|[A-Za-z0-9_-]+\.html(?:#[A-Za-z0-9_-]+)?)")


def _code_end(text: str, start: int) -> int:
    if text.startswith("``", start):
        raise BuildError(f"double-backtick code span: {text!r}")
    end = text.find("`", start + 1)
    if end < 0:
        raise BuildError(f"unclosed code span: {text!r}")
    return end


def _find_outside_code(text: str, needle: str, start: int) -> int:
    i = start
    while i < len(text):
        if text[i] == "`":
            i = _code_end(text, i) + 1
        elif text.startswith(needle, i):
            return i
        else:
            i += 1
    return -1


def _check_plain(plain: str, text: str) -> None:
    if "*" in plain:
        raise BuildError(f"emphasis with `*` is not supported: {text!r}")
    if "<" in plain:
        raise BuildError(f"raw HTML or autolink is not supported: {text!r}")
    if "~~" in plain or "\\" in plain:
        raise BuildError(f"strikethrough or backslash escape is not supported: {text!r}")
    if re.search(r"&#?\w+;", plain):
        raise BuildError(f"HTML entity is not supported: {text!r}")
    if "[" in plain or "]" in plain:
        raise BuildError(f"image, footnote, reference or malformed link (a bracket that is not a link): {text!r}")


def _check_delimiters(text: str) -> None:
    """`_` and `~` pair across code spans and links, so they are judged on the whole text, those reduced to a letter."""
    skeleton, i = [], 0
    while i < len(text):
        if text[i] == "`":
            i = _code_end(text, i) + 1
            skeleton.append("c")
        else:
            skeleton.append(text[i])
            i += 1
    bare = re.sub(r"\]\([^()\s]*\)", "]", "".join(skeleton))
    # an underscore inside a word is text; any other one can open or close emphasis
    if any(not (m.start() and bare[m.start() - 1].isalnum() and bare[m.end():m.end() + 1].isalnum())
           for m in re.finditer(r"_+", bare)):
        raise BuildError(f"emphasis or bold with `_` is not supported: {text!r}")
    if re.search(r"~(?=[^\s~])[^~]*(?<=[^\s~])~", bare):
        raise BuildError(f"strikethrough with `~` is not supported: {text!r}")


def inline(text: str, in_link: bool = False) -> str:
    _check_delimiters(text)
    out: list[str] = []
    plain: list[str] = []

    def flush():
        chunk = "".join(plain)
        _check_plain(chunk, text)
        out.append(esc(chunk))
        plain.clear()

    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "`":
            end = _code_end(text, i)
            flush()
            out.append(f"<code>{esc(text[i + 1:end])}</code>")
            i = end + 1
            continue
        if text.startswith("**", i):
            end = _find_outside_code(text, "**", i + 2)
            if end < 0:
                raise BuildError(f"unclosed bold: {text!r}")
            flush()
            out.append(f"<strong>{inline(text[i + 2:end], in_link)}</strong>")
            i = end + 2
            continue
        if ch == "[" and not (plain and plain[-1] == "!"):
            close = _find_outside_code(text, "]", i + 1)
            if close >= 0 and text.startswith("(", close + 1):
                end = text.find(")", close + 2)
                url = text[close + 2:end] if end >= 0 else ""
                if in_link or not _LINK_TARGET.fullmatch(url):
                    raise BuildError(f"unsupported link target or nested link: {text!r}")
                flush()
                out.append(f'<a href="{esc(url)}">{inline(text[i + 1:close], True)}</a>')
                i = end + 1
                continue
        plain.append(ch)
        i += 1
    flush()
    return "".join(out)


# ── blocks ──────────────────────────────────────────────────────────────────────────────────────────────────

_HEADING = re.compile(r"(#{1,4}) +(\S.*)")
_ITEM = re.compile(r"(-|\d+\.) +(\S.*)")
_FENCE = re.compile(r"```([A-Za-z0-9_-]*)")
_GENERATED = re.compile(r"<!-- generated: ([a-z-]+) -->")
_TABLE_RULE = re.compile(r"\|(?: *:?-{3,}:? *\|)+")


def slug(heading: str) -> str:
    """The anchor GitHub would give this heading's source text."""
    plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "").replace("**", "")
    return re.sub(r"[^\w\- ]", "", plain.lower()).replace(" ", "-")


def _cells(line: str) -> list[str]:
    if not line.endswith("|"):
        raise BuildError(f"table row without a closing pipe: {line!r}")
    cells, cell, i = [], "", 1
    while i < len(line):
        if line.startswith("\\|", i):  # the one escape a table needs, inside a code span too
            cell += "|"
            i += 2
            continue
        if line[i] == "|":
            if cell.count("`") % 2:
                raise BuildError(f"a pipe inside a code span in a table cell must be written \\|: {line!r}")
            cells.append(cell.strip())
            cell = ""
        else:
            cell += line[i]
        i += 1
    if cell:
        raise BuildError(f"table row without a closing pipe: {line!r}")
    return cells


def table(head: list[str], rows: list[list[str]], attrs: str = "") -> str:
    """A table from cells that are already HTML."""
    lines = [f'<div class="wide"><table{attrs}>', "<thead><tr>" + "".join(f"<th>{c}</th>" for c in head) + "</tr></thead>",
             "<tbody>"]
    lines += ["<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows]
    lines += ["</tbody>", "</table></div>"]
    return "\n".join(lines)


class Page:
    def __init__(self, name: str, generators: dict):
        self.name = name
        self.generators = generators
        self.anchors: dict[str, int] = {}
        self.title = ""
        self.used: set[str] = set()

    def anchor(self, heading: str) -> str:
        base = slug(heading)
        seen = self.anchors.get(base)
        if seen is None:
            self.anchors[base] = 0
            return base
        self.anchors[base] = seen + 1
        extra = f"{base}-{seen + 1}"
        self.anchors[extra] = 0
        return extra

    def blocks(self, lines: list[str], tight: bool = False) -> list[str]:
        out: list[str] = []
        i = 0
        while i < len(lines):
            line = lines[i].rstrip()
            if not line:
                i += 1
                continue
            if line[0] in " \t":
                raise BuildError(f"{self.name}: unexpected indented line (indented code is not supported): {line!r}")
            marker = _GENERATED.fullmatch(line)
            if marker:
                kind = marker.group(1)
                if kind not in self.generators or kind in self.used:
                    raise BuildError(f"{self.name}: unknown or repeated generated block {kind!r}")
                self.used.add(kind)
                out.append(self.generators[kind]())
                i += 1
                continue
            if line.startswith("```"):
                i = self._fence(lines, i, out)
                continue
            heading = _HEADING.fullmatch(line)
            if heading:
                level, text = len(heading.group(1)), heading.group(2)
                if re.search(r"(?:^|\s)#+$", text):
                    raise BuildError(f"{self.name}: closing hashes on a heading are not supported: {line!r}")
                if level == 1:
                    if self.title:
                        raise BuildError(f"{self.name}: a second top-level heading")
                    self.title = text.replace("`", "")
                out.append(f'<h{level} id="{esc(self.anchor(text))}">{inline(text)}</h{level}>')
                i += 1
                continue
            if line.startswith("|"):
                i = self._table(lines, i, out)
                continue
            if _ITEM.fullmatch(line):
                i = self._list(lines, i, out)
                continue
            self._refuse(lines[i])
            para = [line]
            i += 1
            while i < len(lines) and lines[i].strip() and not self._starts_block(lines[i]):
                self._refuse(lines[i].lstrip() if lines[i].startswith(" ") else lines[i])
                para.append(lines[i].strip())
                i += 1
            body = inline(" ".join(para))
            out.append(body if tight else f"<p>{body}</p>")
        return out

    def _refuse(self, line: str) -> None:
        if re.match(r"(?:>|[*+] |#|<|~~~|(?:[-=]+|\*{3,}|_{3,})\s*$|\d+\) )", line):
            raise BuildError(f"{self.name}: unsupported Markdown: {line!r}")
        if line.endswith("  ") and line.strip():
            raise BuildError(f"{self.name}: trailing-space line break is not supported: {line!r}")

    @staticmethod
    def _starts_block(line: str) -> bool:
        return bool(line.startswith(("```", "|", "<!--")) or _HEADING.fullmatch(line.rstrip())
                    or _ITEM.fullmatch(line.rstrip()))

    def _fence(self, lines: list[str], i: int, out: list[str]) -> int:
        opening = _FENCE.fullmatch(lines[i].rstrip())
        if not opening:
            raise BuildError(f"{self.name}: unsupported code fence: {lines[i]!r}")
        body = []
        for j in range(i + 1, len(lines)):
            if lines[j].rstrip() == "```":
                out.append("<pre><code>" + esc("\n".join(body)) + "</code></pre>")
                return j + 1
            body.append(lines[j])
        raise BuildError(f"{self.name}: unclosed code fence")

    def _table(self, lines: list[str], i: int, out: list[str]) -> int:
        head = _cells(lines[i].rstrip())
        if i + 1 >= len(lines) or not _TABLE_RULE.fullmatch(lines[i + 1].rstrip()):
            raise BuildError(f"{self.name}: table without a separator row: {lines[i]!r}")
        if ":" in lines[i + 1] or len(_cells(lines[i + 1].rstrip())) != len(head):
            raise BuildError(f"{self.name}: table alignment or column mismatch: {lines[i + 1]!r}")
        rows = []
        i += 2
        while i < len(lines) and lines[i].startswith("|"):
            row = _cells(lines[i].rstrip())
            if len(row) != len(head):
                raise BuildError(f"{self.name}: table row has {len(row)} cells, not {len(head)}: {lines[i]!r}")
            rows.append([inline(c) for c in row])
            i += 1
        out.append(table([inline(c) for c in head], rows))
        return i

    def _list(self, lines: list[str], i: int, out: list[str]) -> int:
        first = _ITEM.fullmatch(lines[i].rstrip())
        ordered = first.group(1) != "-"
        items: list[list[str]] = []
        while i < len(lines):
            found = _ITEM.fullmatch(lines[i].rstrip())
            if not found or (found.group(1) != "-") != ordered:
                break
            width = found.start(2)
            item = [found.group(2)]
            i += 1
            while i < len(lines):
                if not lines[i].strip():
                    ahead = i
                    while ahead < len(lines) and not lines[ahead].strip():
                        ahead += 1
                    if ahead < len(lines) and lines[ahead].startswith(" " * width):
                        item.append("")
                        i += 1
                        continue
                    break
                if lines[i].startswith(" " * width):
                    item.append(lines[i][width:])
                    i += 1
                    continue
                if not self._starts_block(lines[i]):
                    raise BuildError(f"{self.name}: unindented line continues a list item: {lines[i]!r}")
                break
            items.append(item)
            ahead = i
            while ahead < len(lines) and not lines[ahead].strip():
                ahead += 1
            if ahead < len(lines):
                after = _ITEM.fullmatch(lines[ahead].rstrip())
                if after and (after.group(1) != "-") == ordered:
                    i = ahead
        tag = "ol" if ordered else "ul"
        start = int(first.group(1)[:-1]) if ordered else 1
        out.append(f'<{tag} start="{start}">' if start != 1 else f"<{tag}>")
        # an item with a blank line in it keeps its paragraphs apart
        out += ["<li>" + "\n".join(self.blocks(item, tight="" not in item)) + "</li>" for item in items]
        out.append(f"</{tag}>")
        return i


# ── generated blocks ────────────────────────────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _registry_at(root: Path):
    """Point harness/profiles.py's loaders at root for the duration of one build."""
    saved = (
        profiles.PROJECT_ROOT, profiles.REGISTRY_DIR, profiles.CARDS_FILE, profiles.READ_LOCAL_CARDS,
    )
    profiles.PROJECT_ROOT = root
    profiles.REGISTRY_DIR = root / "config" / "registry"
    profiles.CARDS_FILE = root / "config" / "cards.json"
    # A published page is built from the shipped registry only. A local card stays off the page.
    profiles.READ_LOCAL_CARDS = False
    try:
        yield
    finally:
        (
            profiles.PROJECT_ROOT, profiles.REGISTRY_DIR, profiles.CARDS_FILE, profiles.READ_LOCAL_CARDS,
        ) = saved


CATALOGUE_COLUMNS = (
    "Card and mode", "Profile", "Model", "Engine and backend", "Window served (useful)", "VRAM at served context",
    "Decode / prefill at 8k", "Decode / prefill at far end", "Measured on", "Instrument",
)

# Filtering only hides rows; without scripting the whole table is shown and the controls stay hidden.
CATALOGUE_SCRIPT = """(function () {
  var form = document.getElementById("filters");
  var rows = document.querySelectorAll("#profiles tbody tr");
  var count = document.getElementById("shown");
  function value(name) { return form.elements[name].value.trim().toLowerCase(); }
  function apply() {
    var target = value("target"), engine = value("engine"), model = value("model");
    var profile = value("profile"), ctx = value("ctx"), shown = 0;
    rows.forEach(function (row) {
      var d = row.dataset;
      var keep = (!target || d.target.toLowerCase() === target) &&
        (!engine || d.engine.toLowerCase() === engine) &&
        (!model || d.model.toLowerCase().indexOf(model) !== -1) &&
        (!profile || d.profile.toLowerCase().indexOf(profile) !== -1) &&
        (!ctx || d.ctx === ctx);
      row.hidden = !keep;
      if (keep) { shown += 1; }
    });
    count.textContent = shown + " of " + rows.length + " rows shown";
  }
  form.addEventListener("input", apply);
  form.addEventListener("change", apply);
  form.addEventListener("reset", function () { setTimeout(apply, 0); });
  form.addEventListener("submit", function (event) { event.preventDefault(); });
  form.hidden = false;
  apply();
})();"""


def _select(name: str, label: str, options: list[tuple[str, str]]) -> str:
    body = "".join(f'<option value="{esc(v)}">{esc(t)}</option>' for v, t in options)
    return f'<label>{esc(label)} <select name="{name}"><option value="">any</option>{body}</select></label>'


def catalogue_block() -> str:
    rows, errors = profiles._catalogue_rows()
    if errors:
        raise BuildError("registry: " + "; ".join(errors))
    if not rows:
        raise BuildError("registry: no rows")
    body, targets, engines, contexts = [], set(), set(), set()
    for r in rows:
        prof = r["prof"]
        target = f"{r['card']} {r['mode']}"
        engine = prof.get("engine") or "not recorded"
        ctx = prof["ctx"]
        targets.add(target)
        engines.add(engine)
        contexts.add(ctx)
        useful = prof.get("useful_ctx")
        window = f"{ctx:,} served ({f'~{useful // 1000}k useful' if useful else 'useful not recorded'})"
        name = f"<code>{esc(r['name'])}</code>"
        if prof.get("operator_override"):
            name += " (operator override)"
        cells = [
            esc(target), name, esc(prof["model"]), esc(f"{engine}, {prof['backend']}"), esc(window),
            esc(profiles._vram_cell(prof)), esc(profiles._8k_cell(prof["speed"])),
            esc(profiles._far_end_cell(prof["speed"])), esc(prof.get("measured_on", "")),
            esc(prof.get("instrument", "")),
        ]
        data = {"target": target, "engine": engine, "model": prof["model"], "profile": r["name"], "ctx": ctx}
        attrs = "".join(f' data-{k}="{esc(v)}"' for k, v in data.items())
        body.append(f"<tr{attrs}>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    controls = [
        _select("target", "Card target", [(t, t) for t in sorted(targets)]),
        _select("engine", "Engine", [(e, e) for e in sorted(engines)]),
        '<label>Model name <input type="search" name="model"></label>',
        '<label>Profile id <input type="search" name="profile"></label>',
        _select("ctx", "Served context", [(str(c), f"{c:,}") for c in sorted(contexts)]),
        '<button type="reset">Clear</button>',
        '<output id="shown"></output>',
    ]
    return "\n".join(
        ['<form id="filters" hidden>', *controls, "</form>", '<div class="wide"><table id="profiles">',
         "<thead><tr>" + "".join(f"<th>{esc(c)}</th>" for c in CATALOGUE_COLUMNS) + "</tr></thead>",
         "<tbody>", *body, "</tbody>", "</table></div>",
         "<p>Speeds are in tokens per second.</p>", f"<script>\n{CATALOGUE_SCRIPT}\n</script>"])


def kit_stages_block(root: Path) -> str:
    path = root / "kit" / "suite.json"
    try:
        suite = json.loads(path.read_text(encoding="utf-8"))
        rows = []
        for stage in suite["stages"]:
            grader = stage["grader"]
            conformance = grader["conformance"]
            rows.append([
                f"<code>{esc(stage['id'])}</code>",
                esc(stage["language"]),
                "yes" if stage["counts_toward_pass"] else "no",
                f"<code>{esc(grader['working'])}</code>",
                f"<code>{esc(conformance)}</code>" if conformance else "none",
                esc(f"{grader['budget_lines']} lines"),
                esc(", ".join(stage["axes"])),
                ", ".join(f"<code>{esc(h)}</code>" for h in stage["hidden"]),
            ])
        head = ["Stage", "Language", "Counts toward pass", "Working command", "Conformance command", "Line budget",
                "Reviewer axes", "Hidden grader"]
        note = f"<p>These are the stages of <code>{esc(profiles.kit_instrument(path))}</code>.</p>"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BuildError(f"{path}: {exc!r}") from exc
    return note + "\n" + table(head, rows)


# ── pages ───────────────────────────────────────────────────────────────────────────────────────────────────

CSS = """:root { color-scheme: light dark; --bg: #fff; --fg: #1d2127; --muted: #5b6370; --line: #d5d9e0;
  --code: #f2f4f7; --link: #0b5cad; }
@media (prefers-color-scheme: dark) { :root { --bg: #14171c; --fg: #e3e6eb; --muted: #9aa3b0; --line: #333a45;
  --code: #1f242c; --link: #79b8ff; } }
body { margin: 0 auto; max-width: 62rem; padding: 1rem; background: var(--bg); color: var(--fg);
  font: 16px/1.55 system-ui, sans-serif; }
body.catalogue { max-width: 100rem; }
a { color: var(--link); }
nav { display: flex; flex-wrap: wrap; gap: 0.25rem 1rem; border-bottom: 1px solid var(--line); padding-bottom: 0.5rem; }
nav a[aria-current] { font-weight: 600; }
h1, h2, h3, h4 { line-height: 1.25; }
code { font-family: ui-monospace, monospace; font-size: 0.9em; background: var(--code); padding: 0 0.2em;
  overflow-wrap: anywhere; }
pre { background: var(--code); padding: 0.75rem; overflow-x: auto; }
pre code { padding: 0; overflow-wrap: normal; }
.wide { overflow-x: auto; }
table { border-collapse: collapse; font-size: 0.9rem; }
th, td { border: 1px solid var(--line); padding: 0.35rem 0.5rem; text-align: left; vertical-align: top; }
td code { overflow-wrap: normal; }
form { display: flex; flex-wrap: wrap; gap: 0.5rem 1rem; align-items: end; margin-bottom: 0.75rem; }
form[hidden] { display: none; }
label { display: flex; flex-direction: column; font-size: 0.85rem; color: var(--muted); }
footer { margin-top: 2rem; border-top: 1px solid var(--line); color: var(--muted); font-size: 0.85rem; }"""


def _document(name: str, title: str, body: str, nav: list[tuple[str, str]]) -> str:
    links = "".join(
        f'<a href="{esc(n)}.html"{" aria-current=" + chr(34) + "page" + chr(34) if n == name else ""}>{esc(t)}</a>'
        for n, t in nav)
    return (
        "<!DOCTYPE html>\n"
        "<!-- Generated by harness/docs_pages.py. Do not edit: change docs/src or the registry and rebuild. -->\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{esc(title)} — a770-builder</title>\n<style>\n{CSS}\n</style>\n</head>\n"
        f'<body class="{esc(name)}">\n<nav>{links}'
        '<a href="https://github.com/KanenasInGreece/a770-builder">Repository</a></nav>\n'
        f"<main>\n{body}\n</main>\n"
        "<footer><p>Generated from the repository's page sources and profiles registry.</p></footer>\n"
        "</body>\n</html>\n"
    )


def build(root: Path) -> dict[str, str]:
    """{file name under docs/: page text} for every source, or BuildError."""
    root = Path(root).resolve()
    sources = sorted((root / "docs" / "src").glob("*.md"))
    if not sources:
        raise BuildError(f"no sources under {root / 'docs' / 'src'}")
    generators = {"catalogue": catalogue_block, "kit-stages": lambda: kit_stages_block(root)}
    pages, bodies = {}, {}
    with _registry_at(root):
        for source in sources:
            page = Page(source.stem, generators)
            body = "\n".join(page.blocks(source.read_text(encoding="utf-8").split("\n")))
            if not page.title:
                raise BuildError(f"{source.name}: no top-level heading")
            pages[source.stem] = page
            bodies[source.stem] = body
    order = [n for n in NAV if n in pages] + sorted(n for n in pages if n not in NAV)
    nav = [(n, pages[n].title) for n in order]
    # every link between pages and into a page must land
    for name, body in bodies.items():
        for href in re.findall(r'<a href="([^"]*)"', body):
            if href.startswith(("http://", "https://")):
                continue
            target, _, anchor = href.partition("#")
            other = target[:-len(".html")] if target else name
            if other not in pages:
                raise BuildError(f"{name}.md links {href}: no source for that page")
            if anchor and anchor not in pages[other].anchors:
                raise BuildError(f"{name}.md links {href}: no such heading")
    return {f"{name}.html": _document(name, pages[name].title, bodies[name], nav) for name in order}


def check(root: Path, built: dict[str, str]) -> list[str]:
    docs = Path(root) / "docs"
    problems = []
    for name, text in built.items():
        path = docs / name
        if not path.is_file():
            problems.append(f"docs/{name} is missing")
        elif path.read_bytes() != text.encode("utf-8"):
            problems.append(f"docs/{name} differs from a fresh build")
    problems += [f"docs/{p.name} has no source" for p in sorted(docs.glob("*.html")) if p.name not in built]
    return problems


def main(argv=None) -> int:
    """Exit 2 on anything the build did not expect, so that it never reads as the 1 of a stale page."""
    try:
        return _main(argv)
    except Exception as exc:
        print(f"docs_pages: unexpected error: {exc!r}", file=sys.stderr)
        return 2


def _main(argv) -> int:
    parser = argparse.ArgumentParser(description="Build docs/*.html from docs/src and the profiles registry")
    parser.add_argument("--check", action="store_true", help="Write nothing; exit 1 when the committed pages differ")
    parser.add_argument("--root", default=str(REPO_ROOT), help="Project root to read and write")
    args = parser.parse_args(argv)
    root = Path(args.root)
    try:
        built = build(root)
    except (BuildError, OSError, UnicodeError) as exc:
        print(f"docs_pages: {exc}", file=sys.stderr)
        return 2
    if args.check:
        problems = check(root, built)
        for problem in problems:
            print(f"docs_pages: {problem}", file=sys.stderr)
        if problems:
            print("docs_pages: rebuild with: python3 harness/docs_pages.py", file=sys.stderr)
        return 1 if problems else 0
    for name, text in built.items():
        (root / "docs" / name).write_bytes(text.encode("utf-8"))
        print(f"docs/{name}")
    stale = [p.name for p in sorted((root / "docs").glob("*.html")) if p.name not in built]
    for name in stale:
        print(f"docs_pages: docs/{name} has no source; remove it", file=sys.stderr)
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main())
