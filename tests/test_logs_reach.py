"""Every log record goes through the redactor, and no URL keeps more than its host
(review R4)."""

import asyncio
import http.server
import inspect
import io
import logging
import threading

import pytest
import uvicorn

from frankenweb import core, logs
from frankenweb.engines.base import EngineContext, FetchOpts

SECRET = "abcdef-secret-value"


@pytest.fixture
def out():
    """logs.setup() for one test, writing to a buffer; the loggers come back after."""
    root = logging.getLogger()
    saved_root = (list(root.handlers), root.level)
    saved = {}
    for name in (*logs.QUIET_LIBRARIES, "fakelib", "uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        saved[name] = (list(lg.handlers), list(lg.filters), lg.level, lg.propagate)
    buf = io.StringIO()
    handler = logs.setup(logging.INFO)
    handler.setStream(buf)
    yield buf
    root.handlers[:] = saved_root[0]
    root.setLevel(saved_root[1])
    for name, (handlers, filters, level, propagate) in saved.items():
        lg = logging.getLogger(name)
        lg.handlers[:], lg.filters[:] = handlers, filters
        lg.setLevel(level)
        lg.propagate = propagate
    logs.REDACTOR.clear()


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("GET https://a.example/p?token=x1#f done", "GET https://a.example done"),
        ("<GET http://127.0.0.1:8080/p?q=1>", "<GET http://127.0.0.1:8080>"),
        ("from https://u:pw@b.example/x", "from https://b.example"),
        ("op://vault/item/field", "op://vault"),
        ("no url here", "no url here"),
        ("'https://c.example/a b'", "'https://c.example b'"),
    ],
)
def test_urls_are_cut_to_the_host(text, want):
    assert logs.cut_urls(text) == want


def test_uvicorn_records_go_through_the_redactor(out):
    logs.REDACTOR.hold("s", [SECRET])
    # what serve() builds: log_config=None leaves our root handler in charge
    uvicorn.Config(lambda *a: None, log_level="warning", log_config=None).configure_logging()
    logging.getLogger("uvicorn.error").error("leak %s at https://x.example/p?q=1", SECRET)
    text = out.getvalue()
    assert SECRET not in text and "q=1" not in text
    assert '"logger": "uvicorn.error"' in text and "<secret>" in text


def test_setup_also_replaces_preexisting_uvicorn_handlers(out):
    """The control: uvicorn's own log_config puts handlers of its own in place."""
    uvicorn.Config(lambda *a: None, log_level="warning").configure_logging()
    assert logging.getLogger("uvicorn.error").handlers or not logging.getLogger("uvicorn").propagate
    logs.setup().setStream(out)
    logs.REDACTOR.hold("s", [SECRET])
    logging.getLogger("uvicorn.error").error(
        "failed %s https://x.example/p?q=%s&more=private", SECRET, SECRET
    )
    assert "failed <secret> https://x.example" in out.getvalue()
    assert "private" not in out.getvalue() and SECRET not in out.getvalue()


def test_serve_passes_log_config_none_to_both_servers():
    assert inspect.getsource(core.serve).count("log_config=None") == 2


def test_a_library_that_adds_its_own_handler_later_is_kept_quiet(out):
    logs.quiet("fakelib")

    def library_import() -> logging.Logger:  # what scrapling does when it is imported
        lg = logging.getLogger("fakelib")
        lg.setLevel(logging.INFO)
        if not lg.handlers:
            lg.addHandler(logging.StreamHandler(io.StringIO()))
        return lg

    lg = library_import()
    assert all(isinstance(h, logging.NullHandler) for h in lg.handlers)
    lg.info("Fetched (200) <GET https://x.example/p?token=SECRETQUERY>")
    lg.warning("odd answer from https://x.example/p?token=SECRETQUERY")
    text = out.getvalue()
    assert "Fetched" not in text and "SECRETQUERY" not in text
    assert '"logger": "fakelib"' in text and "https://x.example" in text


class Page(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return None

    def do_GET(self):
        body = b"<html><body><p>x</p></body></html>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_the_http_engine_logs_no_url(out, caplog):
    from frankenweb.engines.scrapling import HttpEngine

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    eng = HttpEngine(EngineContext("scrapling-http", "0.5.1", {}))

    async def go():
        await eng.start()
        url = f"http://127.0.0.1:{srv.server_address[1]}/p?token=SECRETQUERY123"
        r = await eng.fetch(url, FetchOpts())
        await eng.stop()
        return r

    try:
        r = asyncio.run(go())
    finally:
        srv.shutdown()
    assert r.status == "ok"  # control: the fetch ran
    scrapling = logging.getLogger("scrapling")
    assert all(isinstance(h, logging.NullHandler) for h in scrapling.handlers)
    assert "SECRETQUERY123" not in out.getvalue() + caplog.text


@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_url_apostrophe_does_not_expose_the_query(out, quote: str) -> None:
    url = "https://a.example/O'Brien?parameter=test_marker"
    logging.getLogger("uvicorn.error").warning("failed %s%s%s", quote, url, quote)
    assert "a.example" in out.getvalue()
    assert "test_marker" not in out.getvalue()
