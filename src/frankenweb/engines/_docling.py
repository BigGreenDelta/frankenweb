"""One offline Docling conversion. Only bytes and a format cross the pipe."""

import os
import re
import resource
import sys
import unicodedata
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from importlib import import_module
from importlib.metadata import version
from io import BytesIO
from itertools import islice
from typing import Any
from zipfile import BadZipFile, ZipFile

from ..envelope.budget import MAX_BYTES
from ..envelope.tokens import ATX
from ..hardening import no_dumps
from ..workers.host import check_privileges
from . import _pdf_tables

MAX_PAGES = 250
MAX_EXPANDED = 100_000_000
MAX_MEMORY = 2 * 1024**3
MAX_OUTLINE = 2000
MAX_OUTLINE_DEPTH = 6
HEADING_LINES = 3  # a bookmarked title may wrap


class TooLarge(Exception):
    """Refuse the input without retrying another reader."""


def _check_docx(raw: bytes) -> None:
    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 5000 or sum(i.file_size for i in entries) > MAX_EXPANDED:
            raise TooLarge
        if "word/document.xml" not in archive.namelist():
            raise BadZipFile


def _table(data: Any) -> str:
    # Grid projections repeat merged cells. Place text at the origin only.
    if data.num_cols * data.num_rows > 100_000:
        raise TooLarge
    rows = [[""] * data.num_cols for _ in range(data.num_rows)]
    for cell in data.table_cells:
        text = " ".join(cell.text.split()).replace("|", r"\|")
        rows[cell.start_row_offset_idx][cell.start_col_offset_idx] = text
    rows = [row for row in rows if any(row)]
    if not rows:
        return ""
    # A one-row form still needs a body row in Markdown.
    header = rows.pop(0) if len(rows) > 1 else [""] * data.num_cols
    return "\n".join(
        "| " + " | ".join(row) + " |" for row in [header, ["---"] * data.num_cols, *rows]
    )


def _flat(text: str) -> str:
    return " ".join(text.split())


# A CommonMark ordered list marker. A Word label such as "1.2." or "a)" is not one.
_ORDERED = re.compile(r"(\d{1,9})[.)]")


def _label(item: Any) -> str:
    return item.marker.strip() if item.enumerated else ""


def _plain_numbers(items: list[Any], nested: bool) -> bool:
    """Whether a list's own labels can stay its Markdown markers.

    They must all be plain numbers. A nested list must also start at 1: Markdown
    reads any other first number under an item's text as more of that text.
    """
    labels = [_label(item) for item in items]
    if not labels or not all(_ORDERED.fullmatch(label) for label in labels):
        return False
    first = _ORDERED.fullmatch(labels[0])
    return not nested or (first is not None and int(first.group(1)) == 1)


def _list_marker(item: Any, plain: bool) -> tuple[str, str]:
    """(Markdown marker, label kept as text) for one Docling list item.

    Labels of a list that cannot keep them as markers go after a "-" bullet, a
    leading number escaped so Markdown reads the label as text.
    """
    label = _label(item)
    if plain:
        return label, ""
    if not label:
        return "-", ""
    return "-", re.sub(r"^(\d+)([.)])", r"\1\\\2", label) + " "


