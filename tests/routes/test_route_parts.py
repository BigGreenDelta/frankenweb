"""The route helpers: HTML fragments, the OCR page rules, the RapidOCR engine, http cookies."""

import asyncio
from pathlib import Path

import pytest

from frankenweb.engines import rapidocr, scrapling
from frankenweb.engines.base import Cookies, EngineContext, EngineReply, ParseOpts, request_cookies
from frankenweb.engines.fakes import FakeDocParser
from frankenweb.routes import _html, aliexpress, ocr

# ---------------------------------------------------------------- HTML fragments


@pytest.mark.parametrize(
    ("html", "md"),
    [
        ("<h2>Head</h2><p>One <b>bold</b> and <i>it</i>.</p>", "## Head\n\nOne **bold** and *it*."),
        ("<p><b> </b>x <i></i>y</p>", "x y"),
        ("<p><b>a</b> <b>b</b></p>", "**a** **b**"),
        (
            '<p>See <a href="/thing:9">this</a> and <a href="javascript:x()">that</a>.</p>',
            "See [this](https://site.test/thing:9) and that.",
        ),
        ('<p><a href="/x"><img src="/i.png"></a>text</p>', "text"),
        ("<ul><li>a</li><li>b<ol><li>c</li></ol></li></ul>", "- a\n- b\n  1. c"),
        ("<blockquote><p>q</p></blockquote>", "> q"),
        ("<pre>a  b\n c</pre>", "```\na  b\n c\n```"),
        ("<p>a<br>b</p><script>bad()</script><style>.x{}</style>", "a\nb"),
        ("", ""),
    ],
)
def test_fragment_markdown(html, md):
    assert _html.to_markdown(html, "https://site.test") == md


def test_images_are_kept_only_when_asked():
    html = '<p><img src="//cdn.test/a.jpg"/><img alt="b" src="/b.jpg"><img src="data:x"></p>'
    assert _html.to_markdown(html, "https://site.test", images=True) == (
        "![](https://cdn.test/a.jpg)\n\n![b](https://site.test/b.jpg)"
    )
    assert _html.to_markdown(html, "https://site.test") == ""


def test_inline():
    assert _html.inline("<div><p>Hephestos\n 2</p></div>") == "Hephestos 2"


# ---------------------------------------------------------------- OCR page rules


def test_limits_from_env():
    assert ocr.Limits.from_env({}) == ocr.Limits()
    env = {
        "OCR_MAX_IMAGES": "3",
        "OCR_MAX_BYTES": "100",
        "OCR_BUDGET_S": "2.5",
        "OCR_DOWNLOADS": "0",
    }
    assert ocr.Limits.from_env(env) == ocr.Limits(3, 100, 2.5, 1)
    assert ocr.Limits.from_env({"OCR_BUDGET_S": "soon", "OCR_MAX_IMAGES": "-4"}) == ocr.Limits(
        max_images=0
    )


def test_clean():
    assert ocr.clean(["+", ".", "中", "ab", "Size 40"]) == ["ab", "Size 40"]


class Parser(FakeDocParser):
    def __init__(self, fail: set[str] | None = None, error: set[str] | None = None) -> None:
        super().__init__("ocr", markdown="Line one\n+\nLine two")
        self.fail, self.error = fail or set(), error or set()

    async def parse(
        self, raw: bytes, mime: str, url: str, opts: ParseOpts | None = None
    ) -> EngineReply:
        self.calls.append(url)
        self.seen.append((len(raw), mime))
        if url in self.error:
            raise RuntimeError("model broke")
        if url in self.fail:
            return EngineReply("failed", None, url, mime, error="not a readable image")
        return EngineReply("ok", 200, url, "text/markdown", markdown=f"{url} text\n+\nLine two")


def images(n: int) -> list[str]:
    return [f"https://img.test/{i}.jpg" for i in range(n)]


def test_images_go_to_the_parser_in_page_order_whatever_downloads_first():
    async def download(url: str) -> bytes:
        n = int(url.rsplit("/", 1)[1].split(".")[0])
        await asyncio.sleep(0.001 * (5 - n))  # the last image arrives first
        return b"\x89PNG" + bytes(n)

    parser = Parser()
    res = asyncio.run(ocr.read_images(images(5), download, parser, ocr.Limits(downloads=5)))
    assert parser.calls == images(5)
    assert list(res.texts) == images(5) and res.skipped == {}
    assert res.texts[images(5)[0]] == [f"{images(5)[0]} text", "Line two"]
    assert {mime for _, mime in parser.seen} == {"image/png"}


