"""harness/docs_pages.py: the generated documentation pages."""

import json
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))

import docs_pages  # noqa: E402

GENERATOR = ROOT / "harness" / "docs_pages.py"


@pytest.fixture(scope="module")
def built():
    return docs_pages.build(ROOT)


def tree(tmp_path: Path) -> Path:
    """A copy of everything a build reads and writes."""
    for rel in ("docs", "config/registry"):
        shutil.copytree(ROOT / rel, tmp_path / rel)
    for rel in ("config/cards.json", "kit/suite.json"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    return tmp_path


def run(*args):
    return subprocess.run([sys.executable, "-B", str(GENERATOR), *args], capture_output=True, text=True)


def registry_rows() -> int:
    return sum(len(json.loads(p.read_text(encoding="utf-8"))["profiles"])
               for p in (ROOT / "config" / "registry").glob("*.json"))


class Resources(HTMLParser):
    """Every attribute that would make a browser fetch something, and every inline script and style."""

    def __init__(self):
        super().__init__()
        self.fetches, self.inline, self.tags, self._in = [], [], [], None

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        for name, value in attrs:
            if name in ("src", "srcset", "poster", "data", "action", "background", "xlink:href", "formaction") \
                    or (name == "href" and tag != "a") or (name == "style") or name.startswith("on"):
                self.fetches.append((tag, name, value))
        if tag in ("script", "style"):
            self._in = tag

    def handle_endtag(self, tag):
        if tag == self._in:
            self._in = None

    def handle_data(self, data):
        if self._in:
            self.inline.append(data)


def parse(text: str) -> Resources:
    parser = Resources()
    parser.feed(text)
    parser.close()
    return parser


def test_committed_pages_match_a_fresh_build():
    result = run("--check")
    assert result.returncode == 0, result.stderr


def test_build_is_deterministic(built, tmp_path):
    assert docs_pages.build(ROOT) == built
    copy = tree(tmp_path)
    for seed in ("1", "2"):
        result = subprocess.run([sys.executable, "-B", str(GENERATOR), "--root", str(copy)], capture_output=True,
                                text=True, env={"PYTHONHASHSEED": seed, "PATH": "/usr/bin:/bin"})
        assert result.returncode == 0, result.stderr
        assert {n: (copy / "docs" / n).read_text(encoding="utf-8") for n in built} == built


def test_check_reports_edited_missing_and_sourceless_pages(tmp_path):
    copy = tree(tmp_path)
    assert run("--check", "--root", str(copy)).returncode == 0
    page = copy / "docs" / "running.html"
    original = page.read_bytes()

    page.write_bytes(original + b"<!-- hand edit -->\n")
    result = run("--check", "--root", str(copy))
    assert result.returncode == 1 and "running.html differs" in result.stderr
    assert page.read_bytes().endswith(b"<!-- hand edit -->\n"), "--check must not write"

    page.unlink()
    result = run("--check", "--root", str(copy))
    assert result.returncode == 1 and "running.html is missing" in result.stderr

    page.write_bytes(original)
    (copy / "docs" / "orphan.html").write_text("x", encoding="utf-8")
    result = run("--check", "--root", str(copy))
    assert result.returncode == 1 and "orphan.html has no source" in result.stderr


def test_a_registry_change_makes_check_fail(tmp_path):
    copy = tree(tmp_path)
    path = copy / "config" / "registry" / "a770.display.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    next(iter(data["profiles"].values()))["vram_gib_after_load"] = 1.25
    path.write_text(json.dumps(data), encoding="utf-8")
    result = run("--check", "--root", str(copy))
    assert result.returncode == 1 and "catalogue.html differs" in result.stderr


def test_a_registry_that_does_not_check_is_not_rendered(tmp_path):
    copy = tree(tmp_path)
    (copy / "config" / "registry" / "a770.display.json").write_text("{}", encoding="utf-8")
    result = run("--root", str(copy))
    assert result.returncode == 2 and "registry" in result.stderr


def test_registry_and_source_text_is_escaped(tmp_path):
    copy = tree(tmp_path)
    hostile = '"><script>alert(1)&'  # no slash: the registry check refuses one in a model name
    path = copy / "config" / "registry" / "a770.display.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    row = next(iter(data["profiles"].values()))
    row["model"] = row["measured_on"] = hostile
    path.write_text(json.dumps(data), encoding="utf-8")
    suite = copy / "kit" / "suite.json"
    stages = json.loads(suite.read_text(encoding="utf-8"))
    stages["stages"][0]["language"] = hostile
    suite.write_text(json.dumps(stages), encoding="utf-8")
    (copy / "docs" / "src" / "zz.md").write_text(
        '# A "title" & more\n\nCode `<script>alert(2)</script>`.\n\n```\n<script>alert(3)</script>\n```\n',
        encoding="utf-8")
    pages = docs_pages.build(copy)
    for name, text in pages.items():
        assert "<script>alert" not in text, name
        assert parse(text).tags.count("script") == (1 if name == "catalogue.html" else 0), name
    assert "&lt;script&gt;alert(1)" in pages["catalogue.html"]
    assert "&lt;script&gt;alert(1)" in pages["kit-tests.html"]
    assert "A &quot;title&quot; &amp; more" in pages["zz.html"]


@pytest.mark.parametrize("markdown", [
    "> quoted", "* starred item", "+ plus item", "some *emphasis* here", "some _emphasis_ here", "<div>raw</div>",
    "![image](x.html)", "[ref][1]", "[bad](javascript:alert)", "[bad](../x.md)", "[gone](nowhere.html)",
    "[gone](#no-such-heading)", "```\nunclosed", "~~~\nfence\n~~~", "| a |\nno rule", "| a | b |\n|---|---|\n| 1 |",
    "text\n---", "    indented code", "an `unclosed span", "**unclosed bold", "- item\nlazy continuation",
    "##### too deep", "<!-- generated: nothing -->", "a &amp; entity", "hard break  \nnext",
    "some __bold__ here", "_emphasis with `code` inside_", "__bold [link](running.html)__", "a ~strike~ here",
    "~struck `code`~", "[label]: https://example.org", "a [shortcut] reference", "[collapsed][]",
    "text\n-", "text\n=", "text\n  -", "## Heading ##", "## Heading #",
    "| a |\n|---|\n| `x|y` |", "| `a|b` | c |\n|---|---|\n| 1 | 2 |",
])
def test_unsupported_markdown_fails(tmp_path, markdown):
    copy = tree(tmp_path)
    (copy / "docs" / "src" / "zz.md").write_text(f"# Title\n\n{markdown}\n", encoding="utf-8")
    with pytest.raises(docs_pages.BuildError):
        docs_pages.build(copy)


def test_ordinary_underscores_tildes_hashes_and_escaped_pipes_render(tmp_path):
    copy = tree(tmp_path)
    (copy / "docs" / "src" / "zz.md").write_text(
        "# Title about C#\n\nkit_version is ~5 or ~6, in `~/x` and `__init__`.\n\n| `a\\|b` | c \\| d |\n|---|---|\n| 1 | 2 |\n",
        encoding="utf-8")
    page = docs_pages.build(copy)["zz.html"]
    assert "Title about C#</h1>" in page
    assert "kit_version is ~5 or ~6, in <code>~/x</code> and <code>__init__</code>." in page
    assert "<th><code>a|b</code></th><th>c | d</th>" in page


def test_an_unexpected_exception_exits_2(monkeypatch, capsys):
    def boom(root):
        raise KeyError("surprise")

    monkeypatch.setattr(docs_pages, "build", boom)
    assert docs_pages.main(["--check"]) == 2
    assert "unexpected error" in capsys.readouterr().err


def test_list_items_keep_nesting_code_and_paragraphs(tmp_path):
    copy = tree(tmp_path)
    (copy / "docs" / "src" / "zz.md").write_text(
        "# Title\n\n1. one\n\n   ```bash\n   run\n   ```\n\n   second paragraph\n\n2. two\n   - nested\n",
        encoding="utf-8")
    page = docs_pages.build(copy)["zz.html"]
    assert page.count("<ol>") == 1
    assert "<li><p>one</p>\n<pre><code>run</code></pre>\n<p>second paragraph</p></li>" in page
    assert "<li>two\n<ul>\n<li>nested</li>\n</ul></li>" in page


def test_every_readme_pages_link_resolves(built):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    links = re.findall(r"https://kanenasingreece\.github\.io/a770-builder/([^\s)#]*)(?:#([^\s)]*))?", readme)
    assert {"catalogue.html", "prerequisites.html", "security.html"} <= {page for page, _ in links}
    for page, anchor in links:
        assert page in built, page
        assert (ROOT / "docs" / page).is_file(), page
        assert not anchor or f'id="{anchor}"' in built[page], f"{page}#{anchor}"


def test_no_external_resource(built):
    for name, text in built.items():
        found = parse(text)
        assert not found.fetches, (name, found.fetches)
        assert not {"link", "img", "iframe", "object", "embed", "base"} & set(found.tags), name
        inline = "\n".join(found.inline)
        for needle in ("http://", "https://", "url(", "@import", "fetch(", "XMLHttpRequest", "WebSocket", "import("):
            assert needle not in inline, (name, needle)
        assert 'http-equiv="refresh"' not in text, name


def test_catalogue_has_one_row_per_registry_profile_and_its_filters(built):
    page = built["catalogue.html"]
    table = page.split('<table id="profiles">', 1)[1].split("</table>", 1)[0]
    rows = re.findall(r"<tr data-[^>]*>.*?</tr>", table)
    assert len(rows) == registry_rows()
    for name in ("target", "engine", "model", "profile", "ctx"):
        assert f'name="{name}"' in page
        assert all(f"data-{name}=" in row for row in rows)


def test_catalogue_numbers_name_their_context_or_depth(built):
    table = built["catalogue.html"].split('<table id="profiles">', 1)[1].split("</table>", 1)[0]
    for row in re.findall(r"<tr data-[^>]*>.*?</tr>", table):
        cells = re.findall(r"<td>(.*?)</td>", row)
        assert len(cells) == len(docs_pages.CATALOGUE_COLUMNS)
        assert re.fullmatch(r"[\d,]+ served \(.*\)", cells[4]), cells[4]
        assert cells[5] == "—" or re.search(r"GiB at [\d,]+ served", cells[5]), cells[5]
        assert cells[6] == "—" or cells[6].endswith("tok/s at 8k"), cells[6]
        assert cells[7] == "—" or re.search(r"tok/s at [\d.]+k$", cells[7]), cells[7]
