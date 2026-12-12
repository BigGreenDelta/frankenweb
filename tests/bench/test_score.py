"""The bake-off scorer on hand-made Markdown and HTML."""

import math
from urllib.parse import unquote

import pytest
from fixtures import Page
from score import (
    code_blocks,
    corpus_checks,
    fragment_links_keep_path,
    link_targets,
    links_kept,
    list_items,
    main_region,
    norm_url,
    plain,
    score_page,
    summarise,
    table_rows,
)

URL = "https://docs.example.org/3/library/page.html"


def page(expect: dict | None = None, bench: dict | None = None, html: str = "", **kw) -> Page:
    return Page(
        id=kw.get("id", "p"),
        url=kw.get("url", URL),
        html=html,
        title=kw.get("title", "Page Title"),
        expect=expect or {},
        bench=bench or {},
        stress=kw.get("stress", False),
    )


# ---------------------------------------------------------------- Markdown parsing


def test_link_targets_kinds() -> None:
    md = (
        "See [a](https://a.example/x) and [b](<https://b.example/y z>) "
        "and [c](https://en.wikipedia.org/wiki/String_(computer_science)) "
        '[d](/rel "title") ![img](https://img.example/i.png) <https://auto.example/> '
        "[![logo](l.png)](https://wrapped.example/) [r][ref]\n\n[ref]: https://ref.example/\n"
    )
    got = [unquote(t) for t in link_targets(md)]
    assert "https://a.example/x" in got
    assert "https://b.example/y z" in got
    assert "https://en.wikipedia.org/wiki/String_(computer_science)" in got
    assert "/rel" in got
    assert "https://auto.example/" in got
    assert "https://wrapped.example/" in got
    assert "https://ref.example/" in got
    assert "https://img.example/i.png" not in got
    assert "l.png" not in got
    # Link syntax inside code is not a link.
    assert link_targets("```\n[x](https://code.example/)\n```\n`[y](https://y.example/)`\n") == []


def test_plain_strips_inline_markup() -> None:
    assert (
        plain("**bold** [`x or y`](u) FIRST\\_COMPLETED  _it_") == "bold x or y FIRST_COMPLETED it"
    )


def test_table_rows_and_lists() -> None:
    md = "| a | b |\n|---|---|\n| `x or y` | 1 |\n\ntext | not a row\n"
    assert table_rows(md) == ["a | b", "x or y | 1"]
    # GFM without outer pipes (html2text writes this form).
    bare = "intro\n\nUPC| a897\n---|---\nTax| 0.00\n\nafter | not a row\n"
    assert table_rows(bare) == ["UPC | a897", "Tax | 0.00"]
    md = "- first item\n  continues here\n- second\n\n1. numbered\n\npara\n"
    assert list_items(md) == ["first item continues here", "second", "numbered"]
    # A nested item is its own item; the outer item keeps only its own text.
    assert list_items("- outer\n  - inner\n") == ["inner", "outer"]


def test_structure_inside_code_does_not_count() -> None:
    fenced = "```\n| a | b |\n|---|---|\n| x or y | 1 |\n- not an item\n```\n"
    assert table_rows(fenced) == []
    assert list_items(fenced) == []
    indented = "para\n\n    | a | b |\n    |---|---|\n    - not an item\n"
    assert table_rows(indented) == []
    assert list_items(indented) == []


def test_lists_and_tables_inside_block_quotes_count() -> None:
    assert list_items("> - a coroutine object\n> - second\n") == ["a coroutine object", "second"]
    assert table_rows("> | a | b |\n> |---|---|\n> | UPC | 1 |\n") == ["a | b", "UPC | 1"]


def test_code_blocks_fenced_and_indented() -> None:
    md = "intro\n\n```python\nasync def main():\n    pass\n```\n\n    indented code\n\nafter\n"
    blocks = code_blocks(md)
    assert any("async def main():" in b for b in blocks)
    assert any("indented code" in b for b in blocks)
    # An unclosed fence runs to the end of the document.
    assert code_blocks("text\n\n```\nprint(1)\n") == ["print(1)"]
    # A longer fence holds a shorter one; the closing fence needs at least the same length.
    nested = code_blocks("````\n```\nGET / HTTP/1.1\n```\n````\n")
    assert nested == ["```\nGET / HTTP/1.1\n```"]
    # A list item's indented continuation is not code.
    assert code_blocks("- item\n\n    more of the item\n") == []


