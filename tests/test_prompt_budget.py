"""Tests for harness/prompt_budget.py, the estimator behind every long prompt the ladder sends.

`curve` reads llama-bench's own results file in each of the shapes those files come in: a top-level list, an
object carrying `raw`, rows naming their speed `avg_ts` or `t/s`. A document that is none of those, or a file
that cannot be read at all, gives an empty curve rather than an exception.

`prefill_seconds` integrates seconds-per-token against depth. It needs two depths that were really measured, and
counts only readings above zero, so a curve with one usable depth reports no estimate instead of extrapolating
from the synthetic shallow anchor at the shallow rate. On the curve the shipped 9B row was measured from, it
returns the prefill times that model's own runs took.

`decode_seconds` budgets generation at the slowest measured rate above zero, so a deep prompt is never
provisioned at a shallow depth's decode speed, and a reading of 0.0 is ignored rather than dividing by zero or
discarding the readings that are usable.

`budget` prints a deadline and says how it got it. With no usable curve the deadline is the fixed generous
`UNMEASURED_BUDGET_S`, which stands above the slowest profile's own time for a 100,000-token prompt, and a
`--bench` file that was given and could not be used says so instead of quietly becoming that same fallback.

`fit` cuts the corpus to a real token count with the server's own tokeniser. It is bounded on both sides: a
prompt over the target is refused, and so is one far under it, so no run reports a prompt as the size it asked
for when the tokeniser says otherwise.

Offline: synthetic bench files and a stubbed token count, no card and no server.
"""
import importlib.util
import json
import pathlib
import sys

import pytest

MOD = pathlib.Path(__file__).resolve().parent.parent / "harness" / "prompt_budget.py"


def load():
    spec = importlib.util.spec_from_file_location("prompt_budget_under_test", MOD)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


NINE_B = [  # the 9B's own llama-bench rows, as that model measured on this card
    {"n_depth": 0, "n_prompt": 8192, "n_gen": 0, "avg_ts": 575.906343},
    {"n_depth": 0, "n_prompt": 0, "n_gen": 128, "avg_ts": 45.772166},
    {"n_depth": 8192, "n_prompt": 8192, "n_gen": 0, "avg_ts": 414.080038},
    {"n_depth": 8192, "n_prompt": 0, "n_gen": 128, "avg_ts": 36.399182},
    {"n_depth": 32768, "n_prompt": 8192, "n_gen": 0, "avg_ts": 218.792395},
    {"n_depth": 32768, "n_prompt": 0, "n_gen": 128, "avg_ts": 23.11061},
    {"n_depth": 100000, "n_prompt": 8192, "n_gen": 0, "avg_ts": 89.263201},
    {"n_depth": 100000, "n_prompt": 0, "n_gen": 128, "avg_ts": 11.621887},
]


def write(tmp_path, name, doc):
    p = tmp_path / name
    p.write_text(json.dumps(doc))
    return str(p)


def test_a_bench_file_that_is_a_bare_list_is_read_not_crashed_on(tmp_path):
    """A llama-bench results file can be a top-level list, the shape the serious profile's own file comes in."""
    m = load()
    at = m.curve(write(tmp_path, "list.json", NINE_B))
    assert at, "a top-level-list bench file must produce a curve"
    assert 8192 in at and at[8192]["pp"] == pytest.approx(414.080038)


def test_the_unmeasured_fallback_is_not_shorter_than_a_real_deep_run(tmp_path):
    """The slowest profile needs about 4,650 s for a 100,000-token prompt: the fallback stands above that."""
    m = load()
    assert m.UNMEASURED_BUDGET_S >= 4700


def test_one_measured_depth_is_refused_not_extrapolated_flat(tmp_path):
    """The slope comes from readings that were really taken, never from the synthetic depth-zero anchor."""
    m = load()
    at = m.curve(write(tmp_path, "one.json", [{"n_depth": 8192, "n_prompt": 8192, "n_gen": 0, "avg_ts": 414.08}]))
    seconds, _ = m.prefill_seconds(at, 100000)
    assert seconds is None, "a single measured depth cannot be extrapolated; it must report no estimate"


def test_two_measured_depths_still_estimate(tmp_path):
    m = load()
    at = m.curve(write(tmp_path, "two.json", NINE_B[:6]))
    seconds, extrapolated = m.prefill_seconds(at, 100000)
    assert seconds is not None and seconds > 0
    assert extrapolated is True


