"""One offline Docling conversion. Only bytes and a format cross the pipe."""

import os
import re
import resource
import sys
from importlib import import_module
from importlib.metadata import version
from io import BytesIO
from typing import Any
from zipfile import BadZipFile, ZipFile

from ..envelope.budget import MAX_BYTES
from ..hardening import no_dumps
from ..workers.host import check_privileges

MAX_PAGES = 250
MAX_EXPANDED = 100_000_000
MAX_MEMORY = 2 * 1024**3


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


def _word(document: Any) -> str:
    from docling_core.types.doc import TableItem, TextItem

    parts = []
    table_level = None
    for item, level in document.iterate_items():
        if table_level is not None and level > table_level:
            continue
        table_level = None
        if isinstance(item, TableItem):
            table_level = level
            parts.append(_table(item.data))
        elif isinstance(item, TextItem):
            parts.append(item.text.strip())
    return "\n\n".join(filter(None, parts))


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


def _pdf(document: Any, raw: bytes, ocr: bool) -> str:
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
    return "\n\n".join(" ".join(pages[n]) for n in sorted(pages))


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
    return _pdf(result.document, raw, mode == "ocr")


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