def test_fragment_links_keep_path() -> None:
    ok, _ = fragment_links_keep_path(URL, [f"{URL}#a", "other.html"])
    assert ok
    ok, detail = fragment_links_keep_path(URL, ["#a", f"{URL}#b"])
    assert not ok and "bare" in detail
    ok, _ = fragment_links_keep_path(URL, ["https://elsewhere.example/"])
    assert not ok
    # A fragment link to another page does not show this page's links keep their path.
    ok, detail = fragment_links_keep_path(URL, ["https://elsewhere.example/other.html#a"])
    assert not ok and detail.startswith("0 ")


# ---------------------------------------------------------------- HTML side


def test_main_region_unclosed_and_nested_tags() -> None:
    html = (
        "<html><head><title>T</title><style>.x{}</style></head><body>"
        "<nav>Menu <a href='/home'>Home</a></nav>"
        "<div class='wrap main-col'><div>inner<p>para one<p>para two "
        "<a href='a.html'>A</a><br></div>tail of main</div>"
        "<footer>Footer text</footer><script>var x=1;</script></body></html>"
    )
    r = main_region(html, {"tag": "div", "attr": "class", "value": "main-col"})
    assert r.found
    assert "para two" in r.inside and "tail of main" in r.inside
    assert "Menu" in r.outside and "Footer text" in r.outside
    assert "var x" not in r.outside and ".x{}" not in r.outside
    assert r.links == ("a.html",)


def test_main_region_text_within_structure() -> None:
    html = (
        "<p>before</p><main><p>intro</p><ul><li>one<li>two</ul><p>after list</p>"
        "<table><tr><td>cell</table><pre>code()</pre><ol><li>three</ol></main>"
        "<ul><li>outside item</ul>"
    )
    r = main_region(html, {"tag": "main"})
    assert r.within["lists"] == "onetwothree"
    assert r.within["tables"] == "cell"
    assert r.within["code"] == "code()"
    assert "after list" not in r.within["lists"] and "outside" not in r.within["lists"]


def test_main_region_index_and_missing() -> None:
    html = "<div class='c'>first</div><div class='c'>second</div>"
    assert (
        main_region(html, {"tag": "div", "attr": "class", "value": "c", "index": 1}).inside
        == "second"
    )
    assert not main_region(html, {"tag": "main"}).found


def test_norm_url_drops_script_and_data_links() -> None:
    assert norm_url(URL, "javascript:void(0)") is None
    assert norm_url(URL, "data:text/plain,x") is None
    assert norm_url(URL, " ") is None
    assert norm_url(URL, "a%20b.html") == "https://docs.example.org/3/library/a b.html"


def test_links_kept_resolves_relative_and_fragments() -> None:
    html = "<main><a href='a.html'>A</a> <a href='#sec'>S</a> <a href='/b'>B</a></main>"
    p = page(bench={"main": {"tag": "main"}}, html=html)
    md = f"[A](https://docs.example.org/3/library/a.html) [S]({URL}#sec)"
    assert links_kept(p, md) == (2, 3)
    assert links_kept(page(html=html), md) == (0, 0)
    # Links that are not in the main element (chrome) never count as kept.
    chrome = md + " [Home](https://docs.example.org/) [Privacy](https://docs.example.org/privacy)"
    assert links_kept(p, chrome) == (2, 3)


# ---------------------------------------------------------------- assertions


def test_corpus_checks() -> None:
    exp = {
        "min_chars": 20,
        "must_contain": ["Page Title", "body words"],
        "must_not_contain": ["challengeId"],
        "blocks": [{"type": "links", "min_items": 2}, {"type": "product_facts"}],
        "checks": [
            {"name": "quote-count", "min": 2},
            {"name": "story-count", "min": 2},
            {"name": "paginates", "min": 4},
        ],
    }
    md = (
        "body words “one” “two” "
        "[x](https://news.example/item?id=1) [y](https://news.example/item?id=2)"
    )
    checks = {c.name: c for c in corpus_checks(page(exp), md)}
    assert all(c.passed for c in checks.values()), checks
    assert checks["must_contain 'Page Title'"].detail == "title only"
    assert checks["must_contain 'body words'"].detail == ""
    strict = summarise("x", [score_page(page(exp), md)], {})
    assert strict.corpus_strict == strict.corpus_passed - 1
    assert "paginates 4" not in checks  # not a converter's job: not counted
    failing = corpus_checks(page(exp), "challengeId")
    assert not any(c.passed for c in failing if c.name != "must_contain 'Page Title'")


