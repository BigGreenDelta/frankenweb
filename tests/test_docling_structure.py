"""Headings, lists and sections from Docling's own labels and the PDF's own bookmarks."""

import asyncio
import re
from io import BytesIO
from types import SimpleNamespace

import pytest

from frankenweb.engines import _docling
from frankenweb.engines.base import EngineContext
from frankenweb.engines.docling import DOCX, PDF, Docling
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


def outlined_pdf(pages: list[list[str]], marks: list[Mark], *, loop: bool = False) -> bytes:
    """A PDF 1.4 with one Helvetica text line per entry and an optional outline.

    loop makes the last top-level bookmark point back to the first as its next one.
    """
    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    page_ids = []
    for lines in pages:
        ops = ["BT", "/F1 12 Tf", "72 720 Td", "20 TL"]
        for line in lines:
            ops.append(f"({line}) Tj T*")
        stream = "\n".join([*ops, "ET"]).encode()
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
