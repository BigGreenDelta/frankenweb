"""Record offline fixtures for corpus cases whose fixture source is plain-http.

Usage (in the project environment: curl_cffi is a dev dependency):
    uv run corpus/record.py                   # every plain-http case without a fixture
    uv run corpus/record.py --force ID ...    # re-record the named cases
    uv run corpus/record.py --rescrub ID ...  # scrub stored fixtures again, offline

One plain GET per request, a few seconds apart, with a browser TLS fingerprint.
Only an allowlist of response headers is kept (never Set-Cookie). Every body
goes through scrub_body(): the requester's own public IP is replaced in the
raw bytes of any body, text bodies lose session ids and anti-CSRF and other
token values, and a case may name extra scrubbers (see SCRUBBERS). Scrubbing
fails closed: a body that still holds a token, a delivery area or a zipCode
after scrubbing, or a body a named scrubber cannot read, stops the recording
and nothing is written. Text bodies over GZIP_OVER bytes are stored
gzip-compressed. Live-only cases and router-json fixtures are not touched.
"""

import argparse
import datetime as dt
import gzip
import hashlib
import json
import re
import socket
import sys
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CORPUS = HERE / "corpus.toml"
FIXTURES = HERE / "fixtures"

KEEP_HEADERS = (
    "content-type",
    "content-length",
    "content-disposition",
    "location",
    "last-modified",
    "etag",
    "retry-after",
    "server",
    "cf-mitigated",
)
GZIP_OVER = 64 * 1024
PACE_S = 3.0
EXT = {
    "text/html": "html",
    "text/plain": "txt",
    "text/x-wiki": "wiki",
    "application/json": "json",
    "application/xml": "xml",
    "application/amazonui-streaming-json": "txt",
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
}

IP_MARK = "203.0.113.7"  # TEST-NET-3: stands in for the recorder's own address
SID_MARK = "000-0000000-0000000"  # stands in for an Amazon session id

TRACE_V4 = "https://1.1.1.1/cdn-cgi/trace"
TRACE_V6 = "https://[2606:4700:4700::1111]/cdn-cgi/trace"


class ScrubError(Exception):
    """A body could not be scrubbed, or still holds something that must go."""


# --- text detection -----------------------------------------------------------


def decode_text(body: bytes) -> str | None:
    """The body as text when it is UTF-8 without NUL bytes, else None (binary)."""
    if b"\x00" in body[:8192]:
        return None
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return None


# --- session ids and tokens (every text body) ---------------------------------

AMAZON_SID = re.compile(r"(?<!\d)\d{3}-\d{7}-\d{7}(?!\d)")
_KEY = r"[\w-]*(?:csrf|token|session-?id|bearer)[\w-]*"
# "key":"value", \"key\":\"value\" and &quot;key&quot;:&quot;value&quot;
_JSON_PAIRS = (
    re.compile(rf'(?i)("{_KEY}"\s*:\s*")((?:[^"\\]|\\.)*)(")'),
    re.compile(rf'(?i)(\\"{_KEY}\\"\s*:\s*\\")((?:(?!\\").)*)(\\")'),
    re.compile(rf"(?i)(&quot;{_KEY}&quot;\s*:\s*&quot;)((?:(?!&quot;).)*)(&quot;)"),
    re.compile(rf"(?i)('{_KEY}'\s*:\s*')([^']*)(')"),
)
# data-csrf="value", data-csrf-token='value'
_DATA_ATTR = re.compile(rf"""(?i)(\sdata-{_KEY}=)(["'])(.*?)\2""")
# ?token=value and &amp;csrf=value in URLs
_QUERY = re.compile(rf"""(?i)((?:[?&]|&amp;){_KEY}=)([^&"'\s\\<>#]*)""")
_TAG = re.compile(r"(?is)<(?:input|meta)\b[^>]*>")
_SECRET_TAG = re.compile(rf"""(?i)\s(?:name|id)=["']{_KEY}["']""")
_VALUE_ATTR = re.compile(r"""(?i)(\s(?:value|content)=)(["'])(.*?)\2""")
_LONG_ID = re.compile(r"""(?i)(\sid=)(["'])([A-Za-z0-9+/=_-]{24,})\2""")


