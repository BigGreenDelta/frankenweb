"""CPU-only conversions of the public corpus, with no URL access by the engine."""

import asyncio
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from frankenweb.engines import _docling, docling
from frankenweb.engines.base import EngineContext, ParseOpts
from frankenweb.engines.docling import DOCX, PDF, Docling
from frankenweb.envelope.blocks import markdown_tables

FIXTURES = Path(__file__).parents[1] / "corpus" / "fixtures"
VERSION = "2.150.1"


def test_native_probe_and_version() -> None:
    async def check() -> None:
        engine = Docling(EngineContext("docling", VERSION))
        assert (await engine.health()).ok
        await engine.stop()
        assert not (await engine.health()).ok
        other = Docling(EngineContext("docling", "0.0.0"))
        assert not (await other.health()).ok

    asyncio.run(check())


def test_word_grid() -> None:
    raw = (FIXTURES / "govuk-docx/00.docx").read_bytes()
    engine = Docling(EngineContext("docling", VERSION))
    reply = asyncio.run(engine.parse(raw, DOCX, "https://example.invalid/doc"))
    assert reply.status == "ok" and "Risk Assessment Template" in reply.markdown
    (table,) = markdown_tables(reply.markdown)
    assert table.type == "table" and table.columns == [""] * 9
    assert table.rows == [
        [
            "Facility / Activity",
            "Identify the hazards",
            "",
            "Who/what may be harmed",
            "Risk likelihood",
            "Severity of harm",
            "Overall risk",
            "Existing control measures",
            "Recommendations/ further action required",
        ]
    ]


def test_ocr_only_when_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = SimpleNamespace(
        pages={1: None, 2: None},
        texts=[
            SimpleNamespace(text="First page", prov=[SimpleNamespace(page_no=1)]),
            SimpleNamespace(text="Page 2 of 2", prov=[SimpleNamespace(page_no=2)]),
        ],
    )
    calls = []

    def read(raw: bytes, missing: list[int], pages: dict[int, list[str]]) -> None:
        calls.append(missing)
        pages[2] = ["Second page"]

    monkeypatch.setattr(_docling, "_read_scan", read)
    assert not _docling._pdf(doc, b"", False)
    assert calls == []
    assert _docling._pdf(doc, b"", True) == "First page\n\nSecond page"
    assert calls == [[2]]


def test_raster_only_pdf_uses_bundled_ocr_on_request() -> None:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (750, 168), "white")
    draw = ImageDraw.Draw(image)
    draw.text((20, 45), "QUICK TEST 123", fill="black", font=ImageFont.load_default(size=65))
    data = BytesIO()
    image.save(data, format="PDF")
    parser = Docling(EngineContext("docling", VERSION))

    async def check() -> None:
        plain = await parser.parse(data.getvalue(), PDF, "")
        assert plain.status == "failed" and not plain.markdown
        result = await parser.parse(data.getvalue(), PDF, "", ParseOpts(ocr=True))
        assert result.status == "ok" and "QUICK TEST" in result.markdown

    asyncio.run(check())


@pytest.mark.parametrize("exit_mode", ["cancel", "timeout", "stop"])
def test_child_reaped(monkeypatch: pytest.MonkeyPatch, exit_mode: str) -> None:
    monkeypatch.setattr(
        docling, "_command", lambda *_: [sys.executable, "-Ic", "import time; time.sleep(60)"]
    )
    engine = Docling(EngineContext("docling", VERSION))

    async def check() -> None:
        async with asyncio.timeout(5):
            opts = ParseOpts(timeout_s=0.5 if exit_mode == "timeout" else 5)
            task = asyncio.create_task(engine.parse(b"%PDF-1.7", PDF, "", opts))
            while engine._child is None:
                await asyncio.sleep(0.01)
            proc = engine._child
            if exit_mode == "cancel":
                task.cancel()
            if exit_mode == "stop":
                await engine.stop()
            with pytest.raises(TimeoutError if exit_mode == "timeout" else asyncio.CancelledError):
                await task
            assert proc.returncode is not None and engine._child is None

    asyncio.run(check())
