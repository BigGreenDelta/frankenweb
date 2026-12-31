"""Headings, lists and sections from Docling's own labels and the PDF's own bookmarks."""

import asyncio
import re
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest

from frankenweb.engines import _docling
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


def outlined_pdf(pages: list[list[str]], marks: list[Mark], *, loop: bool = False) -> bytes:
    streams = []
    for lines in pages:
        ops = ["BT", "/F1 12 Tf", "72 720 Td", "20 TL"]
        ops.extend(f"({line}) Tj T*" for line in lines)
        streams.append("\n".join([*ops, "ET"]).encode())
    return pdf_streams(streams, marks, loop=loop)


def pdf_streams(streams: list[bytes], marks: list[Mark], *, loop: bool = False) -> bytes:
    """A PDF 1.4 with Helvetica text streams and an optional outline.

    loop makes the last top-level bookmark point back to the first as its next one.
    """
    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    page_ids = []
    for stream in streams:
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        objects.append(b"")  # page, filled below
        page_ids.append(len(objects))
        objects[-1] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (len(objects) - 1)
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


def test_pdf_layout_without_bookmarks() -> None:
    ops = ["BT /F1 24 Tf 1 0 0 1 72 720 Tm (Electrical limits) Tj", "/F1 12 Tf"]
    grid = [
        ["Part", "Minimum", "Maximum", "Unit"],
        ["Supply", "-1.25", "+3.00", "V"],
        ["Clock", "100", "250", "MHz"],
        ["Output", "0.5", "1.5", "mA"],
        ["Power", "1.2", "2.4", "W"],
    ]
    for row, cells in enumerate(grid):
        for col, cell in enumerate(cells):
            ops.append(f"1 0 0 1 {72 + col * 120} {645 - row * 18} Tm ({cell}) Tj")
    ops.append("1 0 0 1 72 510 Tm (End of specifications.) Tj ET")
    markdown = routed(parse(pdf_streams(["\n".join(ops).encode()], []), PDF))
    assert markdown.startswith("# Electrical limits\n")
    assert markdown.endswith("End of specifications.\n")
    (table,) = markdown_tables(markdown)
    assert table.type == "table"
    assert [table.columns, *table.rows] == grid


@pytest.mark.parametrize(
    "value",
    ["1.0 · 1020 µA", "-1.0 · 1020 mA", "+1.0 · 1020 µA", "-1.0 · 10 20 µA", "-1.0 · 10 µA"],
)
def test_pdf_rejects_damaged_table_even_with_detached_exponent(value: str) -> None:
    lines = ["Limits", "Item", "Value", "A", "-1.0 · 1020 µA", "B", "£17.00"]
    layout = f"# Limits\n\n|Item|Value|\n|---|---|\n|A|{value}|\n|B|£17.00|\n\n<sup>20</sup>"
    assert _docling._page_blocks(lines, [], layout) == [
        "# Limits",
        "Item Value A -1.0 · 1020 µA B £17.00",
    ]


def test_pdf_layout_preserves_order_and_bookmarks() -> None:
    lines = ["Intro", "Part", "Price", "A", "£17.00", "B", "£24.00", "End"]
    layout = "# End\n\n|Part|Price|\n|---|---|\n|B|£24.00|\n|A|£17.00|\n\n# Intro"
    assert _docling._page_blocks(lines, [(1, "Intro")], layout) == [
        "## Intro",
        "Part Price A £17.00 B £24.00",
        "# End",
    ]


@pytest.mark.parametrize(
    "lines",
    [
        ["Product Price", "A £17.00"],
        ["Product Price A", "£17.0", "0"],
        ["Product Price", "A £17.0 0", "Product Price", "A £17.0 0"],
        ["Product Price", "A £17.0 0 V"],
    ],
)
def test_pdf_rejects_split_ambiguous_or_partial_table(lines: list[str]) -> None:
    layout = "|Product|Price|\n|---|---|\n|A|£17.0 0|"
    assert _docling._page_blocks(lines, [], layout) == [" ".join(lines)]


def test_pdf_layout_failure_keeps_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    import pdf_inspector

    def fail(raw: bytes) -> None:
        raise ValueError("invalid structure")

    monkeypatch.setattr(pdf_inspector, "extract_pages_markdown_bytes", fail)
    raw = outlined_pdf([["Limits", "Supply -3.5 V"]], [])
    assert _docling.convert(raw, "pdf") == "Limits Supply -3.5 V"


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
    def unexpected(*args: object) -> None:
        pytest.fail("OCR and layout extraction must not share the worker memory budget")

    monkeypatch.setattr(_docling._pdf_layout, "inspect", unexpected)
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
