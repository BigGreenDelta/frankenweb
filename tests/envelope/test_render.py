"""Rendering an Envelope: every format, max_chars, fields, sections and cursor case."""

import copy
import dataclasses
import itertools
import json

import jsonschema
import pytest

from frankenweb.envelope import cursor as cursor_mod
from frankenweb.envelope import render as r
from frankenweb.envelope.schema import envelope_schema
from frankenweb.envelope.types import (
    Cost,
    Cursor,
    EngineRef,
    Envelope,
    ImageItem,
    Images,
    LinkItem,
    Links,
    Price,
    ProductFacts,
    Table,
    VariantRow,
    Variants,
)
from frankenweb.stats import tokens_est

ENTRY = "a" * 64 + "." + "b" * 16
CACHED = "2026-12-12T09:00:00Z"
PARTS = [f"## Part {i}\n\n" + f"Words of part {i}. " * 12 + "\n" for i in range(6)]
BODY = "# Guide\n\nIntro text.\n\n" + "\n".join(PARTS) + "\n```py\n# not a heading\n\nx = 1\n```\n"
VALIDATOR = jsonschema.Draft202012Validator(envelope_schema())


def envelope(**kw) -> Envelope:
    base = Envelope(
        url="https://x.test/p",
        final_url="https://x.test/p",
        status="ok",
        title="Guide",
        engine=EngineRef("scrapling-http", "0.5.1", "gen1", "http"),
        content_type="text/html",
        fetched_at=CACHED,
        cached_at=CACHED,
        chars=len(BODY),
        chars_total=len(BODY),
        cost=Cost("free", 0.5, 0.0),
        tiers_tried=["http: ok"],
        warnings=["short page"],
        markdown=BODY,
        blocks=[
            ProductFacts(Price(17.19, "GBP"), 4.4, "In stock", "Shop | Ltd", ""),
            Variants(
                ["Colour"],
                [VariantRow({"Colour": "Red"}, "B0X", Price(19.0, "GBP"), None, "available")],
            ),
            Table("Sizes", ["S", "M"], [["1", "2"], ["3"]]),
            Links([LinkItem("Home", "https://x.test/")]),
            Images([ImageItem("https://x.test/i.png", "pic", "text in pic")]),
        ],
    )
    return dataclasses.replace(base, **kw)


def opts(**kw) -> r.RenderOpts:
    return r.parse_options({"format": "json", **kw})


def as_json(out: r.Rendered) -> dict:
    return json.loads(out.texts[out.formats.index("json")])


def front_matter(text: str) -> dict:
    assert text.startswith("---\n")
    head = text[4 : text.index("\n---\n")]
    return {k: json.loads(v) for k, v in (line.split(": ", 1) for line in head.splitlines())}


def pages(env: Envelope, **kw) -> list[r.Rendered]:
    """Follow next_cursor to the end."""
    got = [r.render(env, opts(**kw), ENTRY)]
    while got[-1].next_cursor:
        got.append(r.render(env, opts(**kw, cursor=got[-1].next_cursor), ENTRY))
        assert len(got) <= len(BODY)
    return got


# ---------------------------------------------------------------- the matrix

FORMATS = ["markdown", "json", ["markdown", "json"], ["json", "markdown"]]
MAX_CHARS = [None, 1, 120, 100_000]
FIELDS = [
    None,
    ["meta"],
    ["body"],
    ["blocks"],
    ["blocks.links"],
    ["meta", "blocks.variants"],
    ["body", "blocks.table", "blocks.images"],
]
SECTIONS = [None, ["part 2"], ["Part 1", "nothing like it"]]
PAGE = [False, True]


def expected_keys(fields, second_page: bool) -> set[str]:
    every = set(Envelope.__dataclass_fields__) - {
        "extraction",
        "available_on_request",
        "payload",
        "download",
    }
    if fields is None:
        return every - ({"blocks"} if second_page else set())
    keep = {"url", "schema_version"}
    if "meta" in fields:
        keep |= every - {"markdown", "blocks"}
    if "body" in fields:
        keep |= {"markdown", "chars", "chars_total", "truncated", "next_cursor"}
    if any(f.startswith("blocks") for f in fields):
        keep.add("blocks")
    return keep


