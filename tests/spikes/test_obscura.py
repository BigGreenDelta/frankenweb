"""The Obscura spike's offline parts: reducer, page checks, PNG reader, pin, test site.

Nothing here needs the Obscura binary, a browser or the network. The probe
itself runs by hand (spikes/obscura/RESULTS.md says how); the one test that
drives it is marked host.
"""

import gzip
import importlib.util
import json
import os
import re
import struct
import sys
import time
import tomllib
import urllib.request
import zlib
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPIKE = ROOT / "spikes" / "obscura"
FIXTURES = ROOT / "corpus" / "fixtures"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"obscura_spike_{name}", SPIKE / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


metrics = _load("metrics")
fixture_server = _load("fixture_server")
# report and fingerprint import their siblings by plain name, as when run as scripts.
sys.path.insert(0, str(SPIKE))
report = _load("report")
fingerprint = _load("fingerprint")


def _fixture(case: str) -> str:
    folder = FIXTURES / case
    gz = folder / "00.html.gz"
    raw = gzip.decompress(gz.read_bytes()) if gz.exists() else (folder / "00.html").read_bytes()
    return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------- reducer


def test_html_text_is_body_text_only() -> None:
    html = (
        "<html><head><title>Name</title><style>p{color:red}</style></head>"
        "<body><h1>Head</h1><p>one  two</p><script>var x = 'hidden';</script>"
        "<svg><text>icon label</text></svg>"
        "<p>three<br>four</p></body></html>"
    )
    assert metrics.html_text(html) == "Head\none two\nthree\nfour"
    assert metrics.page_title(html) == "Name"


def test_example_fixture_names_itself_only_in_the_title() -> None:
    html = _fixture("example-domain")
    assert metrics.page_title(html) == "Example Domain"
    assert metrics.missing(metrics.html_text(html), ["Example Domain"]) == ["Example Domain"]


def test_empty_app_shell_does_not_pass_must_contain() -> None:
    """The Thingiverse shell has the product name only in <title>: that is no pass."""
    html = _fixture("thingiverse-benchy")
    assert "3DBenchy" in metrics.page_title(html)
    assert metrics.missing(metrics.html_text(html), ["3DBenchy"]) == ["3DBenchy"]


# ---------------------------------------------------------------- page checks


def test_quote_count_tells_a_shell_from_a_filled_page() -> None:
    assert metrics.quote_count(_fixture("quotes-js")) == 0
    assert metrics.quote_count(_fixture("quotes-static")) == 10


@pytest.mark.parametrize(("case", "rows"), [("amazon-variants-1d", 2), ("amazon-variants-2d", 36)])
def test_amazon_variant_rows(case: str, rows: int) -> None:
    html = _fixture(case)
    assert metrics.amazon_variant_rows(html) == rows
    assert metrics.soft_block(html) is None


def test_amazon_variant_rows_zero_without_twister_data() -> None:
    assert metrics.amazon_variant_rows(_fixture("books-product")) == 0


def test_amazon_variant_rows_twister_map_spacing() -> None:
    html = '"dimensionValuesDisplayData":{"B000000001" : ["S"], "B000000002":["M"]}'
    assert metrics.amazon_variant_rows(html) == 2
    # A value that is not an ASIN key does not count.
    assert metrics.amazon_variant_rows('"dimensionValuesDisplayData":{"B000000001" ["S"]}') == 0


def test_amazon_variant_rows_data_asin_fallback() -> None:
    html = "".join(
        f'<li data-asin="{asin}" class="swatch" data-dp-url="/dp/{asin}">'
        for asin in ("B000000001", "B000000002", "B000000003", "B000000001")
    )
    html += '<div data-asin="B000000009">no dp url</div>'
    assert metrics.amazon_variant_rows(html) == 3


