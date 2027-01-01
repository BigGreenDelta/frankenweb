"""Bounded, capture-local inventory and one-item reads."""

import csv
import io
import json
import re
import secrets
import shlex
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from urllib.parse import SplitResult, unquote, urlsplit

from lxml import etree
from lxml.html import HTMLParser, fromstring, tostring

from .engines.base import Captured
from .envelope.blocks import generic_blocks
from .envelope.types import AvailablePayloads, PayloadDownload, PayloadItem, Table
from .envelope.urls import resolve

MAX_BODY = 65_536
MAX_SCAN = 256
MAX_ITEMS = 5
MAX_LIST_BYTES = 1024
MAX_RESULTS = 128
MAX_AGE = 300
MAX_DOWNLOAD_BYTES = 100_000_000
MAX_RETAINED_BYTES = 2 * MAX_DOWNLOAD_BYTES
DOWNLOAD_AGE = 600
DOWNLOAD_PATH = "/v0/download"
_PERSONAL_IDENTIFIER = r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|\b[0-9]{3}-[0-9]{2}-[0-9]{4}\b"
_PRIVATE = re.compile(
    r"\b(?:authorization|bearer|cookie|credential|password|secret|token|signature|"
    r"private|personal|customer|account|e-?mail|phone|address|login|session|"
    r"ssn|passport|postcode|birth|first.name|last.name|api.key|access.key)\b|"
    + _PERSONAL_IDENTIFIER,
    re.I,
)
_PRIVATE_PATH = re.compile(r"(?:^|/)private(?:/|$)|" + _PERSONAL_IDENTIFIER, re.I)
_DECORATIVE = re.compile(
    r"\b(?:pixel|tracker|tracking|analytics|beacon|favicon|sprite)\b|"
    r"\.(?:m?js|css|woff2?|ttf|ico)(?:$|/)",
    re.I,
)
_MIME = re.compile(r"[a-z0-9][a-z0-9.+-]{0,31}/[a-z0-9][a-z0-9.+-]{0,47}")
_PATH = re.compile(r"/[a-zA-Z0-9._~:/-]{0,383}")
_STRUCTURED = {"application/json", "application/xml", "text/xml", "text/html", "text/csv"}
_ATTACHMENT_SUFFIXES = frozenset(
    "7z 3mf aac avi bin bmp bz2 csv doc docx epub flac gif glb gltf gz jpeg jpg json "
    "m4a mkv mov mp3 mp4 obj ods odt ogg parquet pdf ply png ppt pptx rar stl svg "
    "tar tiff tsv wav webm webp xls xlsx xz zip geojson".split()
)
# A closing bracket normally ends the match, except inside a login before @.
_LINK_URL = re.compile(
    r"(?:https?://|(?<![\w/])//)(?:[^\s/?#@<>\x22\x27)\\\x60]*@)?"
    r"[^\s<>\x22\x27)\]\\\x60]+|(?<![\w/])/[^\s<>\x22\x27)\]\\\x60]+",
    re.I,
)
_AUTHORITY = re.compile(r"((?:https?:)?//)([^/?#]*)", re.I)
_SIGNING_KEY = re.compile(
    r"^(?:key$|x-(?:amz|goog)-.+)|"
    r"(?:^|[-_])(?:sig|signature|token|auth|credential|password|secret|jwt|hmac|hash|"
    r"api[-_]?key|access[-_]?key|key-pair-id)(?:$|[-_])",
    re.I,
)
_PARAMETER_BOUNDARY = re.compile(r"\.|(?<=[a-z])(?=[A-Z])")
_OPAQUE_ATTACHMENT_DIRECTORY = re.compile(r"[0-9a-f]{64}", re.I)


def cache_directives(value: str) -> set[str]:
    return {item.strip().partition("=")[0].lower() for item in value.split(",")}


def public_cache_control(value: str) -> bool:
    directives = cache_directives(value)
    return "public" in directives and not directives & {"private", "no-store", "no-cache"}


def public_variation(value: str) -> bool:
    return all(part.strip().lower() in {"", "accept-encoding"} for part in value.split(","))


def media_type(value: str) -> str:
    media = value.partition(";")[0].strip().lower()
    return media if _MIME.fullmatch(media) else ""