@pytest.mark.parametrize("raises", [False, True])
def test_failed_download_does_not_break_recognition_order(raises: bool) -> None:
    urls = images(3)

    async def download(url: str) -> bytes | None:
        if url == urls[0]:
            await asyncio.sleep(0.02)
        if url == urls[1]:
            if raises:
                raise OSError
            return None
        return b"image"

    parser = Parser()
    result = asyncio.run(ocr.read_images(urls, download, parser))
    assert parser.calls == [urls[0], urls[2]] and list(result.skipped) == [urls[1]]


def test_failures_cap_and_budget():
    urls = images(6)

    async def download(url: str) -> bytes | None:
        if url == urls[1]:
            return None
        if url == urls[2]:
            raise OSError("reset")
        return b"GIF89a"

    parser = Parser(fail={urls[3]}, error={urls[4]})
    res = asyncio.run(ocr.read_images(urls, download, parser, ocr.Limits(max_images=5)))
    assert res.skipped == {
        urls[1]: "download failed or image too large",
        urls[2]: "download failed: OSError",
        urls[3]: "OCR failed: not a readable image",
        urls[4]: "OCR failed: RuntimeError: model broke",
        urls[5]: "over the 5-image safety cap",
    }
    assert list(res.texts) == [urls[0]]


def test_images_past_the_deadline_are_the_tail_of_the_page():
    now = [0.0]

    def clock() -> float:
        return now[0]

    class Slow(Parser):
        async def parse(
            self, raw: bytes, mime: str, url: str, opts: ParseOpts | None = None
        ) -> EngineReply:
            now[0] += 6.0  # each recognition takes 6 s of the 15 s budget
            return await super().parse(raw, mime, url)

    async def download(url: str) -> bytes:
        return b"\xff\xd8jpeg"

    parser = Slow()
    res = asyncio.run(ocr.read_images(images(5), download, parser, ocr.Limits(budget_s=15), clock))
    assert len(res.texts) + len(res.skipped) == 5
    assert list(res.texts) == images(5)[: len(res.texts)] and res.texts
    assert all(why == "over the 15 s OCR time budget" for why in res.skipped.values())
    assert list(res.skipped) == images(5)[len(res.texts) :] and res.skipped


def test_a_download_past_the_budget_is_skipped():
    async def download(url: str) -> bytes:
        await asyncio.sleep(1)
        return b"x"

    res = asyncio.run(ocr.read_images(images(2), download, Parser(), ocr.Limits(budget_s=0.01)))
    assert res.texts == {} and set(res.skipped.values()) == {"over the 0.01 s OCR time budget"}


# ---------------------------------------------------------------- RapidOCR engine


def test_worker_and_thread_counts():
    assert (
        rapidocr.workers({}, 32) == 4
        and rapidocr.workers({}, 4) == 1
        and rapidocr.workers({}, 1) == 1
    )
    assert rapidocr.workers({"OCR_WORKERS": "6"}, 32) == 6
    assert rapidocr.workers({"OCR_WORKERS": "many"}, 8) == 2
    assert rapidocr.threads_per_worker({}, 32) == 4
    assert rapidocr.threads_per_worker({"OCR_THREADS": "99"}, 8) == 8
    assert rapidocr.threads_per_worker({}, 2) == 1


def box(x: float, y: float, w: float = 50, h: float = 20) -> list[list[float]]:
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


def test_rows_join_side_by_side_boxes_and_drop_noise():
    result = [
        [box(200, 102), "40 cm", 0.9],
        [box(0, 100), "Length", 0.95],
        [box(0, 10), "Size chart", 0.99],
        [box(0, 200), "blurry", 0.3],
        [box(0, 300), "+", 0.99],
    ]
    assert rapidocr.rows(result) == ["Size chart", "Length 40 cm"]


