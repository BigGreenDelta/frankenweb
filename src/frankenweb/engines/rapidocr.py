"""RapidOCR (PaddleOCR models on onnxruntime) as a DocParser for images: image bytes
in, one recognised text line per Markdown line out. The models ship inside the
rapidocr-onnxruntime wheel, so nothing is downloaded at run time.

Recognition runs on a small pool of worker threads shared by every request; each
worker loads its own engine on first use. onnxruntime gives each engine a few
threads of its own, and workers x threads stays at about the number of physical
cores, so parallel pages do not oversubscribe the CPU. The page-level rules (time
budget, page order, image cap) are the caller's (frankenweb.routes.ocr).

Bounds, checked before any pixel is decoded: the width and height come from the
image header, and an image over OCR_MAX_PIXELS (a few kilobytes of PNG can decode to
gigabytes) or in a format the header reader does not know is refused. A banner requiring more
than OCR_MAX_SLICES slices is also refused before decode. The worker checks the
page deadline again before each slice.

Environment:
    OCR_WORKERS: recognition threads (default: logical CPUs / 4, 1 to 4)
    OCR_THREADS: onnxruntime threads per worker (default: physical cores
        (logical / 2) divided by the workers, at least 1)
    OCR_MAX_PIXELS: largest image read, in pixels (default 25,000,000)
    OCR_MAX_SLICES: slices read per image (default 12)
"""

import asyncio
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from typing import Any

from .base import EngineContext, EngineReply, Health, ParseOpts

# Lines the recogniser is less sure of than this are dropped as noise.
MIN_SCORE = 0.6
# Long side of the image handed to the recogniser; larger images are scaled down
# (very tall description banners are cut into slices of this height).
MAX_SIDE = 1600
OVERLAP = 60  # a line on a cut is whole in one of the two slices
DEFAULT_MAX_PIXELS = 25_000_000
DEFAULT_MAX_SLICES = 12
_WORD = re.compile(r"\w")


def _env_int(env: Mapping[str, str], name: str) -> int:
    try:
        return max(0, int(env.get(name, "").strip() or 0))
    except ValueError:
        return 0