def test_soft_block() -> None:
    assert metrics.soft_block(_fixture("pmc-article-page")) == "pow-challenge"
    assert metrics.soft_block(_fixture("books-product")) is None
    # A page Cloudflare let through still carries its challenge-platform script.
    assert metrics.soft_block(_fixture("thingiverse-benchy")) is None
    assert metrics.soft_block("<title>Just a moment...</title>") == "cloudflare"
    assert metrics.soft_block("<p>Enter the characters you see below</p>") == "amazon-captcha"


# ---------------------------------------------------------------- PNG reader


def _png(width: int, height: int, red_cols: int, filt: int) -> bytes:
    """RGB PNG: the first red_cols columns red, the rest white, every row filtered with filt."""
    rows = []
    prev = bytes(width * 3)
    for _ in range(height):
        pix = b"".join(b"\xff\x00\x00" if x < red_cols else b"\xff\xff\xff" for x in range(width))
        enc = bytearray()
        for i, v in enumerate(pix):
            a = pix[i - 3] if i >= 3 else 0
            b = prev[i]
            c = prev[i - 3] if i >= 3 else 0
            pred = {0: 0, 1: a, 2: b, 3: (a + b) // 2, 4: metrics._paeth(a, b, c)}[filt]
            enc.append((v - pred) & 0xFF)
        rows.append(bytes([filt]) + bytes(enc))
        prev = pix

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize("filt", [0, 1, 2, 3, 4])
def test_png_info_every_filter(filt: int) -> None:
    w, h, red = metrics.png_info(_png(10, 4, 3, filt))
    assert (w, h) == (10, 4)
    assert red == pytest.approx(0.3)


def test_paeth_matches_the_png_spec() -> None:
    def spec(a: int, b: int, c: int) -> int:
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        if pa <= pb and pa <= pc:
            return a
        if pb <= pc:
            return b
        return c

    values = range(0, 256, 15)
    for a in values:
        for b in values:
            for c in values:
                assert metrics._paeth(a, b, c) == spec(a, b, c), (a, b, c)


def test_png_info_counts_only_red() -> None:
    """Yellow (high green) and magenta (high blue) are not red."""
    rows = b"".join(
        b"\x00" + px * 4
        for px in (b"\xff\x00\x00", b"\xff\xff\x00", b"\xff\x00\xff", b"\xc8\x10\x10")
    )

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )
    assert metrics.png_info(png) == (4, 4, 0.5)


def test_png_info_rejects_non_png() -> None:
    with pytest.raises(ValueError, match="not a PNG"):
        metrics.png_info(b"GIF89a")


# ---------------------------------------------------------------- pin and tables


def test_pin_is_exact() -> None:
    pin = tomllib.loads((SPIKE / "pin.toml").read_text())
    assert re.fullmatch(r"v\d+\.\d+\.\d+", pin["tag"])
    assert re.fullmatch(r"[0-9a-f]{40}", pin["tag_commit"])
    for asset in pin["asset"].values():
        assert re.fullmatch(r"[0-9a-f]{64}", asset["sha256"])
    results = (SPIKE / "RESULTS.md").read_text()
    assert pin["asset"]["stealth"]["sha256"] in results
    assert pin["tag_commit"] in results


def test_sums_entry() -> None:
    sums = "aa  one.tar.gz\nbb *two.tar.gz\n"
    assert metrics.sums_entry(sums, "two.tar.gz") == "bb"
    assert metrics.sums_entry(sums, "three.tar.gz") is None


def test_markdown_table_escapes_pipes() -> None:
    table = metrics.markdown_table(["a", "b"], [["x|y", "line\nbreak"]])
    assert table.splitlines() == ["| a | b |", "|---|---|", "| x\\|y | line break |"]


def test_committed_results_hold_numbers_only() -> None:
    """The committed JSON results carry no page content, cookies or local paths."""
    for path in (SPIKE / "results").glob("*.json"):
        text = path.read_text()
        assert "/home/" not in text and "/tmp/" not in text, path
        data = json.loads(text)
        if isinstance(data, list):
            rows = data
        elif "checks" in data:
            rows = data["checks"]
        elif all(isinstance(v, dict) for v in data.values()):  # one object per engine
            rows = list(data.values())
        else:  # a single result row
            rows = [data]
        for row in rows:
            assert not {"html", "text", "cookies", "body"} & set(row), path


