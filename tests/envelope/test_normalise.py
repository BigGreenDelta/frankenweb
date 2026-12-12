"""The normaliser for Markdown-only engines (plan 8.1)."""

import asyncio

import pytest

from frankenweb import chains
from frankenweb.engines.base import EngineContext, EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.envelope.normalise import (
    DUP_MIN_CHARS,
    absolute_links,
    link_targets,
    normalise,
    segments,
)

URL = "https://x.test/docs/page.html"
CONV = Converter(EngineContext("html-to-markdown", "4.0.3"))
LONG = "This paragraph is long enough to count as a real block of text."


def n(md: str) -> str:
    return normalise(md, URL)


# ---------------------------------------------------------------- headings


def test_setext_headings_become_atx():
    assert n("Title\n=====\n\nSub\n---\n\ntext") == "# Title\n\n## Sub\n\ntext\n"


def test_a_rule_after_a_blank_line_or_a_paragraph_of_two_lines_stays():
    assert n("text\n\n---\n\nmore") == "text\n\n---\n\nmore\n"
    assert n("one\ntwo\n---") == "one\ntwo\n---\n"


@pytest.mark.parametrize("prev", ["- item", "> quote", "1. step", "| a | b |", "## Head"])
def test_a_dash_line_under_a_list_quote_table_or_heading_is_not_setext(prev):
    assert "#" * 2 + " " + prev not in n(f"{prev}\n---")
    assert n(f"{prev}\n---").count("---") >= 1


def test_closing_hashes_and_spacing():
    # An empty heading stays; seven hashes are text, not a heading.
    assert n("##   Title ##\n#\n####### seven") == "## Title\n#\n####### seven\n"
    assert n("##   Title ##") == "## Title\n"
    assert n("#hashtag") == "#hashtag\n"


@pytest.mark.parametrize(
    ("levels", "want"),
    [
        ([1, 3, 3, 2, 4], [1, 2, 2, 2, 3]),
        ([2, 4, 4, 3, 2, 5], [2, 3, 3, 3, 2, 3]),
        ([3, 1, 3], [3, 1, 2]),
        ([1, 2, 3, 6], [1, 2, 3, 4]),
        ([4, 4, 4], [4, 4, 4]),
    ],
)
def test_heading_levels_have_no_gaps(levels, want):
    md = "\n\n".join(f"{'#' * lv} H{i}" for i, lv in enumerate(levels))
    got = [len(line.split(" ")[0]) for line in n(md).splitlines() if line.startswith("#")]
    assert got == want


def test_headings_in_code_are_left_alone():
    md = "# A\n\n```py\n### comment\n```\n\n### B"
    assert n(md) == "# A\n\n```py\n### comment\n```\n\n## B\n"


# ---------------------------------------------------------------- links and images


def test_links_resolve_against_the_page_b2():
    md = "[a](#part) [b](../x.html) [c](https://o.test/y) [d](//cdn.test/z) [e](mailto:m@x.test)"
    out = n(md)
    assert link_targets(out) == [
        f"{URL}#part",
        "https://x.test/x.html",
        "https://o.test/y",
        "//cdn.test/z",
        "mailto:m@x.test",
    ]


def test_link_with_title_and_parentheses():
    out = absolute_links('[w](wiki/A_(b) "t")', URL)
    assert out == '[w](https://x.test/docs/wiki/A_(b) "t")'


def test_data_images_give_way_to_alt_text():
    md = "![chart](data:image/png;base64,AAAA) [![logo](data:image/svg+xml,xyz)](/home)"
    assert n(md) == "chart [logo](https://x.test/home)\n"
    assert n('a <img alt="x" src="data:image/gif;base64,R0">b') == "a b\n"
    assert n("![kept](pic.png)") == "![kept](https://x.test/docs/pic.png)\n"


# ---------------------------------------------------------------- tables


def test_pipe_tables_get_one_style():
    md = "a|b\n:-|--:\n1|2\n3|4 \\| 5\n\nafter"
    assert n(md) == "| a | b |\n| :--- | ---: |\n| 1 | 2 |\n| 3 | 4 \\| 5 |\n\nafter\n"


def test_centered_and_already_clean_tables():
    md = "| a | b |\n| :---: | --- |\n| 1 | 2 |"
    assert n(md) == md + "\n"


def test_a_pipe_line_without_a_delimiter_row_is_text():
    assert n("a | b\nc | d") == "a | b\nc | d\n"
    assert n("a | b\n--- | --- | ---") == "a | b\n--- | --- | ---\n"


def test_html_tables_go_through_the_converter():
    md = "before\n<table><tr><th>k</th></tr><tr><td>v</td></tr></table>\nafter"
    out = normalise(md, URL, CONV.convert)
    assert "<table" not in out and "| k |" in out and "| v |" in out
    assert out.startswith("before\n\n") and out.endswith("\nafter\n")
    assert "<table>" in n(md)  # no converter: left as it is


# ---------------------------------------------------------------- duplicates


def test_repeated_long_blocks_are_dropped_short_ones_kept():
    md = f"{LONG}\n\nshort\n\n{LONG}\n\nshort\n\n## {LONG}\n\n## {LONG}"
    assert n(md) == f"{LONG}\n\nshort\n\nshort\n\n## {LONG}\n\n## {LONG}\n"
    assert len(LONG) >= DUP_MIN_CHARS
    edge = "x" * DUP_MIN_CHARS
    assert n(f"{edge}\n\n{edge}") == f"{edge}\n"
    below = "x" * (DUP_MIN_CHARS - 1)
    assert n(f"{below}\n\n{below}") == f"{below}\n\n{below}\n"