@pytest.mark.parametrize(
    ("fmt", "max_chars", "fields", "sections", "second"),
    list(itertools.product(FORMATS, MAX_CHARS, FIELDS, SECTIONS, PAGE)),
)
def test_every_combination(fmt, max_chars, fields, sections, second):
    env = envelope()
    before = copy.deepcopy(env)
    kw = {"format": fmt, "max_chars": max_chars, "fields": fields, "sections": sections}
    first = r.render(env, opts(**kw), ENTRY)
    if second and not first.next_cursor:
        return  # one page only: no second page to ask for
    cur = first.next_cursor if second else None
    out = r.render(env, opts(**kw, cursor=cur), ENTRY)
    assert env == before, "render must not change the cached envelope"

    want_formats = ("markdown", "json") if isinstance(fmt, list) else (fmt,)
    assert out.formats == want_formats and len(out.texts) == len(want_formats)

    selected = r.sections_mod.select(BODY, tuple(sections))[0] if sections else BODY
    start = first.chars if second else 0
    end = start + out.chars
    if max_chars:
        assert out.chars <= max_chars
    assert (out.next_cursor is not None) == out.truncated

    if "json" in out.formats:
        doc = as_json(out)
        VALIDATOR.validate(doc)
        assert set(doc) == expected_keys(fields, second)
        if "markdown" in doc:
            assert doc["markdown"] == selected[start:end]
            assert doc["chars"] == len(doc["markdown"])
            assert doc["next_cursor"] == out.next_cursor
        if "blocks" in doc:
            kinds = {b["type"] for b in doc["blocks"]}
            named = {f.split(".")[1] for f in fields or [] if f.startswith("blocks.")}
            assert kinds == (named or {"product_facts", "variants", "table", "links", "images"})
        if sections and "nothing like it" in sections and "warnings" in doc:
            assert any('no section matches "nothing like it"' in w for w in doc["warnings"])

    if "markdown" in out.formats:
        text = out.texts[0]
        complete = r.render(env, opts(**(kw | {"max_chars": None})), ENTRY)
        content = complete.texts[0].split("\n---\n\n", 1)[1]
        fm = front_matter(text)
        assert fm["url"] == env.url
        assert fm.get("next_cursor") == out.next_cursor
        assert text.split("\n---\n\n", 1)[1] == content[start:end]
        assert out.truncated == (end < len(content))
        if "chars" in fm:
            assert fm["chars"] == out.chars
    else:
        assert out.chars_total == len(BODY)
        assert out.truncated == (end < len(selected))
    est = sum(tokens_est(len(t), f) for t, f in zip(out.texts, out.formats, strict=True))
    assert abs(out.tokens_est - est) <= 2


@pytest.mark.parametrize("max_chars", [1, 7, 40, 61, 150, 333, 1000])
@pytest.mark.parametrize("sections", [None, ["Part 3"], ["part"]])
def test_pages_join_to_the_body(max_chars, sections):
    got = pages(envelope(), max_chars=max_chars, sections=sections)
    joined = "".join(as_json(p)["markdown"] for p in got)
    want = r.sections_mod.select(BODY, tuple(sections))[0] if sections else BODY
    assert joined == want
    assert all(1 <= p.chars <= max_chars for p in got)
    assert [p.truncated for p in got] == [True] * (len(got) - 1) + [False]


@pytest.mark.parametrize("max_chars", [300, 500, 800])
def test_pages_end_at_block_boundaries(max_chars):
    """Every block is shorter than half a page here, so every page ends at one."""
    got = pages(envelope(), max_chars=max_chars)
    assert len(got) > 1
    for p in got[:-1]:
        assert as_json(p)["markdown"].endswith("\n\n")


def test_a_block_longer_than_the_page_is_cut_at_a_line_then_flat():
    env = envelope(markdown="a" * 30 + "\n" + "b" * 30 + "\n")
    assert as_json(r.render(env, opts(max_chars=40), ENTRY))["markdown"] == "a" * 30 + "\n"
    env = envelope(markdown="c" * 100)
    assert as_json(r.render(env, opts(max_chars=40), ENTRY))["markdown"] == "c" * 40


def test_a_page_never_ends_inside_a_code_block_when_a_boundary_exists():
    body = "intro\n\n```\na\n\nb\n\nc\n```\n\nafter\n"
    env = envelope(markdown=body)
    first = r.render(env, opts(max_chars=22), ENTRY)
    assert as_json(first)["markdown"] == "intro\n\n"


