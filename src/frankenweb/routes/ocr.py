"""Text read from a page's images, within a time budget, through an OCR DocParser.

The recognition itself is an engine's (a DocParser with the "ocr" cap: image bytes
in, one text line per Markdown line out). This module owns the page-level rules:
every image downloads at once (up to OCR_DOWNLOADS), images go to the parser in
page order, and an image whose recognition has not started by the deadline is
skipped, so the skipped ones are the tail of the page. A deadline-aware parser
also stops work between slices. A parser that runs several recognitions at once says
how many in its parallel attribute (default 1); no more than that are handed to it at
a time, so "started" means a recognition slot was free.

Environment:
    OCR_BUDGET_S: wall-clock seconds per page for downloading and reading (default 15)
    OCR_MAX_IMAGES: safety cap on images read per page (default 60)
    OCR_MAX_BYTES: largest image downloaded, in bytes (default 4 MB)
    OCR_DOWNLOADS: image downloads at once per page (default 8)
"""

import asyncio
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from ..engines.base import DocParser

DEFAULT_MAX_IMAGES = 60
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_BUDGET_S = 15.0
DEFAULT_DOWNLOADS = 8
_WORD = re.compile(r"\w")

# url -> image bytes, or None when the download failed or was too large.
type Downloader = Callable[[str], Awaitable[bytes | None]]


def _env_number(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        return default


@dataclass(frozen=True)
class Limits:
    max_images: int = DEFAULT_MAX_IMAGES
    max_bytes: int = DEFAULT_MAX_BYTES
    budget_s: float = DEFAULT_BUDGET_S
    downloads: int = DEFAULT_DOWNLOADS

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Limits:
        env = os.environ if env is None else env
        return cls(
            int(_env_number(env, "OCR_MAX_IMAGES", DEFAULT_MAX_IMAGES)),
            int(_env_number(env, "OCR_MAX_BYTES", DEFAULT_MAX_BYTES)),
            _env_number(env, "OCR_BUDGET_S", DEFAULT_BUDGET_S),
            max(1, int(_env_number(env, "OCR_DOWNLOADS", DEFAULT_DOWNLOADS))),
        )


def clean(lines: list[str]) -> list[str]:
    """Drop stray marks that product photos give ("+", ".", one CJK character). A line
    needs two letters or digits to count as text."""
    return [line for line in lines if len(_WORD.findall(line)) >= 2]


def _mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return "image/avif"
    return "image/jpeg"


def _failure(reason: str) -> str:
    return f"OCR failed: {' '.join(reason.split())[:160]}"


@dataclass
class OcrResult:
    """Text read from the images of one page, by image URL, in page order."""

    texts: dict[str, list[str]] = field(default_factory=dict)
    # URL -> why the image was not read (too large, over budget, error, ...).
    skipped: dict[str, str] = field(default_factory=dict)
    seconds: float = 0.0


class _OverBudget(Exception):
    pass


async def read_images(
    urls: list[str],
    download: Downloader,
    parser: DocParser,
    limits: Limits | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> OcrResult:
    """OCR urls within the time budget and the safety cap (see the module docstring)."""
    limits = limits or Limits()
    start = clock()
    deadline = start + limits.budget_s
    over = f"over the {limits.budget_s:g} s OCR time budget"
    gate = asyncio.Semaphore(limits.downloads)
    batch = urls[: limits.max_images]
    # handed[i] is set once image i went to the parser (or was dropped), so image
    # i + 1 waits its turn and recognition starts in page order.
    handed = [asyncio.Event() for _ in batch]
    # As many recognitions at once as the parser runs in parallel, so an image whose
    # recognition has not started by the deadline is still waiting here.
    slots = asyncio.Semaphore(max(1, int(getattr(parser, "parallel", 1) or 1)))
    texts: dict[str, list[str]] = {}
    skipped: dict[str, str] = {}

    async def fetch(url: str) -> bytes | None:
        async with gate:
            left = deadline - clock()
            if left <= 0:
                raise _OverBudget
            try:
                return await asyncio.wait_for(download(url), left)
            except TimeoutError:
                raise _OverBudget from None

    async def one(index: int, url: str) -> None:
        data = None
        try:
            try:
                data = await fetch(url)
            except _OverBudget:
                skipped[url] = over
            except Exception as exc:  # noqa: BLE001 - one bad image is not the page
                skipped[url] = f"download failed: {type(exc).__name__}"
            # Even a failed download must wait its turn before unblocking
            # the next image, or a later success can overtake a slow first one.
            if index:
                await handed[index - 1].wait()
            if not data:
                skipped.setdefault(url, "download failed or image too large")
                return
            # A parser slot, taken in page order: recognition starts when one is free.
            await slots.acquire()
        finally:
            handed[index].set()
        try:
            if clock() >= deadline:
                skipped[url] = over
                return
            try:
                parse_until = getattr(parser, "parse_until", None)
                async with asyncio.timeout(max(0, deadline - clock())):
                    if parse_until is not None:
                        reply = await parse_until(data, _mime(data), url, deadline)
                    else:
                        reply = await parser.parse(data, _mime(data), url)
            except TimeoutError:
                skipped[url] = over
                return
            except Exception as exc:  # noqa: BLE001
                detail = str(exc).strip()
                reason = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
                skipped[url] = _failure(reason)
                return
        finally:
            slots.release()
        if reply.status != "ok":
            skipped[url] = _failure(reply.error or reply.status)
            return
        texts[url] = clean([ln.strip() for ln in reply.markdown.splitlines() if ln.strip()])

    tasks = [asyncio.create_task(one(i, u)) for i, u in enumerate(batch)]
    try:
        await asyncio.gather(*tasks)
    finally:
        # A probe can stop the entire batch on an unsafe reply.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for url in urls[limits.max_images :]:
        skipped[url] = f"over the {limits.max_images}-image safety cap"
    result = OcrResult(seconds=clock() - start)
    result.texts = {u: texts[u] for u in urls if u in texts}
    result.skipped = {u: skipped[u] for u in urls if u in skipped}
    return result
