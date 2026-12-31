"""Headings, lists and sections from Docling's own labels and the PDF's own bookmarks."""

import asyncio
import re
import subprocess
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest

from frankenweb.engines import _docling, _pdf_tables
from frankenweb.engines.base import EngineContext
from frankenweb.engines.docling import DOCX, PDF, Docling
from frankenweb.envelope import normalise
from frankenweb.envelope.blocks import markdown_tables
from frankenweb.envelope.sections import headings, select

VERSION = "2.150.1"

type Mark = tuple[str, int, list[Mark]]  # title, page index, children


@pytest.fixture(autouse=True)
def local_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FW_UNSAFE_SAME_UID_OP", "1")


def parse(raw: bytes, mime: str) -> str:
    reply = asyncio.run(Docling(EngineContext("docling", VERSION)).parse(raw, mime, ""))
    assert reply.status == "ok" and reply.markdown
    return reply.markdown


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text)


def routed(markdown: str) -> str:
    """The router's own Markdown pass before rendering, with exact deduplication."""
    return normalise.deduplicate(normalise.normalise(markdown, "https://example.invalid/x"))


def outlined_pdf(
    pages: list[list[str]], marks: list[Mark], *, loop: bool = False, drawing: str = ""
) -> bytes:
    """A PDF 1.4 with one Helvetica text line per entry and an optional outline.

    loop makes the last top-level bookmark point back to the first as its next one.
    """
    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    page_ids = []
    for lines in pages:
        ops = ["BT", "/F1 12 Tf", "72 720 Td", "20 TL"]
        for line in lines:
            ops.append(f"({line}) Tj T*")
        stream = "\n".join([*ops, "ET", drawing if not page_ids else ""]).encode()
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        objects.append(b"")  # page, filled below
        page_ids.append(len(objects))
        objects[-1] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R /F2 << /Type /Font /Subtype /Type1 "
            b"/BaseFont /Helvetica-Bold >> >> >> /Contents %d 0 R >>" % (len(objects) - 1)
        )

    def add(items: list[Mark], parent: int) -> tuple[int, int]:
        ids = []
        for _ in items:
            objects.append(b"")
            ids.append(len(objects))
        for index, (title, page, children) in enumerate(items):
            fields = [
                f"/Title ({title}) /Parent {parent} 0 R",
                f"/Dest [{page_ids[page]} 0 R /XYZ 0 792 0]",
            ]
            if index:
                fields.append(f"/Prev {ids[index - 1]} 0 R")
            if index + 1 < len(ids):
                fields.append(f"/Next {ids[index + 1]} 0 R")
            elif loop and parent == outline:
                fields.append(f"/Next {ids[0]} 0 R")
            if children:
                first, last = add(children, ids[index])
                fields.append(f"/First {first} 0 R /Last {last} 0 R /Count {len(children)}")
            objects[ids[index] - 1] = ("<< " + " ".join(fields) + " >>").encode()
        return ids[0], ids[-1]

    catalog = b"<< /Type /Catalog /Pages 2 0 R >>"
    if marks:
        objects.append(b"")
        outline = len(objects)
        first, last = add(marks, outline)
        objects[outline - 1] = b"<< /Type /Outlines /First %d 0 R /Last %d 0 R /Count %d >>" % (
            first,
            last,
            len(marks),
        )
        catalog = b"<< /Type /Catalog /Pages 2 0 R /Outlines %d 0 R >>" % outline
    objects[0] = catalog
    kids = " ".join(f"{i} 0 R" for i in page_ids).encode()
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(page_ids))
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n".encode()
    out += f"startxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


# Body rows share a unit and have no line between MIN and MAX.
RULES = """
60 680 m 460 680 l S
60 650 m 460 650 l S
60 620 m 360 620 l S
60 590 m 460 590 l S
60 590 m 60 680 l S
160 590 m 160 680 l S
260 650 m 260 680 l S
360 590 m 360 680 l S
460 590 m 460 680 l S
"""
VALUES = """
BT /F2 12 Tf 70 660 Td (Item) Tj 100 0 Td (MIN) Tj 100 0 Td (MAX) Tj 100 0 Td (Unit) Tj ET
BT /F1 12 Tf 70 630 Td (Alpha) Tj 200 0 Td (+18) Tj ET
BT /F1 12 Tf 375 615 Td (mA) Tj ET
BT /F1 12 Tf 70 600 Td (Beta) Tj 100 0 Td (-2.5) Tj 100 0 Td (8) Tj ET
BT /F1 12 Tf 70 560 Td (After) Tj ET
"""