# ---------------------------------------------------------------- cursor


def test_a_small_first_page_is_a_cheap_shallow_look():
    out = r.render(envelope(), r.parse_options({"format": "markdown", "max_chars": 30}), ENTRY)
    fm = front_matter(out.texts[0])
    assert fm["truncated"] is True and fm["chars_total"] > len(BODY) and fm["next_cursor"]
    assert out.texts[0].endswith("\n---\n\n# Guide\n\nIntro text.\n\n")
    assert out.chars == len("# Guide\n\nIntro text.\n\n")
    assert out.tokens_est < tokens_est(len(BODY), "markdown")


def test_a_code_block_is_cut_inside_only_when_nothing_else_fits():
    body = "intro\n\n```\n" + "".join(f"line {i}\n" for i in range(20)) + "```\n"
    env = envelope(markdown=body)
    page = as_json(r.render(env, opts(max_chars=25), ENTRY))["markdown"]
    assert page == "intro\n\n"
    page = as_json(
        r.render(
            env, opts(max_chars=25, cursor=cursor_mod.encode(Cursor(ENTRY, CACHED, 7, ""))), ENTRY
        )
    )["markdown"]
    assert page == "```\nline 0\nline 1\nline 2\n"


def test_no_entry_no_cursor_but_still_truncated():
    out = r.render(envelope(), opts(max_chars=50), None)
    assert out.truncated and out.next_cursor is None
    assert r.render(envelope(cached_at=None), opts(max_chars=50), ENTRY).next_cursor is None


def test_cursor_from_another_entry_or_an_older_copy_expired():
    cur = r.render(envelope(), opts(max_chars=50), ENTRY).next_cursor
    with pytest.raises(cursor_mod.CursorExpired, match="gone"):
        r.render(envelope(), opts(cursor=cur), "k:other")
    with pytest.raises(cursor_mod.CursorExpired, match="gone"):
        r.render(envelope(), opts(cursor=cur), None)
    with pytest.raises(cursor_mod.CursorExpired, match="fetched again"):
        r.render(envelope(cached_at="2026-12-12T10:00:00Z"), opts(cursor=cur), ENTRY)
    with pytest.raises(cursor_mod.CursorExpired, match="fresh=true"):
        r.render(envelope(cached_at=None), opts(cursor=cur), ENTRY)


def test_cursor_is_tied_to_its_sections():
    cur = r.render(envelope(), opts(max_chars=50, sections=["Part"]), ENTRY).next_cursor
    with pytest.raises(cursor_mod.BadCursor, match="other sections"):
        r.render(envelope(), opts(cursor=cur), ENTRY)
    with pytest.raises(cursor_mod.BadCursor, match="other sections"):
        r.render(envelope(), opts(cursor=cur, sections=["Part 1"]), ENTRY)
    out = r.render(envelope(), opts(cursor=cur, sections=["Part"]), ENTRY)
    assert out.chars > 0


def test_max_chars_and_fields_may_change_between_pages():
    cur = r.render(envelope(), opts(max_chars=50), ENTRY).next_cursor
    first = r.render(envelope(), opts(max_chars=50), ENTRY)
    out = r.render(envelope(), r.parse_options({"format": "markdown", "cursor": cur}), ENTRY)
    assert not out.truncated and out.chars == len(BODY) - first.chars
    assert out.texts[0].startswith("---\n")


def test_cursor_past_the_end_is_bad():
    cur = cursor_mod.encode(Cursor(ENTRY, CACHED, len(BODY) + 1, ""))
    with pytest.raises(cursor_mod.BadCursor, match="past the end"):
        r.render(envelope(), opts(cursor=cur), ENTRY)
    at_end = cursor_mod.encode(Cursor(ENTRY, CACHED, len(BODY), ""))
    out = r.render(envelope(), opts(cursor=at_end), ENTRY)
    assert out.chars == 0 and not out.truncated


def test_blocks_on_a_cursor_page_only_when_named():
    cur = r.render(envelope(), opts(max_chars=50), ENTRY).next_cursor
    assert "blocks" not in as_json(r.render(envelope(), opts(cursor=cur), ENTRY))
    named = as_json(r.render(envelope(), opts(cursor=cur, fields=["blocks"]), ENTRY))
    assert len(named["blocks"]) == 5


# ---------------------------------------------------------------- sections