def _blank_tag(match: re.Match[str]) -> str:
    tag = match.group(0)
    if not _SECRET_TAG.search(tag):
        return tag
    tag = _VALUE_ATTR.sub(r"\1\2\2", tag)
    return _LONG_ID.sub(r"\1\2\2", tag)


def scrub_tokens(text: str) -> str:
    """Blank session ids and the values of csrf, token, session-id and bearer keys."""
    text = AMAZON_SID.sub(SID_MARK, text)
    for pattern in _JSON_PAIRS:
        text = pattern.sub(r"\1\3", text)
    text = _DATA_ATTR.sub(r"\1\2\2", text)
    text = _QUERY.sub(r"\1", text)
    return _TAG.sub(_blank_tag, text)


def token_leftovers(text: str) -> list[str]:
    """What scrub_tokens() would still remove: empty when the text is clean."""
    found: list[str] = []
    if any(m.group(0) != SID_MARK for m in AMAZON_SID.finditer(text)):
        found.append("session id")
    for pattern in _JSON_PAIRS:
        if any(m.group(2) for m in pattern.finditer(text)):
            found.append(f"token value ({pattern.pattern[:12]}...)")
    if any(m.group(3) for m in _DATA_ATTR.finditer(text)):
        found.append("token data attribute")
    if any(m.group(2) for m in _QUERY.finditer(text)):
        found.append("token URL parameter")
    for tag in _TAG.finditer(text):
        if _SECRET_TAG.search(tag.group(0)) and (
            any(m.group(3) for m in _VALUE_ATTR.finditer(tag.group(0)))
            or _LONG_ID.search(tag.group(0))
        ):
            found.append("token input or meta tag")
            break
    return found


# --- Amazon delivery area -----------------------------------------------------

_DELIVER = re.compile(r"Deliver(?:ing)? to ([^<>\"&]+?)(?= \S Update location|[<\"&])")
_ZIP_VALUES = (
    re.compile(r'"zipCode"\s*:\s*"([^"]*)"'),
    re.compile(r"zipCode&quot;:&quot;((?:(?!&quot;).)*)&quot;"),
)


def _amazon_glow(text: str) -> str:
    """Blank the delivery area Amazon guesses from the requester's IP.

    A logged-out page says "Delivering to <town> <postcode district>" in a few
    places and repeats the district as a zipCode in its scripts.
    """
    for area in {m.group(1).strip() for m in _DELIVER.finditer(text)}:
        if area and area != "United Kingdom":
            text = text.replace(f"to {area}", "to United Kingdom")
    text = re.sub(r'(<span id="glow-ingress-line2"[^>]*>)[^<]*(</span>)', r"\1\2", text)
    text = re.sub(r'("zipCode"\s*:\s*")[^"]*(")', r"\1\2", text)
    return re.sub(r"(zipCode&quot;:&quot;)(?:(?!&quot;).)*(&quot;)", r"\1\2", text)


def glow_leftovers(text: str) -> list[str]:
    """Delivery areas or zipCodes left in an Amazon body: empty when clean."""
    found: list[str] = []
    areas = {m.group(1).strip() for m in _DELIVER.finditer(text)} - {"United Kingdom"}
    if areas:
        found.append(f"{len(areas)} delivery area(s) other than United Kingdom")
    if any(m.group(1) for p in _ZIP_VALUES for m in p.finditer(text)):
        found.append("a zipCode value")
    line2 = re.search(r'<span id="glow-ingress-line2"[^>]*>([^<]*)</span>', text)
    if line2 and line2.group(1).strip():
        found.append("glow-ingress-line2 text")
    return found


SCRUBBERS: dict[str, Callable[[str], str]] = {"amazon-glow-location": _amazon_glow}
CHECKS: dict[str, Callable[[str], list[str]]] = {"amazon-glow-location": glow_leftovers}