def test_ruled_pdf_in_place_with_empty_min_and_shared_unit() -> None:
    raw = outlined_pdf([["Limits"], ["Next page"]], [("Limits", 0, [])], drawing=RULES + VALUES)
    markdown = routed(parse(raw, PDF))
    assert markdown == (
        "# Limits\n\n"
        "| Item | MIN | MAX | Unit |\n"
        "| --- | --- | --- | --- |\n"
        "| Alpha |  | +18 | mA |\n"
        "| Beta | -2.5 | 8 | mA |\n\n"
        "After\n\nNext page\n"
    )
    assert len(markdown_tables(markdown)) == 1


def extracted(raw: bytes) -> dict[int, list[_pdf_tables.Table]]:
    return dict(_pdf_tables._extract(raw))


def test_cheaper_page_is_read_first_but_rendered_second() -> None:
    import pypdfium2 as pdfium

    with pdfium.PdfDocument.new() as document:
        for title, extra in (("First", "20 20 m 30 30 l S"), ("Second", "")):
            drawing = RULES + VALUES.replace("Alpha", title) + extra
            with pdfium.PdfDocument(outlined_pdf([[]], [], drawing=drawing)) as page:
                document.import_pages(page)
        buffer = BytesIO()
        document.save(buffer)
    raw = buffer.getvalue()
    assert list(extracted(raw)) == [2, 1]
    markdown = parse(raw, PDF)
    assert markdown.index("| First |") < markdown.index("| Second |")


def test_snapping_double_rules_cannot_drop_the_unit_column() -> None:
    # The outer rule snaps beyond the ends of the horizontal lines.
    doubles = "".join(f"{x} 590 m {x} 680 l S\n" for x in (64, 164, 364, 466, 466))
    assert not extracted(outlined_pdf([[]], [], drawing=RULES + doubles + VALUES))


def test_shared_label_and_joined_value_column() -> None:
    # With a shared header, retain the ruled body columns.
    drawing = RULES.replace("260 650 m 260 680", "260 590 m 260 650")
    values = VALUES.replace("(MIN) Tj 100 0 Td (MAX) Tj 100", "(Limits) Tj 200")
    raw = outlined_pdf([[]], [], drawing=drawing + values)
    assert "| Item | Limits | Limits | Unit |" in extracted(raw)[1][0][2]
    drawing = RULES.replace("620 m 360", "620 m 160").replace("260 650", "260 590")
    values = VALUES.replace("200 0 Td (+18)", "100 0 Td (-7) Tj 100 0 Td (+18)")
    raw = outlined_pdf([[]], [], drawing=drawing + values)
    assert "| Alpha | -7 | +18 | mA |" in extracted(raw)[1][0][2]


@pytest.mark.parametrize(
    "drawing",
    [
        VALUES,
        RULES + VALUES.replace("(mA)", "(23)"),
        RULES + VALUES.replace("(+18)", "(1 8)"),
        RULES + VALUES.replace("(+18)", "(10) Tj /F1 8 Tf 5 Ts (2)"),
        RULES + VALUES.replace("200 0 Td", "185 0 Td"),
        RULES.replace("620 m 360", "620 m 160").replace("260 650", "260 590") + VALUES,
    ],
)
def test_unruled_or_ambiguous_pdf_stays_text(drawing: str) -> None:
    assert not extracted(outlined_pdf([[]], [], drawing=drawing))


@pytest.mark.parametrize(
    "drawing",
    [
        RULES + VALUES.replace("200 0 Td (+18)", "94 0 Td (See Thermal Information)"),
        RULES.replace("260 650", "260 590")
        + "360 644 m 460 644 l S\n"
        + VALUES.replace("MIN", "Size").replace("MAX", "Price").replace("+18", "OK"),
        RULES.replace("260 650", "260 590")
        + VALUES.replace("MAX", "Price")
        .replace("630", "636")
        .replace("(+18)", "($1.00) Tj 0 -12 Td ($2.00)"),
        RULES.replace("260 650", "260 590")
        + VALUES.replace("MAX", "Price").replace("(+18)", "(10) Tj /F1 7 Tf 16 6 Td (-6 Ohm)"),
    ],
    ids=["split-word", "empty-row-band", "stacked-prices", "raised-exponent-after-gap"],
)
def test_ambiguous_cell_stays_text(drawing: str) -> None:
    assert not extracted(outlined_pdf([[]], [], drawing=drawing))