def test_sections_warning_names_the_headings():
    out = as_json(r.render(envelope(), opts(sections=["Reviews"]), ENTRY))
    assert out["markdown"] == "" and out["chars"] == 0
    warn = out["warnings"][-1]
    assert warn.startswith('no section matches "Reviews"; headings: Guide | Part 0 | Part 1')
    assert "not a heading" not in warn
    assert out["warnings"][0] == "short page"
    plain = as_json(r.render(envelope(markdown="just text"), opts(sections=["x"]), ENTRY))
    assert plain["warnings"][-1].endswith("; the page has no headings")


def test_sections_keep_subsections_and_page_order():
    md = "# A\n\na\n\n## B\n\nb\n\n### C\n\nc\n\n## D\n\nd\n\n# E\n\ne\n"
    env = envelope(markdown=md)
    got = as_json(r.render(env, opts(sections=["e", "b"]), ENTRY))["markdown"]
    assert got == "## B\n\nb\n\n### C\n\nc\n\n# E\n\ne\n"
    got = as_json(r.render(env, opts(sections=["A", "C"]), ENTRY))["markdown"]
    assert got == md[: md.index("# E")].rstrip("\n") + "\n"  # C is inside A: once


# ---------------------------------------------------------------- Markdown shape


@pytest.mark.parametrize("fields", [None, ["blocks.table"]])
@pytest.mark.parametrize("format", ["markdown", ["markdown", "json"]])
def test_markdown_pages_include_table_blocks_in_the_character_budget(format, fields):
    table = Table("Results", ["Item", "Price"], [[f"Item {i:02}", "1 GBP"] for i in range(48)])
    env = envelope(markdown="# Results\n\nMatching items.", blocks=[table])
    cap = 120
    request = {"format": format, "fields": fields}
    complete = r.render(env, opts(**request), ENTRY).texts[0].split("\n---\n\n", 1)[1]
    paged = pages(env, **request, max_chars=cap)
    payloads = []
    for page in paged:
        text = page.texts[0]
        payload = text.split("\n---\n\n", 1)[1]
        assert len(payload) <= cap
        assert front_matter(text)["chars"] == page.chars == len(payload)
        payloads.append(payload)
    assert len(paged) > 1
    assert "".join(payloads) == complete
    assert complete.count("## Blocks") == 1 and "| Item 47 | 1 GBP |" in complete


def test_markdown_front_matter_and_block_tables():
    out = r.render(envelope(), r.parse_options({"format": "markdown"}), ENTRY)
    text = out.texts[0]
    fm = front_matter(text)
    assert list(fm) == [
        "url",
        "final_url",
        "title",
        "status",
        "engine",
        "fetched_at",
        "from_cache",
        "chars",
        "chars_total",
        "truncated",
        "tokens_est",
        "cost",
        "warnings",
    ]
    assert fm["cost"] == {"class": "free", "wall_s": 0.5, "credits": 0.0}
    assert fm["tokens_est"] == out.tokens_est
    assert "| price | 17.19 GBP |" in text and "Shop \\| Ltd" in text
    assert "| Colour | asin | price | was | availability |" in text
    assert "| Red | B0X | 19.0 GBP |  | available |" in text
    assert "### Table: Sizes" in text and "| 3 |  |" in text
    # The links block repeats the body's links: Markdown shows it only when named.
    assert "| Home | https://x.test/ |" not in text and "### Links" not in text
    named = r.render(envelope(), r.parse_options({"format": "markdown", "fields": ["blocks"]}))
    assert "| Home | https://x.test/ |" in named.texts[0]
    links = r.parse_options({"format": "markdown", "fields": ["body", "blocks.links"]})
    assert "### Links" in r.render(envelope(), links).texts[0]
    assert len(as_json(r.render(envelope(), opts()))["blocks"]) == 5  # JSON carries it
    assert "| pic | https://x.test/i.png | text in pic |" in text


def test_variant_id_columns_show_only_when_filled():
    row = {"options": {"C": "r"}, "asin": "", "sku": "", "price": None, "was": None}
    block = {"type": "variants", "dimensions": ["C"], "rows": [row | {"availability": "x"}]}
    assert "| C | price | was | availability |" in r.block_markdown(block)
    block["rows"].append(row | {"sku": "123", "availability": "y"})
    md = r.block_markdown(block)
    assert "| C | sku | price | was | availability |" in md and "| r | 123 |  |  | y |" in md
    block["rows"].append(row | {"asin": "B0", "availability": "z"})
    assert "| C | asin | sku | price |" in r.block_markdown(block)