def test_the_measured_nine_b_curve_still_integrates_to_what_the_card_measured(tmp_path):
    """The measured 9B curve integrates to the prefill times that model's own runs took."""
    m = load()
    at = m.curve(write(tmp_path, "9b.json", NINE_B))
    at_100k, _ = m.prefill_seconds(at, 100000)
    at_132k, _ = m.prefill_seconds(at, 132865)
    assert at_100k == pytest.approx(633, abs=25), f"100k prefill should be ~633 s, got {at_100k}"
    assert at_132k == pytest.approx(1055, abs=40), f"132,865 prefill should be ~1055 s, got {at_132k}"


def test_decode_is_budgeted_at_the_slowest_measured_rate(tmp_path):
    """A deep prompt is budgeted at the slowest measured decode rate, not at the rate nearest below its depth."""
    m = load()
    at = m.curve(write(tmp_path, "9b.json", NINE_B))
    slowest = min(v["tg"] for v in at.values() if "tg" in v)
    assert m.decode_seconds(at, 99000, 320) == pytest.approx(320 / slowest, rel=0.01)


def test_fit_refuses_a_prompt_far_under_the_target(monkeypatch, tmp_path):
    """`fit` is bounded below as well as above: a prompt far under the target is refused, never written."""
    m = load()
    corpus = tmp_path / "c.py"
    corpus.write_text("def a():\n    return 1\n" * 20000)
    out = tmp_path / "out.txt"

    calls = {"n": 0}

    def liar(url, key, text, tokenize="llama", model="", tokenizer=""):  # honest when small, wild when large
        calls["n"] += 1
        return len(text) // 3 if len(text) < 5000 else 10 ** 7

    monkeypatch.setattr(m, "count_tokens", liar)
    args = type("A", (), {"corpus": str(corpus), "target": 100000, "out": str(out),
                          "plant_file": None, "plant_at": 0.85, "overhead": 256,
                          "url": "http://127.0.0.1:1", "key": ""})()
    assert m.fit(args) == 2, "a prompt far under the target must be refused, not written and reported as the target"