@pytest.mark.parametrize(
    "mark",
    [
        "70 640 m 101 640 l S",
        "70 639 31 1 re f",
        "180 630 m 185 640 190 640 195 635 c S",
    ],
    ids=["overline", "filled-overline", "drawing-in-empty-min"],
)
def test_drawn_symbols_are_not_plain_text(mark: str) -> None:
    assert not extracted(outlined_pdf([[]], [], drawing=RULES + VALUES + mark))


def test_wrapped_label_cannot_populate_an_extra_row() -> None:
    rules = RULES.replace("260 650", "260 590") + "160 665 m 460 665 l S\n"
    values = VALUES.replace(
        "70 660 Td (Item) Tj 100 0 Td", "70 669 Td (First) Tj 0 -13 Td (Item) Tj 100 0 Td"
    )
    assert not extracted(outlined_pdf([[]], [], drawing=rules + values))


def test_numeric_header_at_right_of_span_does_not_duplicate_a_value() -> None:
    values = VALUES.replace("(MIN)", "()").replace("(MAX)", "(Value)").replace("(-2.5)", "()")
    assert not extracted(outlined_pdf([[]], [], drawing=RULES + values))


def test_section_label_can_span_measurement_columns() -> None:
    rules = RULES + "60 540 m 460 540 l 460 590 l S 60 540 m 60 590 l S\n"
    values = VALUES.replace("(After)", "(Section)")
    assert (
        "| Section | Section | Section | Section |"
        in extracted(outlined_pdf([[]], [], drawing=rules + values))[1][0][2]
    )


def test_white_background_does_not_split_a_wrapped_cell() -> None:
    values = VALUES.replace("70 630 Td (Alpha)", "70 636 Td (Alpha) Tj 0 -13 Td (wraps)")
    raw = outlined_pdf([[]], [], drawing=RULES + "1 g 60 634 300 16 re f 0 g\n" + values)
    assert "| Alpha wraps |  | +18 | mA |" in extracted(raw)[1][0][2]


def test_uncertain_header_keeps_first_row_as_data() -> None:
    drawing = RULES + VALUES.replace("F2", "F1").replace("Item", "1N4001")
    raw = outlined_pdf([[]], [], drawing=drawing)
    assert extracted(raw)[1][0][2].startswith(
        "|  |  |  |  |\n| --- | --- | --- | --- |\n| 1N4001 | MIN | MAX | Unit |"
    )


def test_table_keeps_interleaved_footnote() -> None:
    drawing = RULES + VALUES.replace(
        "BT /F1 12 Tf 375", "BT /F1 12 Tf 70 520 Td (Note) Tj ET\nBT /F1 12 Tf 375"
    )
    text = parse(outlined_pdf([[]], [], drawing=drawing), PDF)
    assert text.count("Note") == 1
    assert text.count("Alpha") == 1
    assert "| Beta | -2.5 | 8 | mA |" in text
    assert text.index("Note") > text.index("| Beta")


def test_widely_spaced_values_are_not_a_shared_label() -> None:
    drawing = RULES.replace("260 650 m 260 680", "260 590 m 260 650")
    values = VALUES.replace(
        "(MIN) Tj 100 0 Td (MAX) Tj 100", "(A) Tj 60 0 Td (B) Tj 60 0 Td (C) Tj 80"
    )
    assert not extracted(outlined_pdf([[]], [], drawing=drawing + values))


def test_bit_strip_with_labels_above_and_below_is_not_a_table() -> None:
    drawing = """
60 680 m 460 680 l S
60 650 m 460 650 l S
60 620 m 460 620 l S
60 590 m 460 590 l S
60 590 m 60 680 l S
260 620 m 260 650 l S
460 590 m 460 680 l S
BT /F2 12 Tf 70 660 Td (Control) Tj ET
BT /F1 12 Tf 70 630 Td (A) Tj 200 0 Td (B) Tj ET
BT /F1 12 Tf 70 600 Td (Description) Tj ET
"""
    assert not extracted(outlined_pdf([[]], [], drawing=drawing))