# ---------------------------------------------------------------- loopback test site


def test_fixture_server_echo_and_cookies() -> None:
    server, base = fixture_server.start()
    try:
        req = urllib.request.Request(
            base + "/set-cookie", headers={"Cookie": "a=1; b=2", "X-T": "v"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            body = json.loads(resp.read())
            assert resp.headers["Set-Cookie"].startswith("srv_cookie=from-server")
        assert body["cookies"] == {"a": "1", "b": "2"}
        assert body["headers"]["x-t"] == "v"
        with urllib.request.urlopen(base + "/blank.png", timeout=5) as resp:  # noqa: S310
            assert resp.read().startswith(b"\x89PNG")
    finally:
        server.shutdown()


def test_fixture_server_api_is_slow() -> None:
    """The networkidle check means something only if the XHR answer is late."""
    server, base = fixture_server.start()
    try:
        t0 = time.monotonic()
        with urllib.request.urlopen(base + "/api/data", timeout=5) as resp:  # noqa: S310
            assert json.loads(resp.read()) == {"msg": "late text arrived"}
        assert time.monotonic() - t0 >= 1.0
    finally:
        server.shutdown()


# ---------------------------------------------------------------- report and redaction


def test_results_md_tables_come_from_the_json() -> None:
    """Every table in RESULTS.md is exactly what report.py builds from results/*.json."""
    md = (SPIKE / "RESULTS.md").read_text()
    assert report.fill(md) == md
    for build in report.SECTIONS.values():
        assert build() in md


def test_probe_table_statuses() -> None:
    table = report.probe_table()
    rows = {line.split(" | ")[0].strip("| "): line for line in table.splitlines()[2:]}
    assert len(rows) == len(
        json.loads((SPIKE / "results/probe-chromium.json").read_text())["checks"]
    )
    assert "| works | missing | missing |" in rows["`click a link beside an <img> (same parent)`"]


def test_fingerprint_redacts_host_values() -> None:
    host = {"hardwareConcurrency": 6, "timezone": "Asia/Tokyo", "languages": ["fr-FR"]}
    js = {"hardwareConcurrency": 6, "timezone": "Asia/Tokyo", "webdriver": True}
    assert fingerprint.redact("chromium", js, host) == {
        "hardwareConcurrency": fingerprint.REDACTED,
        "timezone": fingerprint.REDACTED,
        "webdriver": True,
    }
    profile = {"hardwareConcurrency": 16, "timezone": "Asia/Tokyo", "languages": ["en-US"]}
    assert fingerprint.redact("obscura-stealth", profile, host) == {
        "hardwareConcurrency": 16,
        "timezone": fingerprint.REDACTED,
        "languages": ["en-US"],
    }


def test_committed_fingerprint_has_no_host_values() -> None:
    fp = json.loads((SPIKE / "results/fingerprint.json").read_text())
    for key in fingerprint.HOST_FIELDS:
        assert fp["chromium"]["js"][key] == fingerprint.REDACTED, key


# ---------------------------------------------------------------- the real probe


@pytest.mark.host
def test_probe_against_obscura(tmp_path: Path) -> None:
    """Run the full probe against the binary named by OBSCURA_BIN."""
    import subprocess

    if not os.environ.get("OBSCURA_BIN"):
        pytest.skip("OBSCURA_BIN not set")
    out = tmp_path / "probe.json"
    subprocess.run(
        [sys.executable, str(SPIKE / "probe.py"), "--engine", "obscura"]
        + ["--workdir", str(tmp_path / "w"), "--out", str(out)],
        check=True,
        timeout=900,
    )
    checks = {c["check"]: c["status"] for c in json.loads(out.read_text())["checks"]}
    assert checks["goto, wait for load"] == "works"
    assert checks["route: fulfill XHR"] == "works"