def test_fit_never_exceeds_the_target(monkeypatch, tmp_path):
    m = load()
    corpus = tmp_path / "c.py"
    corpus.write_text("def a():\n    return 1\n" * 40000)
    out = tmp_path / "out.txt"
    monkeypatch.setattr(m, "count_tokens", lambda url, key, text, tokenize="llama", model="", tokenizer="": len(text) // 3)
    args = type("A", (), {"corpus": str(corpus), "target": 20000, "out": str(out),
                          "plant_file": None, "plant_at": 0.85, "overhead": 64,
                          "url": "http://127.0.0.1:1", "key": ""})()
    assert m.fit(args) == 0
    assert len(out.read_text()) // 3 <= 20000 - 64


def test_a_bench_that_was_given_but_is_unusable_is_not_silently_the_same_as_none(tmp_path, capsys):
    """A --bench file that was given and could not be used says so, rather than quietly becoming the fallback."""
    m = load()
    args = type("A", (), {"bench": str(tmp_path / "does-not-exist.json"), "tokens": 98000,
                          "gen": 320, "safety": 1.5, "floor": 300, "cap": 7200})()
    m.budget(args)
    err = capsys.readouterr().err
    assert "UNMEASURED" in err
    assert "does-not-exist.json" in err or "no usable curve" in err.lower(), \
        "the note must name that a --bench was given and could not be used"


def test_rows_using_the_t_per_s_field_name_are_read(tmp_path):
    """The same results files name their speed avg_ts or t/s, and the estimator reads either one."""
    m = load()
    rows = [{"n_depth": d, "n_prompt": 8192, "n_gen": 0, "t/s": v} for d, v in ((0, 575.9), (8192, 414.1))]
    at = m.curve(write(tmp_path, "ts.json", rows))
    assert at and at[8192]["pp"] == pytest.approx(414.1)


# ── the readings a curve must survive: a rate of zero, and a document that is no bench file at all ──────

def test_decode_survives_a_measured_rate_of_zero():
    """A generation rate of 0.0 is unusable, not authoritative.

    It is ignored rather than divided by, and it never discards the readings that are usable. A curve
    whose only generation reading is 0.0 budgets no decode time at all.
    """
    m = load()
    at = {0: {"pp": 500.0, "tg": 40.0}, 8192: {"pp": 400.0, "tg": 0.0}}
    assert m.decode_seconds(at, 5000, 320) == pytest.approx(320 / 40.0)
    at3 = {0: {"pp": 500.0, "tg": 40.0}, 8192: {"pp": 400.0, "tg": 0.0}, 32768: {"pp": 200.0, "tg": 20.0}}
    assert m.decode_seconds(at3, 99000, 320) == pytest.approx(320 / 20.0)
    assert m.decode_seconds({0: {"pp": 500.0, "tg": 0.0}}, 5000, 320) == 0.0


def test_curve_survives_a_bench_file_that_is_neither_list_nor_object(tmp_path):
    """A document that is neither list nor object gives an empty curve, never an AttributeError."""
    m = load()
    for doc in (123, "not a bench file", None):
        p = tmp_path / "odd.json"
        p.write_text(json.dumps(doc))
        assert m.curve(str(p)) == {}


def test_a_zero_speed_reading_cannot_revive_the_flat_extrapolation(tmp_path):
    """The two-real-depths guard applies after the filter that drops rates of zero, so a curve left with
    one usable depth reports no estimate instead of extrapolating from the anchor at the shallow rate."""
    m = load()
    at = {8192: {"pp": 414.08}, 32768: {"pp": 0.0}}
    seconds, _ = m.prefill_seconds(at, 100000)
    assert seconds is None, "only one usable depth remains after filtering — that cannot be extrapolated"


def test_llama_tokenize_posts_content(monkeypatch):
    m = load()
    seen = {}

    def fake(url, key, path, payload):
        seen["payload"] = payload
        return {"tokens": [1, 2, 3]}

    monkeypatch.setattr(m, "_post", fake)
    assert m.count_tokens("http://127.0.0.1:9", "", "hello") == 3
    assert seen["payload"] == {"content": "hello"}


def test_prepare_tokenizer_keeps_an_older_tokenizer_and_compiles_a_newer_one():
    """Pre-1.0 exposes no_truncation, no_padding and encode. 1.0 sets truncation and padding and compiles."""
    m = load()

    class Older:
        def __init__(self):
            self.called = []

        def no_truncation(self):
            self.called.append("no_truncation")

        def no_padding(self):
            self.called.append("no_padding")

        def encode(self, text, add_special_tokens=True):
            assert text == "hello" and add_special_tokens is False
            return "older"

    older = Older()
    assert m._prepare_tokenizer(older) is older
    assert older.called == ["no_truncation", "no_padding"]
    assert older.encode("hello", add_special_tokens=False) == "older"

    class Compiled:
        def encode(self, text, add_special_tokens=True):
            assert text == "hello" and add_special_tokens is False
            return "compiled"

    class Newer:
        def __init__(self):
            self.truncation = "saved"
            self.padding = "saved"

        def compile(self):
            assert self.truncation is None and self.padding is None
            return Compiled()

    prepared = m._prepare_tokenizer(Newer())
    assert prepared.encode("hello", add_special_tokens=False) == "compiled"


def test_load_tokenizer_prepares_and_caches_both_interfaces(monkeypatch, tmp_path):
    """from_file is prepared once. A later count uses the cached tokenizer, older or compiled."""
    import types

    m = load()

    class Ids:
        def __init__(self, ids):
            self.ids = ids

    class Older:
        def no_truncation(self):
            self.cleared_truncation = True

        def no_padding(self):
            self.cleared_padding = True

        def encode(self, text, add_special_tokens=True):
            assert self.cleared_truncation and self.cleared_padding
            assert add_special_tokens is False
            return Ids([1, 2, 3])

    class Compiled:
        def encode(self, text, add_special_tokens=True):
            assert add_special_tokens is False
            return Ids([9])

    class Newer:
        def __init__(self):
            self.truncation = "saved"
            self.padding = "saved"

        def compile(self):
            assert self.truncation is None and self.padding is None
            return Compiled()

    built = []

    def install(factory, path):
        module = types.ModuleType("tokenizers")

        class Tokenizer:
            @staticmethod
            def from_file(asked):
                assert asked == path
                built.append(asked)
                return factory()

        module.Tokenizer = Tokenizer
        monkeypatch.setitem(sys.modules, "tokenizers", module)

    older_path = str(tmp_path / "older" / "tokenizer.json")
    pathlib.Path(older_path).parent.mkdir()
    pathlib.Path(older_path).write_text("{}", encoding="utf-8")
    install(Older, older_path)
    loaded = m._load_tokenizer(older_path)
    assert loaded.encode("hello", add_special_tokens=False).ids == [1, 2, 3]
    assert m._load_tokenizer(older_path) is loaded
    assert built == [older_path]

    m._TOKENIZER_CACHE.clear()
    built.clear()
    newer_path = str(tmp_path / "newer" / "tokenizer.json")
    pathlib.Path(newer_path).parent.mkdir()
    pathlib.Path(newer_path).write_text("{}", encoding="utf-8")
    install(Newer, newer_path)
    compiled = m._load_tokenizer(newer_path)
    assert compiled.encode("hello", add_special_tokens=False).ids == [9]
    assert m._load_tokenizer(newer_path) is compiled
    assert built == [newer_path]


def test_openai_count_does_not_post_tokenize(monkeypatch, tmp_path):
    """openai counts from tokenizer.json with add_special_tokens false. It does not post /tokenize."""
    m = load()
    tokdir = tmp_path / "model"
    tokdir.mkdir()
    (tokdir / "tokenizer.json").write_text("{}", encoding="utf-8")

    def boom(*_a, **_k):
        raise AssertionError("_post must not run")

    class _Ids:
        ids = [1, 2, 3]

    class _Fake:
        def encode(self, text, add_special_tokens=True):
            assert text == "hello"
            assert add_special_tokens is False
            return _Ids()

    monkeypatch.setattr(m, "_post", boom)
    monkeypatch.setattr(m, "_load_tokenizer", lambda _path: _Fake())
    assert m.count_tokens("http://127.0.0.1:9", "", "hello", "openai", "qwen", str(tokdir)) == 3


def test_openai_without_a_tokenizer_raises():
    m = load()
    with pytest.raises(ValueError):
        m.count_tokens("http://127.0.0.1:9", "", "hello", "openai", "", "")


def test_openai_directory_without_tokenizer_json_raises(tmp_path):
    m = load()
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError):
        m.count_tokens("http://127.0.0.1:9", "", "hello", "openai", "", str(empty))


