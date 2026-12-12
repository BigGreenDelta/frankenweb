"""RapidOCR (PaddleOCR models on onnxruntime) as a DocParser for images: image bytes
in, one recognised text line per Markdown line out. The models ship inside the
rapidocr-onnxruntime wheel, so nothing is downloaded at run time.

Recognition runs on a small pool of worker threads shared by every request; each
worker loads its own engine on first use. onnxruntime gives each engine a few
threads of its own, and workers x threads stays at about the number of physical
cores, so parallel pages do not oversubscribe the CPU. The page-level rules (time
budget, page order, image cap) are the caller's (frankenweb.routes.ocr).

Environment:
    OCR_WORKERS: recognition threads (default: logical CPUs / 4, 1 to 4)
    OCR_THREADS: onnxruntime threads per worker (default: physical cores
        (logical / 2) divided by the workers, at least 1)
"""

import asyncio
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .base import EngineContext, EngineReply, Health

# Lines the recogniser is less sure of than this are dropped as noise.
MIN_SCORE = 0.6
# Long side of the image handed to the recogniser; larger images are scaled down
# (very tall description banners are cut into slices of this height).
MAX_SIDE = 1600
OVERLAP = 60  # a line on a cut is whole in one of the two slices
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


class RapidOcr:
    caps = frozenset({"ocr"})

    def __init__(self, ctx: EngineContext, env: Mapping[str, str] | None = None) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version
        self._env = os.environ if env is None else env
        self._local = threading.local()
        self._pool: ThreadPoolExecutor | None = None
        self._pool_lock = threading.Lock()
        # Patchable in tests: bytes -> lines, run in a pool thread.
        self.recognise: Callable[[bytes], list[str]] = self._recognise

    @property
    def parallel(self) -> int:
        """Recognitions this engine runs at once (its pool's threads)."""
        return workers(self._env)

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        with self._pool_lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    async def health(self) -> Health:
        try:
            import rapidocr_onnxruntime  # noqa: F401
        except ImportError:
            return Health(False, "rapidocr_onnxruntime is not installed")
        return Health(True)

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

    def _recognise(self, data: bytes) -> list[str]:
        """The text lines in one image, top to bottom. Blocking: runs in the pool."""
        import cv2
        import numpy as np

        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("not a readable image")
        lines: list[str] = []
        for part in slices(image):
            result, _ = self._engine()(part)
            for text in rows(result or []):
                if text in lines[-4:]:  # the slice overlap can read a line twice
                    continue
                lines.append(text)
        return lines

    async def parse(self, raw: bytes, mime: str, url: str) -> EngineReply:
        start = time.monotonic()
        if not mime.startswith("image/"):
            return EngineReply("failed", None, url, mime, error="not an image")
        loop = asyncio.get_running_loop()
        try:
            lines = await loop.run_in_executor(self._get_pool(), self.recognise, raw)
        except Exception as exc:  # noqa: BLE001 - one unreadable image is that image's failure
            return EngineReply("failed", None, url, mime, error=type(exc).__name__)
        return EngineReply(
            "ok",
            200,
            url,
            "text/markdown",
            markdown="\n".join(lines),
            wall_s=time.monotonic() - start,
        )