def test_divider_continues_below_a_boxed_header() -> None:
    rules = RULES.replace("460 590 m", "460 650 m").replace("620 m 360", "620 m 460")
    raw = outlined_pdf([[]], [], drawing=rules + VALUES.replace("375 615", "375 630"))
    assert "| Alpha |  | +18 | mA |" in extracted(raw)[1][0][2]


def test_short_segments_can_form_a_long_grid() -> None:
    rules = [f"{x} 60 m {x} 660 l S" for x in (60, 110, 160)]
    rules.extend(
        f"{x} {y} m {x + 10} {y} l S" for y in range(60, 661, 10) for x in range(60, 160, 10)
    )
    values = [f"BT /F1 7 Tf 65 {y} Td (A) Tj 50 0 Td (B) Tj ET" for y in range(62, 660, 10)]
    raw = outlined_pdf([[]], [], drawing="\n".join(rules + values))
    assert extracted(raw)[1][0][2].count("| A | B |") == 60


def test_pdfium_must_agree_in_each_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = outlined_pdf([[]], [], drawing=RULES + VALUES)
    original = _pdf_tables._reference

    def shifted(page: Any) -> list[_pdf_tables.Glyph]:
        return [
            c._replace(left=c.left - 100, right=c.right - 100) if c.text == "+" else c
            for c in original(page)
        ]

    monkeypatch.setattr(_pdf_tables, "_reference", shifted)
    assert not extracted(raw)