def test_a_table_already_in_the_body_is_shown_only_when_named():
    table = Table("", ["Size", "Price"], [["S | M", "1 GBP"]])
    body = "| Size | Price |\n| --- | --- |\n| S \\| M | 1 GBP |\n"
    env = envelope(markdown=body, blocks=[table])
    md = r.parse_options({"format": "markdown"})
    assert "## Blocks" not in r.render(env, md).texts[0]
    named = r.parse_options({"format": "markdown", "fields": ["body", "blocks.table"]})
    assert "### Table" in r.render(env, named).texts[0]
    other = envelope(markdown="text only", blocks=[table])
    assert "| S \\| M | 1 GBP |" in r.render(other, md).texts[0]
    empty = envelope(markdown="x", blocks=[Table("c", [], [])])
    assert "### Table: c" in r.render(empty, md).texts[0]


def test_block_markdown_edge_cases():
    assert r.block_markdown({"type": "table", "caption": "", "columns": [], "rows": []}) == (
        "### Table\n\n(empty)"
    )
    with pytest.raises(ValueError, match="unknown block type"):
        r.block_markdown({"type": "nope"})
    assert r._cell("a\nb|c\\d") == "a b\\|c\\\\d"
    assert r._cell(["x", 1]) == "x, 1" and r._cell({"k": "v"}) == "k: v"


def test_both_formats_markdown_first_and_json_whole():
    out = r.render(envelope(), r.parse_options({"format": ["json", "markdown"]}), ENTRY)
    assert out.formats == ("markdown", "json") and out.texts[0].startswith("---\n")
    doc = json.loads(out.texts[1])
    assert doc == {**r.to_json(envelope()), "tokens_est": out.tokens_est}
    est = tokens_est(len(out.texts[0]), "markdown") + tokens_est(len(out.texts[1]), "json")
    assert abs(out.tokens_est - est) <= 2


def test_to_json_renames_cost_class():
    doc = r.to_json(envelope())
    assert doc["cost"] == {"class": "free", "wall_s": 0.5, "credits": 0.0}
    assert doc["blocks"][0]["price"] == {"amount": 17.19, "currency": "GBP"}


# ---------------------------------------------------------------- options


@pytest.mark.parametrize("value", [None, "", "html", [], ["markdown", "pdf"], 3, {"a": 1}])
def test_format_is_required_and_checked(value):
    with pytest.raises(r.InputError, match="format is required"):
        r.parse_format(value)


def test_format_choices():
    assert r.parse_format("json") == ("json",)
    assert r.parse_format(["json", "markdown"]) == ("markdown", "json")


@pytest.mark.parametrize(
    ("body", "msg"),
    [
        ({"format": ["json"]}, "format"),
        ({"format": ["json", "json"]}, "format"),
        ({"format": ["json", "markdown", "json"]}, "format"),
        ({"max_chars": r.PAGE_MAX + 1}, "max_chars"),
        ({"fields": ["x" * 100_000]}, "at most 200"),
        ({"max_chars": 0}, "max_chars"),
        ({"max_chars": True}, "max_chars"),
        ({"max_chars": "10"}, "max_chars"),
        ({"cursor": ""}, "cursor must be"),
        ({"cursor": 3}, "cursor must be"),
        ({"cursor": "fw1.abc.def"}, "not a next_cursor"),
        ({"fields": []}, "fields must be"),
        ({"fields": "meta"}, "fields must be"),
        ({"fields": ["meta", ""]}, "fields must be"),
        ({"fields": ["body", "blocks.nope"]}, "unknown fields"),
        ({"fields": ["Meta"]}, "choices: meta, body, blocks, blocks.product_facts"),
        ({"sections": []}, "sections must be"),
        ({"sections": [1]}, "sections must be"),
        ({"sections": ["  "]}, "sections must be"),
        ({"sections": ["x" * 201]}, "at most 200"),
        ({"sections": ["s"] * 33}, "1 to 32"),
    ],
)
def test_bad_options(body, msg):
    with pytest.raises(r.InputError, match=msg):
        r.parse_options({"format": "json", **body})