def workers(env: Mapping[str, str] | None = None, cpus: int | None = None) -> int:
    """Recognition threads: OCR_WORKERS, else a quarter of the logical CPUs (1 to 4)."""
    env = os.environ if env is None else env
    cpus = cpus or os.cpu_count() or 1
    found = _env_int(env, "OCR_WORKERS")
    return found if found >= 1 else max(1, min(4, cpus // 4))


def threads_per_worker(env: Mapping[str, str] | None = None, cpus: int | None = None) -> int:
    """onnxruntime threads per engine: OCR_THREADS, else physical cores / workers.
    os.cpu_count() counts logical CPUs; half of them are taken as physical cores."""
    env = os.environ if env is None else env
    cpus = cpus or os.cpu_count() or 1
    found = _env_int(env, "OCR_THREADS")
    if found >= 1:
        return min(found, cpus)
    return max(1, (cpus // 2) // workers(env, cpus))


def _le(data: bytes, at: int, n: int) -> int:
    return int.from_bytes(data[at : at + n], "little")


def _be(data: bytes, at: int, n: int) -> int:
    return int.from_bytes(data[at : at + n], "big")


def image_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from the image header, without decoding: PNG, JPEG, GIF, WebP
    AVIF and BMP. None for anything else or a header that is cut short."""
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis", b"mif1", b"msf1"):
        from PIL import Image

        # Read the AVIF metadata without decoding the pixels. The usual OCR
        # size and slice limits still apply before OpenCV decodes the image.
        try:
            with Image.open(BytesIO(data), formats=("AVIF",)) as image:
                return image.size
        except OSError:
            return None
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return _be(data, 16, 4), _be(data, 20, 4)
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return _le(data, 6, 2), _le(data, 8, 2)
    if data[:2] == b"BM" and len(data) >= 26 and _le(data, 14, 4) >= 40:
        return _le(data, 18, 4), abs(int.from_bytes(data[22:26], "little", signed=True))
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        kind = data[12:16]
        if kind == b"VP8 ":
            return _le(data, 26, 2) & 0x3FFF, _le(data, 28, 2) & 0x3FFF
        if kind == b"VP8L":
            bits = _le(data, 21, 4)
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if kind == b"VP8X":
            return _le(data, 24, 3) + 1, _le(data, 27, 3) + 1
        return None
    if data[:2] == b"\xff\xd8":
        at = 2
        while at + 9 < len(data):
            if data[at] != 0xFF:
                return None
            marker = data[at + 1]
            if marker == 0xFF:  # fill byte
                at += 1
                continue
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return _be(data, at + 7, 2), _be(data, at + 5, 2)
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                at += 2
                continue
            at += 2 + _be(data, at + 2, 2)
        return None
    return None


def _limit(env: Mapping[str, str], name: str, default: int) -> int:
    found = _env_int(env, name)
    return found if found >= 1 else default


def clean(lines: list[str]) -> list[str]:
    """Drop stray marks product photos give ("+", ".", one CJK character): a line needs
    two letters or digits to count as text."""
    return [line for line in lines if len(_WORD.findall(line)) >= 2]


def rows(result: list) -> list[str]:
    """RapidOCR boxes as text rows: boxes side by side join, left to right. Spec sheets
    in images are tables; the recogniser returns each cell on its own."""
    boxes = []
    for box, text, score in result:
        text = str(text).strip()
        if not text or float(score) < MIN_SCORE:
            continue
        ys = [float(p[1]) for p in box]
        xs = [float(p[0]) for p in box]
        boxes.append((min(ys), max(ys), min(xs), text))
    boxes.sort(key=lambda b: (b[0] + b[1]) / 2)
    out: list[list[tuple]] = []
    for box in boxes:
        centre = (box[0] + box[1]) / 2
        if out:
            row = out[-1]
            r_top = sum(b[0] for b in row) / len(row)
            r_bottom = sum(b[1] for b in row) / len(row)
            # Same row: the centre lies inside the row's band.
            if r_top <= centre <= r_bottom:
                row.append(box)
                continue
        out.append([box])
    lines = [" ".join(b[3] for b in sorted(row, key=lambda b: b[2])) for row in out]
    return clean(lines)


def slices(image: Any) -> list[Any]:
    """The image scaled to at most MAX_SIDE wide, cut into MAX_SIDE-high slices."""
    import cv2

    height, width = image.shape[:2]
    if width > MAX_SIDE:
        scale = MAX_SIDE / width
        image = cv2.resize(image, (MAX_SIDE, max(1, int(height * scale))))
        height = image.shape[0]
    out = []
    top = 0
    while top < height:
        out.append(image[top : min(height, top + MAX_SIDE)])
        if top + MAX_SIDE >= height:
            break
        top += MAX_SIDE - OVERLAP
    return out


class ImageLimitError(ValueError):
    """A fixed diagnostic, safe to include in the reply."""


class RapidOcr:
    caps = frozenset({"ocr"})

    def __init__(self, ctx: EngineContext, env: Mapping[str, str] | None = None) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version
        self._env = os.environ if env is None else env
        self._local = threading.local()
        self._pool: ThreadPoolExecutor | None = None
        self._pool_lock = threading.Lock()
        self._health: Health | None = None
        self.max_pixels = _limit(self._env, "OCR_MAX_PIXELS", DEFAULT_MAX_PIXELS)
        self.max_slices = _limit(self._env, "OCR_MAX_SLICES", DEFAULT_MAX_SLICES)
        self.recognise: Callable[[bytes, float | None], list[str]] = self._recognise

    @property
    def parallel(self) -> int:
        """Recognitions this engine runs at once (its pool's threads)."""
        return workers(self._env)

    async def start(self) -> None:
        # Probe once before the core accepts requests. A failed native OpenCV
        # import can leave cv2 at the front of sys.path, causing spawned page
        # converters to load cv2/typing in place of the standard library.
        if self._health is not None:
            return
        path = sys.path.copy()
        try:
            import rapidocr_onnxruntime  # noqa: F401
        except (ImportError, OSError) as exc:
            sys.path[:] = path
            self._health = Health(False, f"OCR runtime unavailable ({type(exc).__name__})")
        else:
            self._health = Health(True)

    async def stop(self) -> None:
        with self._pool_lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    async def health(self) -> Health:
        await self.start()
        assert self._health is not None
        return self._health

    def _engine(self) -> Any:
        engine = getattr(self._local, "engine", None)
        if engine is None:
            from rapidocr_onnxruntime import RapidOCR

            engine = RapidOCR(
                intra_op_num_threads=threads_per_worker(self._env), inter_op_num_threads=1
            )
            self._local.engine = engine
        return engine

    def _get_pool(self) -> ThreadPoolExecutor:
        with self._pool_lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=workers(self._env), thread_name_prefix="ocr"
                )
            return self._pool

    def _recognise(self, data: bytes, deadline: float | None = None) -> list[str]:
        """The text lines in one image, top to bottom. Blocking: runs in the pool.
        Stops between slices once the deadline (time.monotonic) has passed, and after
        OCR_MAX_SLICES slices."""
        size = image_size(data)
        if size is None or min(size) < 1:
            raise ValueError("not a readable image")
        width, height = size
        if width * height > self.max_pixels:
            raise ImageLimitError(f"image over the {self.max_pixels:g} pixel cap")
        scaled_height = height if width <= MAX_SIDE else max(1, int(height * (MAX_SIDE / width)))
        if scaled_height > MAX_SIDE + (self.max_slices - 1) * (MAX_SIDE - OVERLAP):
            raise ImageLimitError(f"image over the {self.max_slices} slice cap")
        if deadline is not None and time.monotonic() >= deadline:
            raise ImageLimitError("over the OCR time budget")

        import cv2
        import numpy as np

        flags = cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION
        image = cv2.imdecode(np.frombuffer(data, np.uint8), flags)
        if image is None:
            raise ValueError("not a readable image")
        lines: list[str] = []
        for part in slices(image):
            if deadline is not None and time.monotonic() >= deadline:
                raise ImageLimitError("over the OCR time budget")
            result, _ = self._engine()(part)
            for text in rows(result or []):
                if text in lines[-4:]:  # the slice overlap can read a line twice
                    continue
                lines.append(text)
        return lines

    async def parse(
        self, raw: bytes, mime: str, url: str, opts: ParseOpts | None = None
    ) -> EngineReply:
        deadline = time.monotonic() + opts.timeout_s if opts else None
        return await self.parse_until(raw, mime, url, deadline)

    async def parse_until(
        self, raw: bytes, mime: str, url: str, deadline: float | None
    ) -> EngineReply:
        start = time.monotonic()
        if not mime.startswith("image/"):
            return EngineReply("failed", None, url, mime, error="not an image")
        if self._health is not None and not self._health.ok:
            return EngineReply("failed", None, url, mime, error=self._health.detail)
        loop = asyncio.get_running_loop()
        try:
            lines = await loop.run_in_executor(self._get_pool(), self.recognise, raw, deadline)
        except ImageLimitError as exc:
            return EngineReply("failed", None, url, mime, error=str(exc))
        except Exception as exc:  # noqa: BLE001 - one unreadable image is that image's failure
            detail = str(exc).strip()
            error = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
            return EngineReply("failed", None, url, mime, error=error)
        return EngineReply(
            "ok",
            200,
            url,
            "text/markdown",
            markdown="\n".join(lines),
            wall_s=time.monotonic() - start,
        )