def download_origin(url: str, forwarded_proto: str = "") -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]{1,5})?", parts.netloc):
        return ""
    scheme = forwarded_proto if forwarded_proto in ("http", "https") else parts.scheme
    return f"{scheme}://{parts.netloc}" if scheme in ("http", "https") else ""


def text_media(media: str) -> bool:
    return media in _STRUCTURED or media == "text/plain" or media.endswith(("+json", "+xml"))


def safe_url(base: str, raw: str) -> str:
    """Payload links have a conservative same-origin, unsigned public URL policy."""
    if not raw or raw.startswith("#") or len(raw) > 512:
        return ""
    try:
        url = resolve(base, raw)
        parts, parent = urlsplit(url), urlsplit(base)
        same_origin = (parts.scheme, parts.netloc) == (parent.scheme, parent.netloc)
        if (
            same_origin
            and parts.scheme in {"https", "http"}
            and parts.hostname
            and parts.port is None
            and not (parts.username or parts.password or parts.query or parts.fragment)
            and not (parent.query or parent.fragment)
            and _PATH.fullmatch(parts.path)
            and not _PRIVATE.search(parts.path.replace("_", "-"))
            and not _DECORATIVE.search(parts.path)
            and not re.search(r"[a-zA-Z0-9_-]{32,}", parts.path)
        ):
            return url
    except ValueError:
        pass
    return ""


def safe_text(body: bytes) -> str:
    if not body or len(body) > MAX_BODY:
        return ""
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ""
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text) or _PRIVATE.search(text.replace("_", " ")):
        return ""
    if re.search(r"https?://[^\s\"'<>]+[?@]", text, re.I):
        return ""
    return text


def public_observations(base: str, captures: list[Captured]) -> tuple[Captured, ...]:
    observed = []
    for capture in captures[:MAX_SCAN]:
        if (
            not capture.public
            or capture.status != 200
            or capture.url == base
            or not safe_url(base, capture.url)
        ):
            continue
        media = media_type(capture.content_type)
        if not media:
            continue
        if text_media(media):
            if capture.body and not safe_text(capture.body):
                continue
        elif capture.body:
            capture = replace(capture, body=b"", size=capture.size or len(capture.body))
        observed.append(capture)
    return tuple(observed)


def _attachment_path(path: str) -> bool:
    name = unquote(path).rsplit("/", 1)[-1].lower()
    stem, _, suffix = name.rpartition(".")
    return bool(stem) and suffix in _ATTACHMENT_SUFFIXES


def attachment_name(url: str) -> bool:
    return _attachment_path(urlsplit(url).path)


def _public_path(path: str) -> str:
    # Opaque download directories can contain a capability. Public asset
    # filenames may contain content hashes, so restrict this to directories.
    if not _attachment_path(path):
        return path
    directory, slash, name = path.rpartition("/")
    return (
        "/".join(
            "~redacted~" if _OPAQUE_ATTACHMENT_DIRECTORY.fullmatch(unquote(part)) else part
            for part in directory.split("/")
        )
        + slash
        + name
    )


def _signing_parameter(pair: str) -> bool:
    name = unquote(pair.partition("=")[0])
    # Keep existing case-insensitive matches when a name uses mixed casing.
    return bool(
        _SIGNING_KEY.search(name) or _SIGNING_KEY.search(_PARAMETER_BOUNDARY.sub("-", name))
    )


def _private_link(parts: SplitResult) -> bool:
    return bool(
        "@" in parts.netloc or any(_signing_parameter(pair) for pair in parts.query.split("&"))
    )


def public_location(url: str) -> str:
    """Keep the request or redirect location while removing credentials."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    path = _public_path(parts.path)
    if path == parts.path and not _private_link(parts):
        return url
    query = "&".join(
        pair.partition("=")[0] + "=" if _signing_parameter(pair) else pair
        for pair in parts.query.split("&")
    )
    return parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], path=path, query=query).geturl()


def _login(authority: str, following: str) -> bool:
    """Tell //user:pass@host from XPath (//h1[@class]) and comments (//@name)."""
    user, at, host = authority.partition("@")
    if not at or not user:
        return False
    if following in {"/", "?", "#"}:
        return True
    if user.endswith("(") and ":" not in user and following == ")" and "." not in host:
        return False
    if user.rfind("[") > user.rfind("]"):
        # The match stops before a closing bracket or a quoted attribute value.
        return not (
            following == "]"
            or "=" in host
            or host.endswith(",")
            or (user.endswith(("[", "(")) and "." not in host)
        )
    return True