def test_good_options():
    got = r.parse_options(
        {
            "format": "markdown",
            "max_chars": 1,
            "fields": ["meta", "meta", "blocks.links"],
            "sections": ["A", "B"],
            "url": "ignored here",
        }
    )
    assert got == r.RenderOpts(("markdown",), 1, None, ("meta", "blocks.links"), ("A", "B"))
    assert r.parse_options({"format": "json", "sections": ["x" * 200]}).sections
    assert len(r.parse_options({"format": "json", "fields": ["meta"] * 32}).fields or ()) == 1


def test_versioned_cursor_rejects_replacement_in_same_second():
    cur = r.render(envelope(), opts(max_chars=2), ENTRY).next_cursor
    assert cur
    decoded = cursor_mod.decode(cur)
    assert decoded.entry == ENTRY
    with pytest.raises(cursor_mod.CursorExpired):
        r.render(envelope(markdown="replacement"), opts(cursor=cur), "a" * 64 + "." + "c" * 16)


def test_warning_and_numbers_are_bounded():
    env = envelope(markdown=("# " + "x" * 10000 + "\n") * 40)
    out = r.render(env, opts(sections=["missing"]))
    assert len(out.warnings[-1]) <= r.WARNING_MAX
    env.cost.credits = float("inf")
    for fmt in ("json", "markdown"):
        with pytest.raises(ValueError):
            r.render(env, opts(format=fmt))


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("size", range(1, 13))
def test_exact_body_pages_in_both_formats(size, fmt):
    body = "abcde\r\ne\u0301 [name](dest) 👨‍👩‍👧\n\n```py\na\n\n# code\n```\nend"
    env = envelope(markdown=body, blocks=[])
    got = pages(env, format=fmt, fields=["body"], max_chars=size)
    for f in got[0].formats:
        pieces = [
            as_json(p)["markdown"] if f == "json" else p.texts[0].split("\n---\n\n", 1)[1]
            for p in got
        ]
        assert "".join(pieces) == body
        assert all(
            len(piece) == page.chars <= size for piece, page in zip(pieces, got, strict=True)
        )


@pytest.mark.parametrize("unit", ["e\u0301", "👨‍👩‍👧", "\r\n", "[name](dest)", "`example`"])
def test_preserve_units_that_fit_on_next_page(unit):
    body = "x" + unit + "y"
    assert r.sections_mod.cut(body, 0, len(unit)) == 1
    assert r.sections_mod.cut(body, 1, len(unit)) == len(unit) + 1


def test_shorter_fence_does_not_close_code():
    body = "````py\n```\n# hidden\n````\n# visible"
    assert r.sections_mod.outline(body) == ["visible"]


def test_large_outline_and_unmatched_brackets():
    for count in (10000, 20000):
        body = "# h\n" * count + "# " + "[" * count
        selected, missing = r.sections_mod.select(body, ("h",))
        assert not missing and selected.count("# h") == count


@pytest.mark.parametrize(
    ("count", "source"), [(1, "regular prices only"), (7, "your own, logged in")]
)
def test_shop_identifiers_and_price_context_survive_cache_and_field_selection(count, source):
    variants = Variants(
        ["Size"] if count > 1 else [],
        [
            VariantRow(
                {"Size": str(i)} if count > 1 else {},
                sku=f"{123 + i:05}",
                price=Price(12 + i, "GBP"),
            )
            for i in range(count)
        ],
        prices=source,
    )
    facts = ProductFacts(prices="logged out")
    stored = r.to_json(envelope(blocks=[facts, variants]))
    env = r.restore_cursor(json.loads(json.dumps(stored)))
    for block in (facts, variants):
        out = r.render(env, opts(format=["markdown", "json"], fields=["blocks." + block.type]))
        doc = as_json(out)
        VALIDATOR.validate(doc)
        assert "markdown" not in doc
        (selected,) = doc["blocks"]
        assert selected["prices"] == block.prices and block.prices in out.texts[0]
        if block.type == "variants":
            md = r.render(env, opts(format="markdown", fields=["blocks.variants"])).texts[0]
            assert md == out.texts[0] and md.count(source) == 1
            assert len(selected["rows"]) == count
            for i, row in enumerate(selected["rows"]):
                assert row["sku"] == f"{123 + i:05}"
                assert f"| {row['sku']} | {12 + i} GBP |" in md