def test_corpus_check_boundaries() -> None:
    exp = {"min_chars": 10, "blocks": [{"type": "links", "min_items": 2}]}
    exact = "[a](u) [b](v)"  # 13 chars, 2 links
    exp["min_chars"] = len(exact)
    assert all(c.passed for c in corpus_checks(page(exp), exact))
    exp["min_chars"] = len(exact) + 1
    exp["blocks"] = [{"type": "links", "min_items": 3}]
    assert not any(c.passed for c in corpus_checks(page(exp), exact))


def test_story_count_reads_links_not_text() -> None:
    exp = {"checks": [{"name": "story-count", "min": 1}]}
    as_text = "item?id=5 and `item?id=6`"
    (check,) = corpus_checks(page(exp), as_text)
    assert not check.passed and check.detail == "0"
    (check,) = corpus_checks(page(exp), "[5 comments](https://news.example/item?id=5)")
    assert check.passed


def test_score_page_and_summary() -> None:
    bench = {
        "main": {"tag": "main"},
        "tables": ["UPC"],
        "lists": ["an item"],
        "code": ["print(1)"],
        "boilerplate": ["Cookie banner"],
    }
    html = "<main><a href='https://x.example/'>x</a></main>"
    good = "| UPC | 1 |\n|---|---|\n\n- an item\n\n```\nprint(1)\n```\n\n[x](https://x.example/)\n"
    bad = "UPC 1\n\nan item\n\nprint(1)\n\nCookie banner\n"
    pages = [
        page({"min_chars": 10}, bench, html, id="a"),
        page({"min_chars": 10}, bench, html, id="b"),
        page({"must_contain": ["Echo"]}, bench, html, id="s", stress=True, title="Echo Dot"),
    ]
    scores = [score_page(pages[0], good), score_page(pages[1], bad), score_page(pages[2], "")]
    assert scores[0].corpus_ok and scores[1].corpus_ok and scores[2].corpus_ok
    # Stress pages: corpus assertions only, even with bench expectations.
    assert scores[2].checks and all(c.group == "corpus" for c in scores[2].checks)
    assert scores[2].links_main == 0
    s = summarise("x", scores, {"a": 0.002, "b": 0.004, "s": 0.1})
    assert (s.corpus_passed, s.corpus_total, s.pages_ok, s.pages) == (2, 2, 2, 2)
    assert s.corpus_strict == 2
    assert s.groups["tables"] == (1, 2)
    assert s.groups["lists"] == (1, 2)
    assert s.groups["code"] == (1, 2)
    assert s.groups["boilerplate"] == (1, 2)
    # Direction per page: the clean page passes every bench check, the flat page none.
    assert all(c.passed for c in scores[0].checks if c.group != "corpus")
    assert not any(c.passed for c in scores[1].checks if c.group != "corpus")
    assert s.links_kept == pytest.approx(0.5)
    assert s.ms_page == pytest.approx(3.0)
    assert s.ms_stress == pytest.approx(100.0)
    assert (s.stress_ok, s.stress_pages) == (1, 1)


def test_timings_take_the_median() -> None:
    pages = [page(id=i) for i in "abc"]
    scores = [score_page(p, "x") for p in pages]
    s = summarise("x", scores, {"a": 0.001, "b": 0.002, "c": 0.009})
    assert s.ms_page == pytest.approx(2.0)  # the mean would be 4.0


def test_error_page_is_not_green() -> None:
    ps = score_page(page({"min_chars": 0}), "", error="boom")
    assert not ps.corpus_ok
    s = summarise("x", [ps], {})
    assert s.errors == ["p: boom"]
    assert math.isnan(s.ms_page)