def test_duplicates_compare_whitespace_folded():
    assert n(f"{LONG}\n\n{LONG.replace(' ', '  ')}") == f"{LONG}\n"
    two_lines = LONG.replace(" real ", "\nreal ")
    assert n(f"{LONG}\n\n{two_lines}") == f"{LONG}\n"


def test_code_blocks_are_never_deduplicated():
    code = f"```\n{LONG}\n```"
    assert n(f"{code}\n\n{code}") == f"{code}\n\n{code}\n"


# ---------------------------------------------------------------- fences and the pass


def test_segments_split_fences():
    lines = ["a", "~~~~", "~~~", "x", "~~~~", "b", "```", "never closed"]
    got = list(segments(lines))
    assert got == [
        (False, ["a"]),
        (True, ["~~~~", "~~~", "x", "~~~~"]),
        (False, ["b"]),
        (True, ["```", "never closed"]),
    ]


def test_code_is_untouched():
    code = "```\n[a](#x)\n![i](data:image/png;base64,A)\na|b\n-|-\nTitle\n===\n```"
    assert n(code) == code + "\n"


def test_line_endings_and_blank_output():
    assert n("a\r\nb\rc") == "a\nb\nc\n"
    assert n("") == "" and n("\n\n  \n") == ""


FIXTURE = f"""Doc title
=========

Intro with [a link](#s2) and ![x](data:image/png;base64,QQ==).

#### Deep heading ####

a|b
-|-
1|2

{LONG}

```python
# not a heading
```

{LONG}
"""


def test_idempotent():
    once = normalise(FIXTURE, URL, CONV.convert)
    assert normalise(once, URL, CONV.convert) == once
    assert once.startswith("# Doc title\n\n") and "\n## Deep heading\n" in once
    assert once.count(LONG) == 1


def test_markdown_only_replies_are_normalised_in_the_chain():
    reply = EngineReply("ok", 200, URL, "text/markdown", markdown="Title\n=====\n\n" + LONG * 10)
    c = chains.http_only(["md"])
    runner = chains.Runner(c, {"md": chains.Slot(FakeFetcher("md", reply=reply), "free")}, None)
    res = asyncio.run(runner.run(URL, 5))
    assert res.markdown.startswith("# Title\n\n")
    title, md, html = chains.convert(reply, None, CONV)
    assert md == normalise(reply.markdown or "", URL, CONV.convert) and not html and not title


def test_literal_examples_and_closing_hashes():
    literal = "``[a](path) ` ![x](DATA:image/png;base64,abc)``"
    indented = "    [b](path)\n    # literal"
    md = f"# a # #\n\n{literal} ![alt](DATA:image/png;base64,AAAA)\n\n{indented}"
    assert n(md) == f"# a\n\n{literal} alt\n\n{indented}\n"
    assert n(n(md)) == n(md)
    assert n(indented) == indented + "\n"
    assert n("# C# #") == "# C#\n"
    for code in (literal, indented, "```md\n[a](rel)\n```"):
        assert absolute_links(code, URL) == code


def test_many_unclosed_tables_never_convert():
    for count in (6000, 12000):
        raw = "<table>" * count
        assert normalise(raw, URL, lambda *_: pytest.fail("unclosed table")) == raw + "\n"


def test_mixed_unmatched_and_paired_code_marks():
    md = "``` unmatched"
    text = "text ``` [x](a) `[y](b)` ``[z](c)``"
    assert absolute_links(text, URL) == text.replace("(a)", "(https://x.test/docs/a)")
    assert n(md) == md + "\n"


@pytest.mark.parametrize(
    ("source", "expected", "target"),
    [
        ("[a](<foo>)", "[a](https://x.test/docs/foo)", "https://x.test/docs/foo"),
        ("[a](  ../foo )", "[a](https://x.test/foo)", "https://x.test/foo"),
        (
            '[a]( <foo bar> "title" )',
            '[a](<https://x.test/docs/foo bar> "title")',
            "https://x.test/docs/foo bar",
        ),
        (
            "![a](  pic.png 'caption' )",
            "![a](https://x.test/docs/pic.png 'caption')",
            "https://x.test/docs/pic.png",
        ),
    ],
)
def test_destination_delimiters(source: str, expected: str, target: str) -> None:
    assert absolute_links(source, URL) == expected
    assert n(source) == expected + "\n"
    assert n(expected) == expected + "\n"
    assert link_targets(expected) == [target]
    assert n(f"`{source}`") == f"`{source}`\n"


def test_reference_data_images_become_alt_text_across_fences() -> None:
    code = "```md\n![literal][chart]\n[keep]: data:image/gif;base64,AA\n```"
    md = (
        "![plot][CHART] ![chart][] ![chart] ![visible][keep] ![chart](icon)\n\n"
        + code
        + '\n\n[chart]: <DATA:image/png;base64,BBBB> "title"\n\n![after][chart]'
    )
    expected = (
        "plot chart chart ![visible][keep] ![chart](https://x.test/docs/icon)\n\n"
        + code
        + "\n\nafter\n"
    )
    assert n(md) == expected
    assert n(expected) == expected
    assert n("![label][my   id]\n\n[My ID]:\n  data:image/png;base64,BBBB") == "label\n"