def _word(document: Any) -> str:
    """Docling's own labels: title, section header level, list nesting and marker.

    Tables keep the grid form of _table. Runs of one paragraph (an inline group)
    stay one paragraph.
    """
    from docling_core.types.doc import (
        InlineGroup,
        ListGroup,
        ListItem,
        SectionHeaderItem,
        TableItem,
        TextItem,
        TitleItem,
    )

    def runs(group: Any) -> str:
        return "".join(
            node.text
            for node, _ in document.iterate_items(root=group)
            if isinstance(node, TextItem)
        )

    parts: list[tuple[str, int]] = []  # (block, list run or 0)
    skip_level = None
    lists: list[list[Any]] = []  # open groups: [level, item indent, content indent, plain]
    run = 0
    read: set[str] = set()  # inline groups already used as a list item's text
    for item, level in document.iterate_items(with_groups=True):
        if skip_level is not None and level > skip_level:
            continue
        skip_level = None
        while lists and lists[-1][0] >= level:
            lists.pop()
        if isinstance(item, ListGroup):
            if not lists:
                run += 1
            members = [c.resolve(document) for c in item.children]
            plain = _plain_numbers([m for m in members if isinstance(m, ListItem)], bool(lists))
            lists.append([level, lists[-1][2] if lists else "", "", plain])
        elif isinstance(item, TableItem):
            skip_level = level
            parts.append((_table(item.data), 0))
        elif isinstance(item, InlineGroup):
            skip_level = level
            if item.self_ref not in read:
                parts.append((_flat(runs(item)), 0))
        elif isinstance(item, ListItem):
            text = item.text
            if not text.strip():
                # Mixed formatting puts the item's words in an inline group child.
                inline = [c.resolve(document) for c in item.children]
                inline = [c for c in inline if isinstance(c, InlineGroup)]
                text = "".join(map(runs, inline))
                read.update(c.self_ref for c in inline)
            marker, label = _list_marker(item, bool(lists) and lists[-1][3])
            indent = lists[-1][1] if lists else ""
            if lists:
                lists[-1][2] = indent + " " * (len(marker) + 1)
            if text := _flat(text):
                parts.append((f"{indent}{marker} {label}{text}", run if lists else 0))
        elif isinstance(item, TitleItem):
            parts.append((f"# {_flat(item.text)}" if item.text.strip() else "", 0))
        elif isinstance(item, SectionHeaderItem):
            mark = "#" * min(6, max(1, item.level) + 1)
            parts.append((f"{mark} {_flat(item.text)}" if item.text.strip() else "", 0))
        elif isinstance(item, TextItem):
            parts.append((item.text.strip(), 0))
    text = ""
    previous = 0
    for block, list_run in parts:
        if not block:
            continue
        if text:
            text += "\n" if list_run and list_run == previous else "\n\n"
        text += block
        previous = list_run
    return text


def _read_scan(raw: bytes, missing: list[int], pages: dict[int, list[str]]) -> None:
    import pypdfium2 as pdfium

    from .base import EngineContext
    from .rapidocr import RapidOcr

    engine = RapidOcr(EngineContext("rapidocr", "local"))
    with pdfium.PdfDocument(raw) as pdf:
        for number in missing:
            page = pdf[number - 1]
            width, height = page.get_size()
            if min(width, height) <= 0 or width * height * 4 > engine.max_pixels:
                raise TooLarge
            image = page.render(scale=2)
            buffer = BytesIO()
            image.to_pil().save(buffer, format="PNG")
            image.close()
            page.close()
            pages[number] = engine.recognise(buffer.getvalue(), None)


def _outline(pdf: Any) -> list[tuple[int, str, int]]:
    """(level, title, page number) of the document's own bookmarks."""
    entries = []
    try:
        for mark in islice(pdf.get_toc(max_depth=MAX_OUTLINE_DEPTH), MAX_OUTLINE):
            dest = mark.get_dest()
            index = dest.get_index() if dest is not None else None
            if index is not None and (title := _flat(mark.get_title())):
                entries.append((mark.level, title, index + 1))
    except Exception:  # A damaged outline only costs headings, never the text.
        return []
    return entries


# A bookmark title may use typographic quotes where the page text has plain ones.
_QUOTES = str.maketrans("‘’‚‛“”„‟", "''''" + '""""')


def _key(text: str) -> str:
    return _flat(unicodedata.normalize("NFKC", text).translate(_QUOTES)).casefold()


def _prose(text: str) -> str:
    """Keep a line that reads like an ATX heading as literal text.

    Only used once bookmarks add headings, so a literal "# 3 people" in the text
    cannot end a bookmarked section early.
    """
    return "\\" + text if ATX.match(text) else text