def strip_private_links(text: str, base: str, private_targets: frozenset[str]) -> str:
    def replace_link(match: re.Match[str]) -> str:
        raw = match[0]
        url = raw.rstrip("*")
        if match.start() and text[match.start() - 1] == "_":
            url = url.rstrip("_")
        suffix = raw[len(url) :]
        if found := _AUTHORITY.match(url):
            prefix, name = found.groups()
            end = match.start() + found.end()
            following = text[end : end + 1]
            if _login(name, following) or (prefix != "//" and "@" in name):
                return suffix
            # Not a login: quote what urlsplit rejects or would read as one.
            name = name.replace("[", "%5B").replace("]", "%5D").replace("@", "%40")
            url = prefix + name + url[found.end() :]
        try:
            parts = urlsplit(url)
            if (
                resolve(base, url) in private_targets
                or _private_link(parts)
                or _public_path(parts.path) != parts.path
                or (_attachment_path(parts.path) and _PRIVATE_PATH.search(unquote(parts.path)))
            ):
                return suffix
        except ValueError:
            return suffix
        return raw

    return _LINK_URL.sub(replace_link, text)


def _exclude_attachment(url: str) -> tuple[bool, bool]:
    """Return the list exclusion and whether the body also needs redaction."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return True, True
    path = unquote(parts.path)
    # An explicitly marked download with an opaque path can carry private query data.
    private = bool(
        _private_link(parts)
        or _public_path(parts.path) != parts.path
        or _PRIVATE_PATH.search(path)
        or (parts.query and not attachment_name(url))
    )
    excluded = bool(
        private
        or parts.query
        or _PRIVATE.search(path.replace("_", "-"))
        or re.search(r"[a-zA-Z0-9_-]{32,}", path)
    )
    return excluded, private


@dataclass(frozen=True)
class LoadedFile:
    body: bytes = field(repr=False)
    authorized: Callable[[], bool] = field(repr=False)


class DownloadBlocked(Exception):
    """A fixed, user-facing reason supplied by the route."""


@dataclass(frozen=True)
class Candidate:
    item: PayloadItem
    url: str = field(repr=False)
    body: bytes = field(default=b"", repr=False)
    binary: bool = False
    load: Callable[[], Awaitable[LoadedFile]] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Discovery:
    candidates: tuple[Candidate, ...] = ()
    omitted: int = 0
    scan_limited: bool = False
    targets: frozenset[str] = frozenset()
    private_targets: frozenset[str] = field(default=frozenset(), repr=False)


def discover(
    html: str,
    base: str,
    observed: tuple[Captured, ...],
    *,
    capture_limited: bool = False,
    named_links: tuple[str, ...] = (),
    inventory: bool = True,
) -> Discovery:
    resources: dict[str, Candidate] = {}
    bodies: set[bytes] = set()
    targets: set[str] = set()
    private: set[str] = set()
    for capture in observed:
        media = media_type(capture.content_type)
        if not media or media.startswith(("font/", "text/css")) or "javascript" in media:
            continue
        text_like = text_media(media)
        body = capture.body if text_like else b""
        if capture.url in targets or (body and body in bodies):
            targets.add(capture.url)
            continue
        targets.add(capture.url)
        if body:
            bodies.add(body)
        name = capture.url.rsplit("/", 1)[-1]
        availability = "observed" if body else "metadata_only"
        size = capture.size if capture.size is not None else len(capture.body) or None
        resources[capture.url] = Candidate(
            PayloadItem("", name[:56], availability, media, size), capture.url, body
        )

    observed_targets = frozenset(targets)

    def add(raw: str, visible: bool) -> None:
        url = resolve(base, raw)
        if not url.startswith(("https://", "http://")) or url == base:
            return
        excluded, redact = _exclude_attachment(url)
        if excluded:
            if redact:
                private.add(url)
            else:
                targets.add(url)
            return
        targets.add(url)
        if (
            visible
            and inventory
            and url not in resources
            and url not in observed_targets
            and safe_url(base, raw)
        ):
            resources[url] = Candidate(
                PayloadItem("", url.rsplit("/", 1)[-1][:56] or "Attachment", "linked", ""), url
            )

    for raw in named_links:
        add(raw, True)
    try:
        tree = fromstring(html, parser=HTMLParser(no_network=True))
    except etree.ParserError, ValueError:
        tree = None
    scan_limited = capture_limited or len(named_links) > MAX_SCAN
    if tree is not None:
        nodes = tree.iter("a", "audio", "video", "source", "embed", "object", "iframe")
        for index, node in enumerate(nodes):
            if index == MAX_SCAN:
                scan_limited = True
            raw = node.get("href") or node.get("src") or node.get("data") or ""
            if (
                node.tag == "a"
                and "download" not in node.attrib
                and "enclosure" not in node.get("rel", "").split()
                and not attachment_name(resolve(base, raw))
            ):
                continue
            visible = index < MAX_SCAN and not any(
                parent.tag in {"nav", "aside", "footer", "template", "form"}
                or "hidden" in parent.attrib
                or parent.get("aria-hidden") == "true"
                for parent in (node, *node.iterancestors())
            )
            add(raw, visible)

    ranked = sorted(
        resources.values(),
        key=lambda c: ("observed", "metadata_only", "linked").index(c.item.availability),
    )
    chosen: list[Candidate] = []
    sample: list[PayloadItem] = []
    # Placeholder IDs have the exact encoded lengths of the eventual capabilities.
    for candidate in ranked[:MAX_ITEMS]:
        proposed = [*sample, replace(candidate.item, id="0" * 16)]
        manifest = AvailablePayloads("0" * 24, proposed, len(ranked) - len(proposed), scan_limited)
        if len(json.dumps(asdict(manifest)).encode()) > MAX_LIST_BYTES:
            break
        sample = proposed
        chosen.append(candidate)
    return Discovery(
        tuple(chosen),
        len(ranked) - len(chosen),
        scan_limited,
        frozenset(targets),
        frozenset(private),
    )


@dataclass(frozen=True)
class Parent:
    owner: str
    ref: str | None
    expires: float
    captured_at: str
    candidates: dict[str, Candidate]
    listing: AvailablePayloads
    authorized: Callable[[], bool] | None = field(default=None, repr=False)


@dataclass(repr=False)
class Download:
    item: PayloadItem
    body: bytes
    owner: str
    authorized: Callable[[], bool] | None
    expires: float
    busy: bool = False

    def valid(self, now: float) -> bool:
        return now < self.expires and (self.authorized is None or self.authorized())


class Inventory:
    def __init__(self) -> None:
        self.parents: OrderedDict[str, Parent] = OrderedDict()
        self.references: dict[tuple[str, str], str] = {}
        self.downloads: dict[str, Download] = {}

    def forget(self, result: str) -> None:
        parent = self.parents.pop(result)
        if parent.ref:
            self.references.pop((parent.owner, parent.ref), None)

    def sweep(self) -> None:
        now = time.monotonic()
        for result, parent in tuple(self.parents.items()):
            if parent.expires <= now or (parent.authorized and not parent.authorized()):
                self.forget(result)
        for token, download in tuple(self.downloads.items()):
            if not download.busy and not download.valid(now):
                del self.downloads[token]

    def cached(self, owner: str, ref: str | None) -> AvailablePayloads | None:
        self.sweep()
        result = self.references.get((owner, ref)) if ref else None
        return self.parents[result].listing if result else None

    def add(
        self,
        discovery: Discovery,
        owner: str,
        ref: str | None,
        ttl: float,
        captured_at: str,
        *,
        authorized: Callable[[], bool] | None = None,
    ) -> AvailablePayloads | None:
        self.sweep()
        if ttl <= 0 or not (discovery.candidates or discovery.omitted):
            return None
        binary_bytes = sum(len(c.body) for c in discovery.candidates if c.binary)
        if (
            binary_bytes
            and binary_bytes
            + sum(
                len(c.body)
                for p in self.parents.values()
                for c in p.candidates.values()
                if c.binary
            )
            > MAX_RETAINED_BYTES
        ):
            return None
        if len(self.parents) >= MAX_RESULTS:
            self.forget(next(iter(self.parents)))
        result = secrets.token_urlsafe(18)
        candidates = {
            key: replace(c, item=replace(c.item, id=key))
            for c in discovery.candidates
            if (key := secrets.token_urlsafe(12))
        }
        listing = AvailablePayloads(
            result, [c.item for c in candidates.values()], discovery.omitted, discovery.scan_limited
        )
        self.parents[result] = Parent(
            owner,
            ref,
            time.monotonic() + min(ttl, MAX_AGE),
            captured_at,
            candidates,
            listing,
            authorized,
        )
        if ref:
            if previous := self.references.get((owner, ref)):
                self.forget(previous)
            self.references[owner, ref] = result
        return listing

    def close_scope(self, prefix: str) -> None:
        for result, parent in tuple(self.parents.items()):
            if parent.owner.startswith(prefix):
                self.forget(result)
        for token, download in tuple(self.downloads.items()):
            if download.owner.startswith(prefix):
                del self.downloads[token]

    def offer(
        self,
        item: PayloadItem,
        body: bytes,
        parent: Parent,
        origin: str,
        *,
        authorized: Callable[[], bool] | None = None,
    ) -> PayloadDownload | None:
        self.sweep()
        if (
            not 0 < len(body) <= MAX_DOWNLOAD_BYTES
            or len(self.downloads) >= MAX_RESULTS
            or (authorized is not None and not authorized())
        ):
            return None
        if sum(len(d.body) for d in self.downloads.values()) + len(body) > MAX_RETAINED_BYTES:
            return None
        scheme, host = origin.split("://", 1)
        token = secrets.token_urlsafe(32)
        self.downloads[token] = Download(
            item,
            body,
            parent.owner,
            authorized or parent.authorized,
            time.monotonic() + DOWNLOAD_AGE,
        )
        # curl sends URL credentials as HTTP Basic. The request target stays token-free.
        url = f"{scheme}://download:{token}@{host}{DOWNLOAD_PATH}"
        curl = f"curl -fsSL -o {shlex.quote(item.name)} {shlex.quote(url)}"
        return PayloadDownload(url, item.name, len(body), item.content_type, curl)

    def claim(self, token: str) -> Download | None:
        self.sweep()
        download = self.downloads.get(token)
        if download and not download.busy:
            download.busy = True
            return download
        return None

    def finish(self, token: str, download: Download) -> None:
        if self.downloads.get(token) is download:
            if not download.valid(time.monotonic()):
                del self.downloads[token]
            else:
                download.busy = False

    def select(self, owner: str, result: str, item: str) -> tuple[Parent, Candidate] | None:
        self.sweep()
        parent = self.parents.get(result)
        if parent and parent.owner == owner and item in parent.candidates:
            if parent.authorized is not None and not parent.authorized():
                self.forget(result)
                return None
            return parent, parent.candidates[item]
        return None


def _code(text: str, lang: str = "") -> str:
    fence = "`" * max(3, max((len(match) + 1 for match in re.findall(r"`+", text)), default=0))
    return f"{fence}{lang}\n{text.rstrip()}\n{fence}"


def preview(body: bytes, media: str) -> tuple[str, str, list[Table]]:
    """Render only recognised inert text. Unknown bytes remain opaque."""
    text = safe_text(body)
    if text:
        try:
            if media == "text/csv":
                rows = list(csv.reader(io.StringIO(text), strict=True))
                if rows and len(rows) <= 64 and all(len(row) <= 16 for row in rows):
                    return "", "csv", [Table(columns=rows[0], rows=rows[1:])]
            if media == "application/json" or media.endswith("+json"):
                json.loads(text)
                return _code(text, "json"), "json", []
            if media in {"application/xml", "text/xml"} or media.endswith("+xml"):
                root = etree.fromstring(
                    body, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
                )
                if not root.getroottree().docinfo.doctype:
                    return _code(text, "xml"), "xml", []
            if media == "text/html":
                tree = fromstring(text, parser=HTMLParser(no_network=True))
                for node in tree.xpath("//script | //style | //iframe | //form | //object"):
                    node.drop_tree()
                tables = [
                    block
                    for block in generic_blocks(tostring(tree, encoding="unicode"), "")
                    if isinstance(block, Table)
                ]
                if tables:
                    return "", "html", tables
                return _code(tree.text_content().strip()), "html", []
            if media == "text/plain":
                return _code(text), "text", []
        except ValueError, RecursionError, csv.Error, etree.LxmlError:
            pass
    return "", "opaque", []