def test_openai_import_error_reexecs_once_and_the_child_does_not(monkeypatch):
    """An ImportError from the tokenizer import re-execs once. The child marker does not re-exec."""
    import builtins

    m = load()
    seen = []
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "tokenizers":
            raise ImportError("no tokenizers")
        return real_import(name, globals, locals, fromlist, level)

    def fake_exec(_file, args):
        seen.append(list(args))
        raise RuntimeError("execvp does not return")

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(m.os, "execvp", fake_exec)
    monkeypatch.setattr(m.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    os_mod = m.os
    os_mod.environ.pop(m._TOKENIZERS_CHILD, None)
    try:
        with pytest.raises(RuntimeError, match="does not return"):
            m._load_tokenizer("/tmp/tokenizer.json")
        assert seen and seen[0][:5] == ["uv", "run", "--with", "tokenizers", "python3"]
        assert os_mod.environ.get(m._TOKENIZERS_CHILD) == "1"

        seen.clear()
        with pytest.raises(ValueError, match="missing module: tokenizers"):
            m._load_tokenizer("/tmp/tokenizer.json")
        assert seen == []
    finally:
        os_mod.environ.pop(m._TOKENIZERS_CHILD, None)


def test_fit_reads_the_key_file_when_key_is_absent_and_keeps_an_explicit_key(monkeypatch, tmp_path, capsys):
    """An absent --key is the first line of A770B_API_KEY_FILE. A passed --key wins. Neither is printed."""
    m = load()
    corpus = tmp_path / "c.py"
    corpus.write_text("def a():\n    return 1\n")
    out = tmp_path / "out.txt"
    keyfile = tmp_path / "api.key"
    keyfile.write_text("from-file\nignored\n", encoding="utf-8")
    seen = {}

    def grab(url, key, text, tokenize="llama", model="", tokenizer=""):
        seen["key"] = key
        return max(1, len(text) // 3)

    monkeypatch.setattr(m, "count_tokens", grab)
    monkeypatch.setenv("A770B_API_KEY_FILE", str(keyfile))
    absent = type("A", (), {
        "corpus": str(corpus), "target": 8, "out": str(out), "plant_file": None, "plant_at": 0.85,
        "overhead": 0, "url": "http://127.0.0.1:1", "key": None, "tokenize": "llama", "model": "",
        "tokenizer": "",
    })()
    m.fit(absent)
    assert seen["key"] == "from-file"
    explicit = type("A", (), {
        "corpus": str(corpus), "target": 8, "out": str(out), "plant_file": None, "plant_at": 0.85,
        "overhead": 0, "url": "http://127.0.0.1:1", "key": "from-arg", "tokenize": "llama", "model": "",
        "tokenizer": "",
    })()
    m.fit(explicit)
    assert seen["key"] == "from-arg"
    err = capsys.readouterr().err
    assert "from-file" not in err
    assert "from-arg" not in err


def test_fit_openai_without_a_tokenizer_does_not_blame_the_server(monkeypatch, capsys):
    m = load()

    def boom(*_a, **_k):
        raise AssertionError("_post must not run")

    monkeypatch.setattr(m, "_post", boom)
    args = type("A", (), {
        "corpus": "missing", "target": 100, "out": "out", "plant_file": None, "plant_at": 0.85,
        "overhead": 0, "url": "http://127.0.0.1:9", "key": "", "tokenize": "openai",
        "model": "served-name", "tokenizer": "",
    })()
    assert m.fit(args) == 2
    err = capsys.readouterr().err
    assert "tokenizer directory" in err
    assert "/tokenize" not in err