type Replacements = dict[int, tuple[list[int], str]]  # first line -> (matching lines, Markdown)


def _tables(document: Any, raw: bytes, missing: list[int]) -> dict[int, Replacements]:
    proposals = _pdf_tables.read(raw)
    if not proposals:
        return {}
    items: dict[int, list[Any]] = {}
    for item in document.texts:
        if item.prov and (n := item.prov[0].page_no) in proposals and n not in missing:
            items.setdefault(n, []).append(item)
    result: dict[int, Replacements] = {}
    for n, page in items.items():
        height = document.pages[n].size.height
        boxes = [item.prov[0].bbox.to_top_left_origin(page_height=height) for item in page]
        for (left, top, right, bottom), original, markdown in proposals[n]:
            indices = [
                i
                for i, b in enumerate(boxes)
                if left <= (b.l + b.r) / 2 < right and top <= (b.t + b.b) / 2 < bottom
            ]
            if not indices:
                continue
            # Docling can join adjacent columns or emit the cells out of order.
            text = "".join(page[i].text for i in indices)
            if _pdf_tables.signature(original) == _pdf_tables.signature(text):
                result.setdefault(n, {})[indices[0]] = (indices, markdown)
    return result


def _page_blocks(
    lines: list[str], outline: list[tuple[int, str]], tables: Replacements | None = None
) -> list[str]:
    """Promote whole lines that match one outline title exactly and once.

    Candidates whose lines overlap are all dropped: the text alone cannot say which
    bookmark owns the shared lines, and the outline order must not decide it.
    """
    tables = tables or {}
    keys = [_key(line) for line in lines]
    windows: dict[str, list[tuple[int, int]]] = {}  # text: (first line, line count)
    for size in range(1, HEADING_LINES + 1):
        for start in range(len(lines) - size + 1):
            windows.setdefault(" ".join(keys[start : start + size]), []).append((start, size))
    titles = Counter(_key(title) for _, title in outline)
    candidates: list[tuple[int, int, int]] = []  # (first line, line count, level)
    for level, title in outline:
        want = _key(title)
        spots = windows.get(want, [])
        if len(spots) == 1 and titles[want] == 1:
            candidates.append((*spots[0], level))
    cover = Counter(line for start, size, _ in candidates for line in range(start, start + size))
    found = {
        start: (size, level)
        for start, size, level in candidates
        if all(cover[line] == 1 for line in range(start, start + size))
    }
    # A table cannot swallow a bookmark or overlap another replacement.
    for indices, _ in tables.values():
        cover.update(indices)
    consumed: set[int] = set()
    blocks: list[str] = []
    text: list[str] = []
    for index, line in enumerate(lines):
        if index in consumed:
            continue
        if index in tables and all(cover[k] == 1 for k in tables[index][0]):
            indices, markdown = tables[index]
            blocks.extend([_prose(" ".join(text)), markdown])
            text = []
            consumed.update(indices)
        elif index in found:
            size, level = found[index]
            blocks.append(_prose(" ".join(text)))
            text = []
            heading = " ".join(lines[index : index + size])
            blocks.append("#" * min(6, level + 1) + " " + _flat(heading))
            consumed.update(range(index, index + size))
        else:
            text.append(line)
    blocks.append(_prose(" ".join(text)))
    return [block for block in blocks if block.strip()]