@pytest.mark.parametrize(
    "error",
    [
        MemoryError(),
        ValueError(),
        subprocess.TimeoutExpired("table", 5),
        subprocess.CalledProcessError(-9, "table"),
    ],
)
def test_optional_table_failure_keeps_native_text(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(_: bytes) -> None:
        raise error

    monkeypatch.setattr(_pdf_tables, "read", fail)
    doc = SimpleNamespace(
        pages={1: None},
        texts=[
            SimpleNamespace(text=x, prov=[SimpleNamespace(page_no=1)])
            for x in ["Limits", "-2.5 mA"]
        ],
    )
    assert _docling._pdf(doc, b"pdf", False, [(0, "Limits", 1)]) == "# Limits\n\n-2.5 mA"


def test_timeout_keeps_only_complete_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    def expire(*args: Any, **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(
            "table", 5, output=b'[2, [[[1,2,3,4], "A", "B"]]]\n[3, [["\xc2'
        )

    monkeypatch.setattr(subprocess, "run", expire)
    assert _pdf_tables.read(b"pdf") == {2: [[[1, 2, 3, 4], "A", "B"]]}


def test_table_cannot_remove_a_bookmark() -> None:
    assert _docling._page_blocks(["Title", "Body"], [(0, "Title")], {0: ([0, 1], "grid")}) == [
        "# Title",
        "Body",
    ]


PAGES = [
    ["Field Report", "1 Introduction", "Why this study.", "Note", "Note", "Scope"],
    ["2 Methods", "Wrapped Long", "Heading Tail", "How it ran."],
]
MARKS: list[Mark] = [
    ("1 Introduction", 0, []),
    ("2 Methods", 1, [("Wrapped Long Heading Tail", 1, [])]),
    ("Note", 0, []),  # twice on its page: ambiguous
    ("Field Report", 1, []),  # on another page than its destination
    ("Absent Title", 0, []),  # nowhere in the text
    ("Scope", 0, []),  # two bookmarks for one line: ambiguous
    ("Scope", 0, []),
]


def test_pdf_bookmarks_mark_whole_lines_only() -> None:
    plain = parse(outlined_pdf(PAGES, []), PDF)
    assert plain == (
        "Field Report 1 Introduction Why this study. Note Note Scope\n\n"
        "2 Methods Wrapped Long Heading Tail How it ran."
    )
    marked = parse(outlined_pdf(PAGES, MARKS), PDF)
    assert marked == (
        "Field Report\n\n# 1 Introduction\n\nWhy this study. Note Note Scope\n\n"
        "# 2 Methods\n\n## Wrapped Long Heading Tail\n\nHow it ran."
    )
    assert words(marked) == words(plain)  # markup only, no text added or lost
    assert [(h.level, h.text) for h in headings(marked)] == [
        (1, "1 Introduction"),
        (1, "2 Methods"),
        (2, "Wrapped Long Heading Tail"),
    ]
    intro = "# 1 Introduction\n\nWhy this study. Note Note Scope\n"
    assert select(marked, ("introduction",))[0] == intro
    assert select(marked, ("methods",))[0].endswith("How it ran.\n")


def test_damaged_outline_keeps_the_text() -> None:
    looped = parse(outlined_pdf(PAGES, MARKS, loop=True), PDF)
    assert words(looped) == words(parse(outlined_pdf(PAGES, []), PDF))

    def broken(**_: object) -> object:
        raise ValueError("bad outline")

    assert _docling._outline(SimpleNamespace(get_toc=broken)) == []


def test_ocr_pages_are_not_matched(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = SimpleNamespace(
        pages={1: None},
        texts=[SimpleNamespace(text="Page 1", prov=[SimpleNamespace(page_no=1)])],
    )
    monkeypatch.setattr(_docling, "_read_scan", lambda _r, _m, p: p.update({1: ["Intro", "x"]}))
    assert _docling._pdf(doc, b"", True, [(0, "Intro", 1)]) == "Intro x"


def test_literal_hash_lines_stay_text() -> None:
    pages = [
        ["Intro", "# participants in sample", "Body text here.", "Methods", "Last."],
        ["# 2 more literal", "Closing words."],
    ]
    plain = parse(outlined_pdf(pages, []), PDF)
    assert plain.startswith("Intro # participants")  # unchanged without bookmarks
    marked = routed(parse(outlined_pdf(pages, [("Intro", 0, []), ("Methods", 0, [])]), PDF))
    assert words(marked) == words(plain)
    assert [h.text for h in headings(marked)] == ["Intro", "Methods"]
    assert select(marked, ("intro",))[0] == (
        "# Intro\n\n\\# participants in sample Body text here.\n"
    )
    # A literal hash opening a later unmarked page does not cut Methods short.
    assert select(marked, ("methods",))[0] == (
        "# Methods\n\nLast.\n\n\\# 2 more literal Closing words.\n"
    )


@pytest.mark.parametrize(
    "order", [["Overview", "Overview Details"], ["Overview Details", "Overview"]]
)
def test_overlapping_bookmarks_give_no_heading(order: list[str]) -> None:
    pages = [["Overview", "Details", "Body text here."], ["Next", "More."]]
    marks: list[Mark] = [(title, 0, []) for title in order] + [("Next", 1, [])]
    marked = routed(parse(outlined_pdf(pages, marks), PDF))
    assert marked == "Overview Details Body text here.\n\n# Next\n\nMore.\n"
    assert select(marked, ("details",)) == ("", ["details"])
    assert select(marked, ("overview",)) == ("", ["overview"])
    assert select(marked, ("next",))[0] == "# Next\n\nMore.\n"


def word_document() -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("Doc Title", level=0)
    document.add_heading("Alpha Heading", level=1)
    para = document.add_paragraph("para ")
    para.add_run("strong").bold = True
    para.add_run(" end")
    document.add_heading("Beta Sub", level=2)
    item = document.add_paragraph("plain ", style="List Bullet")
    item.add_run("bold").bold = True
    item.add_run(" tail")
    document.add_paragraph("nested bullet", style="List Bullet 2")
    document.add_paragraph("second bullet", style="List Bullet")
    document.add_paragraph("Between.")
    document.add_paragraph("step one", style="List Number")
    document.add_paragraph("step one a", style="List Number 2")
    document.add_paragraph("step two", style="List Number")
    document.add_heading("Gamma Deep", level=3)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "c1"
    table.cell(0, 1).paragraphs[0].text = "x"
    table.cell(0, 1).add_paragraph("in cell", style="List Bullet")
    document.add_paragraph("Tail.")
    data = BytesIO()
    document.save(data)
    return data.getvalue()


def test_word_headings_and_lists_from_docling_labels() -> None:
    markdown = parse(word_document(), DOCX)
    assert markdown == (
        "# Doc Title\n\n"
        "## Alpha Heading\n\n"
        "para strong end\n\n"
        "### Beta Sub\n\n"
        "- plain bold tail\n"
        "  - nested bullet\n"
        "- second bullet\n\n"
        "Between.\n\n"
        "1. step one\n"
        "   1. step one a\n"
        "2. step two\n\n"
        "#### Gamma Deep\n\n"
        "|  |  |\n| --- | --- |\n| c1 | x in cell |\n\n"
        "Tail."
    )
    assert select(markdown, ("beta sub",))[0].startswith("### Beta Sub\n\n- plain bold tail\n")
    (table,) = markdown_tables(markdown)
    assert table.type == "table"
    assert table.rows == [["c1", "x in cell"]]  # a list in a cell stays in the cell


def numbered_document(levels: list[tuple[int, str]], starts: tuple[int, ...] = (1, 1, 1)) -> bytes:
    """One Word multilevel list: lvlText "%1." then "%1.%2." then "%1.%2.%3."."""
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    document = Document()
    numbering = document.part.numbering_part.element

    def child(parent: Any, tag: str, **attrs: object) -> Any:
        node = OxmlElement("w:" + tag)
        for key, value in attrs.items():
            node.set(qn("w:" + key), str(value))
        parent.append(node)
        return node

    abstract = OxmlElement("w:abstractNum")
    abstract.set(qn("w:abstractNumId"), "55")
    first = numbering.find(qn("w:num"))
    if first is None:
        numbering.append(abstract)
    else:
        first.addprevious(abstract)
    child(abstract, "multiLevelType", val="multilevel")
    for depth, start in enumerate(starts):
        level = child(abstract, "lvl", ilvl=depth)
        child(level, "start", val=start)
        child(level, "numFmt", val="decimal")
        child(level, "lvlText", val="".join(f"%{j + 1}." for j in range(depth + 1)))
        child(child(level, "pPr"), "ind", left=720 * (depth + 1), hanging=360)
    child(child(numbering, "num", numId=55), "abstractNumId", val=55)
    document.add_paragraph("Before.")
    for depth, text in levels:
        props = document.add_paragraph(text)._p.get_or_add_pPr().get_or_add_numPr()
        props.get_or_add_ilvl().val = depth
        props.get_or_add_numId().val = 55
    document.add_paragraph("After.")
    data = BytesIO()
    document.save(data)
    return data.getvalue()


def list_tree(markdown: str) -> list[tuple[int, str]]:
    """(nesting, text) of each list item as CommonMark parses it."""
    from markdown_it import MarkdownIt

    tokens = MarkdownIt().parse(markdown)
    return [
        (tokens[i].level, tokens[i + 2].content)
        for i in range(len(tokens))
        if tokens[i].type == "list_item_open"
    ]


def test_word_multilevel_labels_keep_items_and_nesting() -> None:
    levels = [(0, "Parent"), (1, "Child"), (2, "Grandchild"), (1, "Child two"), (0, "Next")]
    markdown = routed(parse(numbered_document(levels), DOCX))
    assert markdown == (
        "Before.\n\n"
        "1. Parent\n"
        "   - 1\\.1. Child\n"
        "     - 1\\.1.1. Grandchild\n"
        "   - 1\\.2. Child two\n"
        "2. Next\n\n"
        "After.\n"
    )
    assert list_tree(markdown) == [
        (1, "Parent"),
        (3, "1\\.1. Child"),
        (5, "1\\.1.1. Grandchild"),
        (3, "1\\.2. Child two"),
        (1, "Next"),
    ]


def test_word_nested_list_not_starting_at_one_stays_a_list() -> None:
    # Markdown reads "3." under an item's text as more text, so it becomes a label.
    markdown = routed(parse(numbered_document([(0, "Parent"), (1, "Child")], (1, 3, 1)), DOCX))
    assert "1. Parent\n   - 1\\.3. Child" in markdown
    assert list_tree(markdown) == [(1, "Parent"), (3, "1\\.3. Child")]
    assert list_tree(parse(word_document(), DOCX)) == [
        (1, "plain bold tail"),
        (3, "nested bullet"),
        (1, "second bullet"),
        (1, "step one"),
        (3, "step one a"),
        (1, "step two"),
    ]
