"""Fixtures for the engine recipe tests under engines/.

Document fixtures are built here, byte for byte the same on every run: no dates,
no author, no generator metadata. A small loopback HTTP server hands them out.
"""

import io
import socket
import threading
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FIRECRAWL_LOCAL = REPO / "engines" / "firecrawl-local"

DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# Distinct words the scrape result must contain.
DOCX_LINES = (
    "Frankenweb docx fixture",
    "The quick brown fox reads a local Word document.",
    "Marker word: quillwort.",
)
PDF_LINES = (
    "Frankenweb PDF fixture",
    "The quick brown fox reads a local PDF document.",
    "Marker word: bladderwrack.",
)


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, text.encode())
    return buf.getvalue()


def make_docx(lines: tuple[str, ...] = DOCX_LINES) -> bytes:
    """A minimal WordprocessingML package: one paragraph per line."""
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
    paragraphs = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in lines)
    return _zip(
        {
            "[Content_Types].xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" '
                'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Override PartName="/word/document.xml" ContentType="'
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
                '"/></Types>'
            ),
            "_rels/.rels": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{rel}" Target="word/document.xml"/>'
                "</Relationships>"
            ),
            "word/document.xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:document xmlns:w="{ns}"><w:body>{paragraphs}</w:body></w:document>'
            ),
        }
    )


def make_pdf(lines: tuple[str, ...] = PDF_LINES, *, image: bool = False, size: int = 16) -> bytes:
    """A one-page PDF 1.4 with a text layer in Helvetica (WinAnsi)."""
    ops = ["BT", f"/F1 {size} Tf", "72 720 Td", "20 TL"]
    for line in lines:
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"({escaped}) Tj T*")
    ops.append("ET")
    if image:
        # A large raster letter A. The text layer holds only a heading.
        ops.extend(
            [
                "q 400 0 0 500 100 100 cm",
                "BI /W 8 /H 7 /CS /G /BPC 1 /F /AHx ID",
                "c399997e007e7e> EI Q",
            ]
        )
    stream = "\n".join(ops).encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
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


@dataclass(frozen=True)
class Served:
    base: str
    port: int
    # Every request as "METHOD /path", in arrival order.
    hits: list[str] = field(default_factory=list)


type Routes = dict[tuple[str, str], tuple[int, str, bytes]]
type Serve = Callable[[Routes], Served]


def serve(routes: Routes) -> tuple[ThreadingHTTPServer, Served]:
    """Serve (method, path) -> (status, content type, body) on a loopback port."""

    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            hits.append(f"{self.command} {self.path}")
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            status, ctype, body = routes.get((self.command, self.path), (404, "text/plain", b""))
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        do_GET = _answer  # noqa: N815
        do_OPTIONS = _answer  # noqa: N815
        do_HEAD = _answer  # noqa: N815
        do_POST = _answer  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    return server, Served(f"http://127.0.0.1:{port}", port, hits)


@pytest.fixture
def serve_routes() -> Iterator[Serve]:
    """Start loopback servers for (method, path) routes; all stop at teardown."""
    servers: list[ThreadingHTTPServer] = []

    def start(routes: Routes) -> Served:
        server, served = serve(routes)
        servers.append(server)
        return served

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def documents(serve_routes: Serve) -> Served:
    """The docx and PDF fixtures at /doc/fixture.docx and /doc/fixture.pdf."""
    return serve_routes(
        {
            ("GET", "/doc/fixture.docx"): (200, DOCX_TYPE, make_docx()),
            ("GET", "/doc/fixture.pdf"): (200, "application/pdf", make_pdf()),
            ("GET", "/doc/scan.pdf"): (
                200,
                "application/pdf",
                make_pdf(("Document summary",), image=True),
            ),
        }
    )


@pytest.fixture
def forms(serve_routes: Serve) -> Served:
    forms = {
        "heading": make_pdf(("Signed form",)),
        "date": make_pdf(("Signed form", "Date: 1 May")),
        "small": make_pdf(("Signed form", "Date: 1 May"), size=10),
        "fields": make_pdf(("Name", "Address", "Signature")),
        "empty": make_pdf(()),
        "fragment": make_pdf(("Summary",)),
        "number": make_pdf(("Page 1 of 1",)),
        "raster": make_pdf((), image=True),
        "cut": make_pdf()[: len(make_pdf()) * 3 // 5],
    }
    return serve_routes(
        {("GET", f"/{key}.pdf"): (200, "application/pdf", body) for key, body in forms.items()}
    )


# A page Firecrawl Local treats as blocked (status 403 plus a bot-check heading).
# With the cloud hand-off on it re-sends such a page to Firecrawl cloud.
BLOCKED_PAGE = (
    b"<!doctype html><html><head><title>Just a moment</title></head><body>"
    b"<h2>Performing security verification</h2>"
    b"<p>This website uses a security service to protect against bots.</p>"
    b"</body></html>"
)
CLOUD_ANSWER = b'{"success":true,"data":{"markdown":"FROM-CLOUD","metadata":{"statusCode":200}}}'


@pytest.fixture
def blocked(serve_routes: Serve) -> Served:
    """A loopback site whose /blocked page answers 403 with a bot check."""
    return serve_routes({("GET", "/blocked"): (403, "text/html", BLOCKED_PAGE)})


@pytest.fixture
def cloud_stub(serve_routes: Serve) -> Served:
    """A stand-in for Firecrawl cloud. Any hit on it means the hand-off happened."""
    return serve_routes({("POST", "/v2/scrape"): (200, "application/json", CLOUD_ANSWER)})


@pytest.fixture
def markers() -> dict[str, str]:
    """Words only the docx or only the PDF fixture holds."""
    return {"docx": "quillwort", "pdf": "bladderwrack"}


@pytest.fixture
def port() -> Iterator[int]:
    """Reserve a port without listening, including during entrypoint refusal tests."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


@pytest.fixture
def fl_dir() -> Path:
    return FIRECRAWL_LOCAL
