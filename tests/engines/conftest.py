"""Fixtures for the engine recipe tests under engines/.

Document fixtures are built here, byte for byte the same on every run: no dates,
no author, no generator metadata. A small loopback HTTP server hands them out.
"""

import io
import socket
import threading
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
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


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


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


def make_pdf(lines: tuple[str, ...] = PDF_LINES) -> bytes:
    """A one-page PDF 1.4 with a text layer in Helvetica (WinAnsi)."""
    ops = ["BT", "/F1 16 Tf", "72 720 Td", "20 TL"]
    for line in lines:
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"({escaped}) Tj T*")
    ops.append("ET")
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


type Routes = dict[tuple[str, str], tuple[int, str, bytes]]
type Serve = Callable[[Routes], Served]


def serve(routes: Routes) -> tuple[ThreadingHTTPServer, Served]:
    """Serve (method, path) -> (status, content type, body) on a loopback port."""

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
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

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    return server, Served(f"http://127.0.0.1:{port}", port)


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
        }
    )


@pytest.fixture
def markers() -> dict[str, str]:
    """Words only the docx or only the PDF fixture holds."""
    return {"docx": "quillwort", "pdf": "bladderwrack"}


@pytest.fixture
def port() -> int:
    return free_port()


@pytest.fixture
def fl_dir() -> Path:
    return FIRECRAWL_LOCAL