# --- one body -----------------------------------------------------------------


def scrub_body(body: bytes, ips: list[str], scrubs: list[str]) -> tuple[bytes, list[str]]:
    """(scrubbed body, scrubber names that changed it). Raises ScrubError."""
    done: list[str] = []
    for ip in ips:
        raw = ip.encode("ascii")
        if raw in body:
            body = body.replace(raw, IP_MARK.encode("ascii"))
            done.append("own-ip")
    text = decode_text(body)
    if text is None:
        if scrubs:
            raise ScrubError(f"body is not UTF-8 text, so {scrubs} cannot run on it")
        return body, sorted(set(done))
    new = scrub_tokens(text)
    if new != text:
        done.append("session-tokens")
    text = new
    for name in scrubs:
        new = SCRUBBERS[name](text)
        if new != text:
            done.append(name)
        text = new
    left = token_leftovers(text)
    for name in scrubs:
        left += CHECKS[name](text)
    if left:
        raise ScrubError("still in the body after scrubbing: " + "; ".join(left))
    return text.encode("utf-8"), sorted(set(done))


def store(out_dir: Path, stem: str, body: bytes) -> tuple[str, str]:
    """Write a body; (file name, storage). Text over GZIP_OVER is gzipped."""
    if decode_text(body) is not None and len(body) > GZIP_OVER:
        name = stem if stem.endswith(".gz") else stem + ".gz"
        (out_dir / name).write_bytes(gzip.compress(body, 9, mtime=0))
        return name, "gzip"
    name = stem.removesuffix(".gz")
    (out_dir / name).write_bytes(body)
    return name, "identity"


# --- own address --------------------------------------------------------------