def test_slices_cover_a_tall_image():
    np = pytest.importorskip("numpy")
    tall = np.zeros((4000, 3200, 3), np.uint8)
    parts = rapidocr.slices(tall)
    assert all(p.shape[1] == rapidocr.MAX_SIDE for p in parts)
    assert parts[0].shape[0] == rapidocr.MAX_SIDE and len(parts) == 2
    assert sum(p.shape[0] for p in parts) - rapidocr.OVERLAP * (len(parts) - 1) == 2000
    assert len(rapidocr.slices(np.zeros((10, 10, 3), np.uint8))) == 1


def engine(**env: str) -> rapidocr.RapidOcr:
    return rapidocr.RapidOcr(EngineContext("rapidocr", "1.4.4"), env=env)


def test_failed_ocr_import_cannot_shadow_typing_in_spawned_converters(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins
    import sys
    from importlib.machinery import PathFinder

    # A failed native OpenCV import can leave its package directory first on
    # sys.path. A new parser would then import cv2/typing as the standard library.
    path = list(sys.path)
    monkeypatch.setattr(sys, "path", path.copy())
    (tmp_path / "typing.py").touch()
    original = builtins.__import__
    attempts = []

    def load(name, *args, **kwargs):
        if name == "rapidocr_onnxruntime":
            attempts.append(name)
            sys.path.insert(0, str(tmp_path))
            raise ImportError("missing native dependency")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", load)
    e = engine()
    asyncio.run(e.start())
    assert not asyncio.run(e.health()).ok
    result = asyncio.run(e.parse(b"image", "image/png", "https://img.test/"))
    assert result.status == "failed" and len(attempts) == 1
    assert sys.path == path
    spec = PathFinder.find_spec("typing")
    assert spec and spec.origin == sys.modules["typing"].__file__


def test_parse_runs_in_the_pool_and_reports_exception_details():
    e = engine(OCR_WORKERS="2")
    seen: list[bytes] = []

    def recognise(data: bytes, deadline: float | None) -> list[str]:
        seen.append(data)
        if data == b"bad":
            raise ValueError("invalid image bytes")
        return ["Line one", "Line two"]

    e.recognise = recognise

    async def go():
        ok = await e.parse(b"img", "image/png", "https://img.test/a")
        bad = await e.parse(b"bad", "image/jpeg", "https://img.test/b")
        text = await e.parse(b"x", "text/html", "https://img.test/c")
        await e.stop()
        return ok, bad, text

    ok, bad, text = asyncio.run(go())
    assert (ok.status, ok.markdown) == ("ok", "Line one\nLine two")
    assert (bad.status, bad.error) == ("failed", "ValueError: invalid image bytes")
    assert (text.status, text.error) == ("failed", "not an image")
    assert seen == [b"img", b"bad"]


@pytest.mark.parametrize("image_format", ["PNG", "AVIF"])
def test_real_recognition_on_a_drawn_image(image_format: str):
    from io import BytesIO

    import cv2
    import numpy as np
    from PIL import Image

    image = np.full((120, 900, 3), 255, np.uint8)
    cv2.putText(image, "Size chart 40 cm", (20, 80), cv2.FONT_HERSHEY_SIMPLEX, 2, (0, 0, 0), 4)
    # AliExpress negotiates RGB AVIF even for URLs ending in .jpg.
    encoded = BytesIO()
    Image.fromarray(image).save(encoded, format=image_format)
    e = engine(OCR_WORKERS="1", OCR_THREADS="2")
    capture = Path(__file__).with_name("fixtures") / "aliexpress" / "description-ocr.html"
    url = aliexpress.description_images(capture.read_text())[0]

    async def download(_: str) -> bytes:
        return encoded.getvalue()

    async def go():
        try:
            return await ocr.read_images([url], download, e), await e.health()
        finally:
            await e.stop()

    result, health = asyncio.run(go())
    assert health.ok and not result.skipped, result.skipped
    text = "\n".join(result.texts[url])
    assert "40" in text and "chart" in text.lower()
    bad = asyncio.run(engine().parse(b"not an image", "image/png", "https://img.test/b"))
    assert (bad.status, bad.error) == ("failed", "ValueError: not a readable image")


# ---------------------------------------------------------------- http cookies


def cookie_values(url: str, cookies: Cookies | None) -> dict[str, str]:
    return {c["name"]: c["value"] for c in request_cookies(url, cookies)}


def test_cookies_for_sends_only_the_hosts_cookies():
    jar = [
        {"name": "a", "value": "1", "domain": ".amazon.co.uk"},
        {"name": "b", "value": "2", "domain": "www.amazon.co.uk"},
        {"name": "c", "value": "3", "domain": "amazon.com"},
        {"name": "d", "value": "4", "domain": "evilamazon.co.uk"},
        {"name": "", "value": "5", "domain": "amazon.co.uk"},
        {"name": "e", "value": "6"},
    ]
    assert cookie_values("https://www.amazon.co.uk/dp/X", jar) == {"a": "1", "b": "2"}
    assert cookie_values("https://amazon.co.uk/", jar) == {"a": "1"}
    assert cookie_values("https://evilamazon.co.uk/", jar) == {"d": "4"}
    assert cookie_values("https://x.test/", None) == {}


def test_request_cookies_respect_path_secure_expiry_and_host_only() -> None:
    cookie = {"name": "a", "value": "1", "domain": "shop.test", "path": "/dp", "secure": True}
    link = "https://shop.test/dp/abc"
    assert cookie_values(link, [dict(cookie, expires=-1)]) == {"a": "1"}
    assert cookie_values(link, [dict(cookie, expires=1)]) == {}
    for other in ("https://shop.test/dp2", "http://shop.test/dp", "https://www.shop.test/dp"):
        assert cookie_values(other, [cookie]) == {}


def test_a_parallel_parser_gets_that_many_images_at_once():
    now = [0.0]
    running = [0, 0]  # now, most at once

    class Two(Parser):
        parallel = 2

        async def parse(
            self, raw: bytes, mime: str, url: str, opts: ParseOpts | None = None
        ) -> EngineReply:
            running[0] += 1
            running[1] = max(running)
            await asyncio.sleep(0.01)
            now[0] += 5.0
            running[0] -= 1
            return await super().parse(raw, mime, url)

    async def download(url: str) -> bytes:
        return b"x"

    res = asyncio.run(
        ocr.read_images(images(8), download, Two(), ocr.Limits(budget_s=12), lambda: now[0])
    )
    assert running[1] == 2
    # two start at 0 s, two at 10 s; the rest find the 12 s budget gone
    assert list(res.texts) == images(8)[:4] and list(res.skipped) == images(8)[4:]


def test_rapidocr_says_how_many_it_runs_at_once():
    assert engine(OCR_WORKERS="3").parallel == 3


# ---------------------------------------------------------------- hostile input (H2)


@pytest.mark.parametrize(
    "hostile",
    [
        "<img " * 40_000,
        "<p>x" * 50_000,
        "<b>x" * 25_000 + "</b>" * 25_000,
        "[](" * 70_000,
        '<a href="/x">' * 16_000,
        "![" * 100_000,
        "<i></i>" * 30_000,
    ],
)
def test_fragment_parsing_is_linear_on_hostile_200kb(hostile: str) -> None:
    import time

    from frankenweb.routes import aliexpress, reddit

    # All four calls are synchronous. Measure their CPU cost so time spent
    # waiting for a turn on a busy CI runner does not count against the budget.
    wall_start = time.perf_counter()
    cpu_start = time.thread_time()
    _html.to_markdown(hostile, "https://site.test", images=True)
    after_markdown = time.thread_time()
    aliexpress.description_images(hostile)
    after_images = time.thread_time()
    aliexpress.description_markdown(hostile, {"https://x": ["a"]}, {})
    after_description = time.thread_time()
    thread_page = (
        '<shreddit-post id="t3_abc123" post-title="t"></shreddit-post>'
        f'<div id="t3_abc123-post-rtjson-content">{hostile}</div>'
    )
    reddit.parse_thread_page(thread_page, "abc123", comment_limit=200, max_depth=6)
    cpu_end = time.thread_time()
    elapsed = time.perf_counter() - wall_start
    cpu = cpu_end - cpu_start
    # Coarse regression limit with room for slower runners.
    assert cpu < 20.0, (
        f"total CPU={cpu:.3f}s elapsed={elapsed:.3f}s "
        f"to_markdown CPU={after_markdown - cpu_start:.3f}s "
        f"description_images CPU={after_images - after_markdown:.3f}s "
        f"description_markdown CPU={after_description - after_images:.3f}s "
        f"parse_thread_page CPU={cpu_end - after_description:.3f}s"
    )


def test_image_sources_and_the_after_image_hook():
    html = (
        '<p>a<img src="//cdn.test/1.jpg" alt="x"><img src="/2.png"><img src="//cdn.test/1.jpg"></p>'
    )
    assert _html.image_sources(html, "https://site.test") == [
        "https://cdn.test/1.jpg",
        "https://site.test/2.png",
    ]
    md = _html.to_markdown(html, images=True, after_image=lambda u: f"> read {u[-5:]}\n\n")
    assert md == (
        "a\n\n![x](https://cdn.test/1.jpg)\n\n> read 1.jpg\n\n![](/2.png)\n\n> read 2.png"
        "\n\n![](https://cdn.test/1.jpg)\n\n> read 1.jpg"
    )


@pytest.mark.parametrize(
    ("width", "height", "reason"),
    [(20_000, 20_000, "pixel cap"), (10, 64_000, "slice cap"), (1, 1, "OCR time budget")],
)
def test_ocr_limits_before_decode(width: int, height: int, reason: str) -> None:
    header = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + width.to_bytes(4, "big") + height.to_bytes(4, "big")
    with pytest.raises(rapidocr.ImageLimitError, match=reason):
        engine()._recognise(header, 0)


def test_ocr_stops_between_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    _, png = cv2.imencode(".png", np.zeros((3200, 10, 3), np.uint8))
    now = [0]
    e = engine()

    def read(part: object) -> tuple[list, None]:
        now[0] += 1
        return [], None

    monkeypatch.setattr(e, "_engine", lambda: read)
    monkeypatch.setattr(rapidocr.time, "monotonic", lambda: now[0])
    with pytest.raises(rapidocr.ImageLimitError, match="OCR time budget"):
        e._recognise(png.tobytes(), 1)
    assert now == [1]


def test_deep_nesting_does_not_multiply_output_size() -> None:
    from frankenweb.routes import aliexpress

    html = "<blockquote><ul>" * 1000 + "<li>x<br>" * 1000
    assert len(_html.to_markdown(html)) < 100_000
    image = "https://x.alicdn.com/image"
    md = aliexpress.description_markdown(
        f'<img src="{image}">' * 1000, {image: ["banner text"]}, {}
    )
    assert md.count("banner text") == 1


@pytest.mark.parametrize("fail", [False, True])
def test_real_scrapling_never_logs_seller_queries(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fail: bool
) -> None:
    import logging
    import secrets

    from curl_cffi.requests import AsyncSession, Response
    from curl_cffi.requests.exceptions import RequestException
    from scrapling.core.utils import log

    from frankenweb.engines.base import FetchOpts

    marker = secrets.token_hex(16)
    url = "https://cdn.alicdn.com/desc.htm?token=" + marker
    before = log.name

    async def transport(self: object, method: str, **kwargs: object) -> Response:
        if fail:
            raise RequestException(url)
        response = Response()
        response.status_code = 200
        response.url = url
        response.content = b"<p>item</p>"
        return response

    monkeypatch.setattr(AsyncSession, "request", transport)
    http = scrapling.HttpEngine(EngineContext("http", "0.5.1"))

    async def fetch() -> EngineReply:
        reply = await http.fetch(url, FetchOpts(follow_redirects=False, want=frozenset({"raw"})))
        assert log.name == before
        return reply

    with caplog.at_level(logging.DEBUG, logger="scrapling"):
        reply = asyncio.run(fetch())
    assert reply.status == ("failed" if fail else "ok")
    assert marker not in caplog.text and marker not in reply.error


def test_raw_download_stops_on_excess_decoded_bytes() -> None:
    import gzip
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from typing import Any

    from frankenweb.engines.base import FetchOpts

    payload = b"image" * 10_000

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            self.wfile.write(gzip.compress(payload))

    async def fetch(limit: int) -> EngineReply:
        opts = FetchOpts(max_bytes=limit, follow_redirects=False, want=frozenset({"raw"}))
        return await http.fetch(url, opts)

    http = scrapling.HttpEngine(EngineContext("http", "0.5.1"))
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/asset"
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        try:
            ok = asyncio.run(fetch(len(payload)))
            large = asyncio.run(fetch(len(payload) - 1))
        finally:
            server.shutdown()
    assert ok.status == "ok" and ok.raw == payload
    assert large.status == "too_large" and not large.raw