def _pdf(document: Any, raw: bytes, ocr: bool, outline: Sequence[tuple[int, str, int]] = ()) -> str:
    pages: dict[int, list[str]] = {number: [] for number in document.pages}
    for item in document.texts:
        if item.prov:
            pages[item.prov[0].page_no].append(item.text.strip())

    def sparse(lines: list[str]) -> bool:
        text = " ".join(lines).strip()
        return not text or bool(re.fullmatch(r"(?i)(?:page\s*)?\d+(?:\s*(?:of|/)\s*\d+)?", text))

    missing = [n for n, lines in pages.items() if sparse(lines)]
    if missing and ocr:
        _read_scan(raw, missing, pages)
    if not pages or any(sparse(lines) for lines in pages.values()):
        return ""
    marks: dict[int, list[tuple[int, str]]] = {}
    for level, title, number in outline:
        if number in pages and number not in missing:  # OCR lines are not matched.
            marks.setdefault(number, []).append((level, title))

    def render(tables: dict[int, Replacements]) -> str:
        prose = _prose if marks else str
        return "\n\n".join(
            "\n\n".join(_page_blocks(pages[n], marks.get(n, []), tables.get(n)))
            if n in marks or n in tables
            else prose(" ".join(pages[n]))
            for n in sorted(pages)
        )

    if raw:
        # The optional pass cannot cost the native read.
        with suppress(Exception):
            tables = _tables(document, raw, missing)
            if tables:
                text = render(tables)
                if len(text.encode()) <= MAX_BYTES:
                    return text
    return render({})


def convert(raw: bytes, mode: str) -> str:
    from docling.datamodel.base_models import ConversionStatus, DocumentStream, InputFormat
    from docling.datamodel.pipeline_options import NativePdfPipelineOptions
    from docling.document_converter import DocumentConverter, NativePdfFormatOption

    pdf = InputFormat.PDF
    converter = DocumentConverter(
        allowed_formats=[pdf, InputFormat.DOCX],
        format_options={
            pdf: NativePdfFormatOption(
                pipeline_options=NativePdfPipelineOptions(
                    parser_threads=min(4, os.process_cpu_count() or 1),
                    enable_remote_services=False,
                )
            )
        },
    )
    if mode == "check":
        import docx  # noqa: F401

        import_module("docling_parse.pdf_parsers")

        converter.initialize_pipeline(pdf)
        converter.initialize_pipeline(InputFormat.DOCX)
        return "ready"
    if len(raw) > MAX_BYTES:
        raise TooLarge
    if mode == "docx":
        _check_docx(raw)
    else:
        import pypdfium2 as pdfium

        with pdfium.PdfDocument(raw) as source:
            count = len(source)
            if count > MAX_PAGES:
                raise TooLarge
            outline = _outline(source)
    suffix = "docx" if mode == "docx" else "pdf"
    result = converter.convert(
        DocumentStream(name="input." + suffix, stream=BytesIO(raw)),
        max_num_pages=MAX_PAGES,
        max_file_size=MAX_BYTES,
    )
    if result.status != ConversionStatus.SUCCESS:
        return ""
    if mode == "docx":
        return _word(result.document)
    if len(result.document.pages) != count:
        return ""
    return _pdf(result.document, raw, mode == "ocr", outline)


def _offline(event: str, _args: tuple[Any, ...]) -> None:
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        raise OSError("offline document conversion")


def main() -> int:
    check_privileges("docling", sys.argv[3] if len(sys.argv) == 4 else "")
    no_dumps()
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = MAX_MEMORY if hard == resource.RLIM_INFINITY else min(MAX_MEMORY, hard)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    sys.addaudithook(_offline)
    from .docling import INCOMPLETE
    from .rapidocr import ImageLimitError

    # Keep native diagnostics off the result pipe.
    with os.fdopen(os.dup(1), "wb") as output:
        os.dup2(2, 1)
        if version("docling-slim") != sys.argv[2]:
            return 3
        try:
            text = convert(sys.stdin.buffer.read(MAX_BYTES + 1), sys.argv[1])
            text = re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()
            if not any(c.isalnum() for c in text):
                return INCOMPLETE
            data = text.encode()
            if len(data) > MAX_BYTES:
                return 2
            output.write(data)
        except TooLarge, MemoryError, ImageLimitError:
            return 2
        except PermissionError, TimeoutError:
            return 126
        except Exception:  # A malformed input can raise in any of the native readers.
            return INCOMPLETE
    return 0


if __name__ == "__main__":
    sys.exit(main())