def has_v6_route() -> bool:
    """Whether the host can route to the public IPv6 internet (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
            s.connect(("2606:4700:4700::1111", 53))
    except OSError:
        return False
    return True


def _trace(url: str) -> str:
    from curl_cffi import requests

    return requests.get(url, timeout=10).text


def own_ips(
    fetch: Callable[[str], str] = _trace, v6_route: Callable[[], bool] = has_v6_route
) -> list[str]:
    """The recorder's public addresses, held in memory only, never printed.

    Needs the IPv4 address, and the IPv6 one too when the host has a v6 route:
    a family that cannot be learned cannot be scrubbed, so nothing is recorded.
    """
    wanted = [("IPv4", TRACE_V4)] + ([("IPv6", TRACE_V6)] if v6_route() else [])
    found: list[str] = []
    for family, url in wanted:
        try:
            match = re.search(r"^ip=(\S+)$", fetch(url), re.M)
        except Exception as exc:  # noqa: BLE001 - any failure stops the recording
            raise ScrubError(f"cannot learn the public {family} address: {exc}") from exc
        if not match:
            raise ScrubError(f"cannot learn the public {family} address")
        found.append(match.group(1))
    return found


# --- cases --------------------------------------------------------------------


def ext_for(content_type: str) -> str:
    return EXT.get(content_type.split(";")[0].strip().lower(), "bin")


def load_manifest(case_id: str) -> dict[str, Any] | None:
    path = FIXTURES / case_id / "manifest.json"
    return json.loads(path.read_text()) if path.is_file() else None


def hand_added(case_id: str) -> list[dict[str, Any]]:
    """Exchanges a person added by hand (with a role): record.py cannot redo them."""
    manifest = load_manifest(case_id)
    return [e for e in (manifest or {}).get("exchanges", []) if "role" in e]


def record_case(case: dict[str, Any], ips: list[str]) -> dict[str, Any]:
    if hand_added(case["id"]):
        raise ScrubError(
            f"{case['id']} has hand-added exchanges that a re-record would drop; "
            "use --rescrub, or remove the folder and add them again by hand"
        )
    fixture = case["fixture"]
    urls: list[str] = fixture.get("requests") or [case["url"]]
    follow = fixture.get("follow_redirects", True)
    scrubs = [s["pattern"] for s in fixture.get("scrub", [])]
    from curl_cffi import requests

    fetched: list[tuple[str, Any, dict[str, str], bytes, list[str]]] = []
    for n, url in enumerate(urls):
        if n:
            time.sleep(PACE_S)
        resp = requests.get(url, impersonate="chrome", allow_redirects=follow, timeout=30)
        headers = {k: str(resp.headers.get(k)) for k in KEEP_HEADERS if resp.headers.get(k)}
        body, done = scrub_body(resp.content, ips, scrubs)
        fetched.append((url, resp, headers, body, done))
    out_dir = FIXTURES / case["id"]
    if out_dir.is_dir():
        for old in out_dir.iterdir():
            old.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)
    exchanges: list[dict[str, Any]] = []
    for n, (url, resp, headers, body, done) in enumerate(fetched):
        name, stored = store(out_dir, f"{n:02d}.{ext_for(headers.get('content-type', ''))}", body)
        exchange: dict[str, Any] = {
            "url": url,
            "status": resp.status_code,
            "final_url": str(resp.url),
            "headers": headers,
            "body": name,
            "stored": stored,
            "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
        }
        if done:
            exchange["scrubbed"] = done
        exchanges.append(exchange)
        print(f"  {resp.status_code} {len(body):>8} B {stored:<8} {url}")
    manifest = {
        "id": case["id"],
        "source": "plain-http",
        "recorded_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "recorder": "corpus/record.py",
        "exchanges": exchanges,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    return manifest


def rescrub_case(case: dict[str, Any], root: Path = FIXTURES) -> list[str]:
    """Scrub a stored fixture again with today's scrubbers, offline.

    Keeps every exchange, hand-added ones included. The own-IP step needs the
    network, so it is not repeated here: it ran when the body was recorded.
    Returns the names of the files that changed.
    """
    out_dir = root / case["id"]
    manifest = json.loads((out_dir / "manifest.json").read_text())
    scrubs = [s["pattern"] for s in case.get("fixture", {}).get("scrub", [])]
    changed: list[str] = []
    for ex in manifest["exchanges"]:
        raw = (out_dir / ex["body"]).read_bytes()
        old = gzip.decompress(raw) if ex["stored"] == "gzip" else raw
        body, done = scrub_body(old, [], scrubs)
        if body == old:
            continue
        (out_dir / ex["body"]).unlink()
        ex["body"], ex["stored"] = store(out_dir, ex["body"], body)
        ex["bytes"] = len(body)
        ex["sha256"] = hashlib.sha256(body).hexdigest()
        ex["scrubbed"] = sorted(set(ex.get("scrubbed", [])) | set(done))
        changed.append(ex["body"])
    if changed:
        (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    return changed


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument(
        "ids", nargs="*", help="case ids (default: every plain-http case without a fixture)"
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--force", action="store_true", help="re-record even if a fixture exists")
    mode.add_argument(
        "--rescrub", action="store_true", help="scrub stored fixtures again (no network)"
    )
    args = ap.parse_args()
    cases = tomllib.loads(CORPUS.read_text())["case"]
    if args.rescrub:
        for case in cases:
            if (FIXTURES / case["id"] / "manifest.json").is_file() and (
                not args.ids or case["id"] in args.ids
            ):
                changed = rescrub_case(case)
                print(f"{case['id']}: {', '.join(changed) if changed else 'clean'}")
        return 0
    todo = [
        c
        for c in cases
        if not c.get("live_only")
        and c.get("fixture", {}).get("source") == "plain-http"
        and (not args.ids or c["id"] in args.ids)
        and (args.force or not (FIXTURES / c["id"] / "manifest.json").exists())
    ]
    if not todo:
        print("nothing to record")
        return 0
    try:
        ips = own_ips()
        for n, case in enumerate(todo):
            if n:
                time.sleep(PACE_S)
            print(case["id"])
            record_case(case, ips)
    except ScrubError as exc:
        print(f"not recorded: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
