"""Thingiverse details, file lists and downloads."""

import asyncio
import json
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from html import escape
from importlib.metadata import version
from typing import Any
from unicodedata import category
from urllib.parse import parse_qsl, quote, urlencode, urlparse

from lxml import etree
from lxml.html import fromstring

from ..engines.base import BrowserOpts, Captured, CaptureVerdict, EngineReply, ResponseMatch
from ..envelope import budget
from ..envelope.types import LinkItem, Links, PayloadItem, Table
from ..extraction import (
    FieldName,
    Observation,
    ResourceFile,
    entries,
    facts,
    resource_file,
)
from ..logs import REDACTOR
from ..payloads import (
    MAX_DOWNLOAD_BYTES,
    MAX_SCAN,
    Candidate,
    Discovery,
    media_type,
    public_observations,
    safe_url,
)
from ..secrets import CONNECT_TIMEOUT_S, OpError, SessionLocked, TokenHolder
from ._html import inline, to_markdown
from .base import Need, ResponseTooLarge, RouteContext, RouteResult

NAME = "thingiverse"
SITE = "https://www.thingiverse.com"
API = "https://api.thingiverse.com"
_APP_USER_AGENT = (
    f"frankenweb/{version('frankenweb')} (+https://github.com/BigGreenDelta/frankenweb)"
)
_APP_REF = "op://web-sessions/Thingiverse API/credential"
_APP_RETRY_S = 300
NO_SESSION_REASON = "Thingiverse token missing: no 1Password session is loaded"
CHANGED_REASON = "Thingiverse token changed during the request, try again"
REJECTED_REASON = "Thingiverse token rejected (HTTP 401): replace it in 1Password"
API_CHALLENGE = "Cloudflare challenge blocked access to the Thingiverse API"
CDN_CHALLENGE = "Cloudflare challenge blocked the Thingiverse CDN download"
# One retry after this pause when Cloudflare challenges a request. The
# challenge is never solved: an intermittent one is often gone a moment later.
CHALLENGE_RETRY_S = 3.0
_TOKEN_WAIT_S = 2 * CONNECT_TIMEOUT_S + 1  # helper and CLI, plus process startup
_HOST = re.compile(r"^(www\.)?thingiverse\.com$", re.IGNORECASE)
_THING_PATH = re.compile(r"^/thing:(\d+)(/[a-z]*)?/?$", re.IGNORECASE)
_PUBLIC_FILE = re.compile(r"/download:([0-9]+)/?", re.IGNORECASE)
_API_FILE = re.compile(r"/(?:v2/)?files/([0-9]+)(?:/download)?/?")
_API_LIST = re.compile(r"/things/([0-9]+)/files/?")
_ZIP = re.compile(r"/thing:([0-9]+)/zip/?", re.IGNORECASE)
# How long to wait for the page's own API answers once it has loaded.
WAIT_MS = 12000


def thing_id(url: str) -> str | None:
    """The thing id of a Thingiverse thing page URL, or None."""
    parts = urlparse(url)
    if not _HOST.match(parts.hostname or ""):
        return None
    found = _THING_PATH.match(parts.path or "")
    return found.group(1) if found else None


def _fallback(engine: str, reason: str) -> RouteResult:
    return RouteResult("failed", engine, reason=reason, warnings=[reason], no_cache=True)


def _retry_in(seconds: float) -> int:
    """Whole seconds until the next token read, at least 1."""
    return max(1, math.ceil(seconds))


async def _get(ctx: RouteContext, url: str, **opts: Any) -> EngineReply:
    """One request through the route's HTTP engine, retried once after a challenge."""
    reply = await ctx.get(url, **opts)
    if reply.cloudflare_challenge:
        await asyncio.sleep(CHALLENGE_RETRY_S)
        reply = await ctx.get(url, **opts)
    return reply


def _md(html: str | None) -> str:
    # Thingiverse links other things as "/thing:123".
    return to_markdown(html, SITE)


def _file_attachment(
    reply: EngineReply, metadata: dict, source: str, token: bytes
) -> Candidate | None:
    body = reply.raw
    media = media_type(reply.content_type)
    if (
        reply.status != "ok"
        or reply.http_status != 200
        or reply.cloudflare_challenge
        or not body
        or media
        in {"text/html", "application/xhtml+xml", "application/json", "application/xml", "text/xml"}
        or media.endswith(("+json", "+xml"))
        or token in body
    ):
        return None
    size = metadata.get("size")
    if type(size) is int and size != len(body):
        return None
    name = metadata["name"].replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^\w.() -]", "_", name).strip(" .")[:160] or "file"
    return Candidate(
        PayloadItem("", name, "observed", media or "application/octet-stream", len(body)),
        source,
        body,
        binary=True,
    )


def _size(value: Any) -> str:
    try:
        size = float(value)
    except TypeError, ValueError:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def _date(value: Any) -> str:
    try:
        return datetime.fromisoformat(str(value)).date().isoformat()
    except ValueError:
        return str(value or "")


SETTING_LABELS = {
    "printer": "Printer",
    "printer_brand": "Printer brand",
    "rafts": "Rafts",
    "supports": "Supports",
    "resolution": "Resolution",
    "infill": "Infill",
    "filament_brand": "Filament brand",
    "filament_color": "Filament colour",
    "filament_material": "Filament material",
    "notes": "Notes",
}


def _settings(part: dict) -> list[tuple[str, str]]:
    rows = []
    for item in part.get("data") or []:
        if not isinstance(item, dict):
            continue
        for key, value in item.items():
            text = inline(value, SITE) if isinstance(value, str) else ""
            if text:
                label = SETTING_LABELS.get(key, key.replace("_", " ").capitalize())
                rows.append((label, text))
    return rows


def _part_markdown(part: dict) -> str:
    """One "Thing details" section (print settings, post-printing, ...)."""
    rows: list[str] = []
    if part.get("type") == "settings":
        rows = [f"- **{label}:** {text}" for label, text in _settings(part)]
    else:
        for item in part.get("data") or []:
            if not isinstance(item, dict):
                continue
            title = (item.get("title") or "").strip()
            body = _md(item.get("content"))
            if title and body:
                rows.append(f"**{title}**\n\n{body}")
            elif title or body:
                rows.append(title or body)
    if not rows:
        return ""
    joiner = "\n" if part.get("type") == "settings" else "\n\n"
    head = part.get("name") or str(part.get("type", "")).title()
    return f"## {head}\n\n" + joiner.join(rows)


def _zip_names(thing: dict) -> tuple[list[str], bool]:
    """Return readable ZIP names and whether any rows were rejected."""
    zip_data = thing.get("zip_data")
    rows = zip_data.get("files") if isinstance(zip_data, dict) else None
    if not isinstance(rows, list):
        return [], False
    names: list[str] = []
    expected = str(thing.get("id"))
    for row in rows:
        if not _file_row(row, expected):
            continue
        name = " ".join(row["name"].split())
        if not any(category(char) in {"Cc", "Cf", "Cs"} for char in name):
            names.append(name)
    return names, len(names) != len(rows)


def _files(thing: dict, files: list | None) -> list[tuple[str, str, str]]:
    """(name, link, size) per file, with names from the ZIP when needed."""
    if not files:
        names, _ = _zip_names(thing)
        return [(name, "", "") for name in names]
    return [
        (str(item["name"]), str(item.get("public_url") or ""), _size(item.get("size")))
        for item in files
        if isinstance(item, dict) and item.get("name")
    ]


COUNTS = (
    ("Likes", "like_count"),
    ("Collects", "collect_count"),
    ("Makes", "make_count"),
    ("Remixes", "remix_count"),
    ("Comments", "comment_count"),
    ("Files", "file_count"),
    ("Downloads", "download_count"),
)


def _count(value: Any) -> bool:
    return type(value) is int and 0 <= value < 10**15


def thing_markdown(thing: dict, files: list | None, url: str) -> str:
    """Markdown for a thing from the page's complete and files JSON."""
    name = thing.get("name") or f"thing:{thing.get('id')}"
    creator = thing.get("creator") or {}
    lines = [f"# {name}", ""]
    designer = creator.get("name") or ""
    if designer:
        link = creator.get("public_url") or ""
        lines.append(
            f"- **Designer:** [{designer}]({link})" if link else f"- **Designer:** {designer}"
        )
    if thing.get("created_at"):
        lines.append(f"- **Published:** {_date(thing['created_at'])}")
    if thing.get("license"):
        lines.append(f"- **Licence:** {thing['license']}")
    stats = [f"{label} {thing[key]:,}" for label, key in COUNTS if _count(thing.get(key))]
    if stats:
        lines.append(f"- **Stats:** {', '.join(stats)}")
    flags = [
        label
        for label, key in (
            ("featured", "is_featured"),
            ("customizer", "is_customizer"),
            ("work in progress", "is_wip"),
        )
        if thing.get(key)
    ]
    if flags:
        lines.append(f"- **Marked:** {', '.join(flags)}")
    tags = [t.get("name") for t in thing.get("tags") or [] if isinstance(t, dict) and t.get("name")]
    if tags:
        lines.append(f"- **Tags:** {', '.join(tags)}")
    ancestors = [a for a in thing.get("ancestors") or [] if isinstance(a, dict)]
    if ancestors:
        sources = ", ".join(
            f"[{a.get('name') or a.get('id')}]({a.get('public_url') or ''})" for a in ancestors
        )
        lines.append(f"- **Remix of:** {sources}")
    lines.append(f"- **Page:** {thing.get('public_url') or url}")

    summary = ""
    others: list[str] = []
    for part in thing.get("details_parts") or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "summary":
            summary = "\n\n".join(
                _md(item.get("content"))
                for item in part.get("data") or []
                if isinstance(item, dict)
            ).strip()
        else:
            section = _part_markdown(part)
            if section:
                others.append(section)
    summary = summary or _md(thing.get("description_html"))
    if summary:
        lines += ["", "## Summary", "", summary]
    lines += [f"\n{section}" for section in others]

    rows = [
        f"- [{n}]({link})" + (f" ({size})" if size else "")
        if link
        else "- " + re.sub(r"([\\\[\]<>&*_\x60])", r"\\\1", n) + (f" ({size})" if size else "")
        for n, link, size in _files(thing, files)
    ]
    if rows:
        lines += ["", f"## Files ({len(rows)})", "", *rows]
        if not files:
            lines += ["", "Source: ZIP listing in the detail response."]
    return "\n".join(lines).strip() + "\n"


def thing_blocks(thing: dict, files: list | None) -> list:
    """Typed blocks: the file links, the counts and the print settings."""
    blocks: list = []
    links = [LinkItem(n, link) for n, link, _ in _files(thing, files) if link]
    if links:
        blocks.append(Links(links))
    counts = [[label, str(thing[key])] for label, key in COUNTS if _count(thing.get(key))]
    if counts:
        blocks.append(Table("Stats", ["Count", "Value"], counts))
    for part in thing.get("details_parts") or []:
        if isinstance(part, dict) and part.get("type") == "settings":
            rows = [[label, text] for label, text in _settings(part)]
            if rows:
                blocks.append(
                    Table(str(part.get("name") or "Print Settings"), ["Setting", "Value"], rows)
                )
    return blocks


def _complete(value: Any, expected: str) -> bool:
    if not isinstance(value, dict) or value.get("error") or value.get("errors"):
        return False
    name = value.get("name")
    if str(value.get("id")) != expected or not isinstance(name, str) or not name.strip():
        return False
    description = value.get("description_html")
    return bool(
        any(_count(value.get(key)) for _, key in COUNTS)
        or (isinstance(description, str) and description.strip())
    )


def _file_row(row: Any, expected: str) -> bool:
    return bool(
        isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and row["name"].strip()
        and str(row.get("thing_id", expected)) == expected
        and not row.get("error")
    )


def _capture_data(capture: Captured, expected: str, *, detail: bool) -> tuple[CaptureVerdict, Any]:
    try:
        value = json.loads(capture.body.decode("utf-8", errors="replace"))
    except ValueError, RecursionError:
        return "invalid-json", None
    if detail:
        return ("valid", value) if _complete(value, expected) else ("invalid-shape", None)
    if not isinstance(value, list):
        return "invalid-shape", None
    rows = [row for row in value if _file_row(row, expected)]
    if len(rows) == len(value):
        return "valid", rows
    return ("partial", rows) if rows else ("invalid-shape", None)


def _public_listing(
    html: str, url: str, expected: str
) -> tuple[dict, dict[FieldName, list[Observation]]]:
    """Project the listing's own Product metadata into the route's display fields."""
    if not html:
        return {}, {}
    try:
        page = fromstring(html)
    except ValueError, etree.ParserError:
        return {}, {}

    listings = []
    for script in page.iter("script"):
        if script.get("type") != "application/ld+json" or not script.text:
            continue
        if len(script.text) > 256_000:
            continue
        try:
            product = json.loads(script.text)
        except ValueError, RecursionError:
            continue
        if (
            isinstance(product, dict)
            and product.get("@type") == "Product"
            and product.get("url") == url
            and str(product.get("mpn")) == expected
        ):
            listings.append(product)
            if len(listings) > 1:
                return {}, {}
    if not listings:
        return {}, {}

    product = listings[0]
    work = product.get("mainEntityOfPage")
    name, description = product.get("name"), product.get("description")
    if (
        not isinstance(name, str)
        or not name.strip()
        or not isinstance(description, str)
        or not description.strip()
        or not isinstance(work, dict)
        or work.get("url") != url
    ):
        return {}, {}
    thing: dict[str, Any] = {
        "name": " ".join(name.split())[:512],
        "public_url": url,
        "description_html": "<p>" + escape(description).replace("\n", "<br>") + "</p>",
    }
    evidence: dict[FieldName, list[Observation]] = {
        "identity": [Observation(thing["name"], "json-ld:primary/name")]
    }
    if isinstance(author := work.get("author"), dict) and isinstance(author.get("name"), str):
        link = author.get("url")
        thing["creator"] = {
            "name": " ".join(author["name"].split())[:512],
            "public_url": safe_url(url, link) if isinstance(link, str) else "",
        }
    if isinstance(published := work.get("datePublished"), str):
        thing["created_at"] = published[:64]
    if isinstance(licence := work.get("license"), str) and licence.strip():
        thing["license"] = " ".join(licence.split())[:512]
        evidence["licence"] = [
            Observation(thing["license"], "json-ld:primary/mainEntityOfPage/license")
        ]

    interactions = work.get("interactionStatistic")
    if isinstance(interactions, list):
        for action, key in (("LikeAction", "like_count"), ("CommentAction", "comment_count")):
            counts = {
                row["userInteractionCount"]
                for row in interactions[:MAX_SCAN]
                if isinstance(row, dict)
                and row.get("interactionType") == f"https://schema.org/{action}"
                and _count(row.get("userInteractionCount"))
            }
            if len(counts) == 1:
                thing[key] = counts.pop()
        if "like_count" in thing:
            evidence["likes"] = [
                Observation(
                    thing["like_count"], "json-ld:primary/mainEntityOfPage/interactionStatistic"
                )
            ]
    return thing, evidence


def _evidence(
    thing: dict | None, files: list | None, url: str, complete_path: str, files_path: str
) -> dict[FieldName, list[Observation]]:
    """Project the route's existing verified records into common evidence types."""
    fields: dict[FieldName, list[Observation]] = {}
    if thing is not None:
        fields = {
            "identity": [Observation(thing["name"].strip()[:512], f"observed:{complete_path}/name")]
        }
        keys: dict[FieldName, str] = {
            "likes": "like_count",
            "collects": "collect_count",
            "downloads": "download_count",
            "file_count": "file_count",
        }
        for field, key in keys.items():
            if _count(count := thing.get(key)):
                fields[field] = [Observation(count, f"observed:{complete_path}/{key}")]
        if isinstance(licence := thing.get("license"), str) and licence.strip():
            fields["licence"] = [
                Observation(licence.strip()[:512], f"observed:{complete_path}/license")
            ]
    records: list[ResourceFile] = []
    for entry in (files or [])[:MAX_SCAN]:
        record = resource_file(url, entry.get("name"), entry.get("public_url"), entry.get("id"))
        if record is None:
            break
        records.append(record)
    else:
        if records and files and len(files) <= MAX_SCAN:
            fields["files"] = [Observation(tuple(dict.fromkeys(records)), f"observed:{files_path}")]
    return fields


_SORTS = {
    "relevant": "relevant",
    "relevance": "relevant",
    "newest": "newest",
    "new": "newest",
    "popular": "popular",
    "likes": "popular",
    "most_liked": "popular",
    "makes": "makes",
    "most_makes": "makes",
}


def _search_path(url: str, warnings: list[str]) -> str:
    params = {"type": "things"}
    query = ""
    seen: set[str] = set()
    for key, value in parse_qsl(urlparse(url).query, keep_blank_values=True):
        if key not in seen:
            seen.add(key)
            if key == "q":
                query = value.strip()
                continue
            if key == "type" and value == "things":
                continue
            if key == "sort" and value in _SORTS:
                params[key] = _SORTS[value]
                continue
            if key in {"page", "per_page"} and re.fullmatch(r"[1-9][0-9]{0,8}", value):
                params[key] = value
                continue
        label = " ".join(key.split())[:80] or "(unnamed)"
        warnings.append(f"Thingiverse search ignored parameter {label}")
    if query in {"", ".", ".."}:
        return ""
    return f"/search/{quote(query, safe='')}?{urlencode(params)}"


def _search_result(ctx: RouteContext, body: bytes, warnings: list[str]) -> RouteResult:
    try:
        data = json.loads(body)
    except ValueError, RecursionError:
        data = None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("hits"), list)
        or not _count(data.get("total"))
        or data.get("error")
    ):
        return RouteResult(
            "final", ctx.fetcher_id, reason="Unreadable Thingiverse search response", no_cache=True
        )

    title = f"Thingiverse search ({data['total']:,} total)"
    lines = [f"# {title}", ""]
    rows = []
    missing = False
    for hit in data["hits"]:
        if (
            not isinstance(hit, dict)
            or not _count(hit.get("id"))
            or not hit["id"]
            or not isinstance(hit.get("name"), str)
            or not hit["name"].strip()
        ):
            missing = True
            continue
        name = " ".join(hit["name"].split())
        link = f"{SITE}/thing:{hit['id']}"
        creator = hit.get("creator")
        designer = creator.get("name") if isinstance(creator, dict) else None
        designer = " ".join(designer.split()) if isinstance(designer, str) else ""
        date = hit.get("created_at")
        date = _date(date) if isinstance(date, str) else ""
        likes, makes = [
            str(hit[k]) if _count(hit.get(k)) else "" for k in ("like_count", "make_count")
        ]
        missing |= not all((designer, date, likes, makes))
        rows.append([name, link, designer, likes, makes, date])
        label = re.sub(r"([\\\[\]])", r"\\\1", name)
        lines.append(
            f"- [{label}]({link}) by {designer or '?'} | Likes {likes or '?'}"
            f" | Makes {makes or '?'} | {date or '?'}"
        )
    if missing:
        warnings.append("Some Thingiverse search results or fields were unreadable")
    if not data["hits"]:
        lines.append("No results on this page.")
    return RouteResult(
        "partial" if warnings else "ok",
        ctx.fetcher_id,
        title=title,
        markdown="\n".join(lines),
        final_url=ctx.url,
        warnings=warnings,
        blocks=[Table(title, ["Title", "Link", "Designer", "Likes", "Makes", "Date"], rows)]
        if rows
        else [],
        evidence=facts(
            entries=entries((row[0], row[1]) for row in rows)
            if rows or not data["total"]
            else None,
            total=data["total"],
        ),
    )


class ThingiverseRoute:
    name = NAME

    def __init__(
        self, tokens: TokenHolder | None = None, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.needs: frozenset[Need] = frozenset({"browser"}) if tokens is None else frozenset()
        self._tokens = tokens
        self._clock = clock
        self._token_lock = threading.Lock()
        self._app_token: asyncio.Task[tuple[str, float]] | None = None
        self._app_rejected_until = float("-inf")
        if tokens is not None:
            tokens.on_change(self._forget_app_token)

    def _forget_app_token(self) -> None:
        with self._token_lock:
            self._app_token = None
            self._app_rejected_until = float("-inf")

    async def _load_app_token(self, tokens: TokenHolder) -> tuple[str, float]:
        try:
            token = await asyncio.to_thread(self._read_app_token, tokens)
        except Exception:  # noqa: BLE001 - treat any reader failure as an empty read
            token = ""
        return token, float("inf") if token else self._clock() + _APP_RETRY_S

    def _read_app_token(self, tokens: TokenHolder) -> str:
        try:
            token = tokens.read(_APP_REF).decode("ascii").strip()
        except OpError, SessionLocked, OSError, UnicodeError:
            return ""
        return token if re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token) else ""

    async def _run_api(
        self,
        ctx: RouteContext,
        tokens: TokenHolder,
        found: str,
        guard: asyncio.Timeout | None = None,
    ) -> RouteResult:
        engine = ctx.fetcher_id

        def token_problem(reason: str) -> RouteResult:
            # A token problem is not a site block, so it is not reported as one.
            return RouteResult("final", engine, reason=reason, no_cache=True)

        def changed() -> RouteResult | None:
            if not tokens.loaded:
                return token_problem(NO_SESSION_REASON)
            if task is not self._app_token:
                return token_problem(CHANGED_REASON)
            return None

        if not tokens.loaded:
            return token_problem(NO_SESSION_REASON)
        with self._token_lock:
            now = self._clock()
            if now < self._app_rejected_until:
                left = _retry_in(self._app_rejected_until - now)
                return token_problem(f"{REJECTED_REASON}, retry in {left} s")
            task = self._app_token
            if task is None or task.cancelled() or (task.done() and now >= task.result()[1]):
                task = self._app_token = asyncio.create_task(self._load_app_token(tokens))
        # The first read can take longer than the API budget. Bound it separately
        # and start the request deadlines only once the shared read finishes.
        if ctx.limit:
            ctx.limit.reschedule(None)
        try:
            async with asyncio.timeout(_TOKEN_WAIT_S):
                token, retry_at = await asyncio.shield(task)
        except TimeoutError:
            return token_problem("Thingiverse token read timed out")
        if ctx.limit:
            when = asyncio.get_running_loop().time() + ctx.timeout_s
            ctx.limit.reschedule(when)
            if guard:
                guard.reschedule(when - 0.1)
        if problem := changed():
            return problem
        if not token:
            left = _retry_in(retry_at - self._clock())
            return token_problem(f"Thingiverse token read failed, retry in {left} s")
        if ctx.fetcher is None:
            return RouteResult("final", engine, reason="Thingiverse API needs the HTTP engine")

        path = urlparse(ctx.url).path
        file = _PUBLIC_FILE.fullmatch(path)
        listing = _API_LIST.fullmatch(path)
        zipped = _ZIP.fullmatch(path)
        detail_path = f"/things/{found}"
        files_path = f"{detail_path}/files"
        warnings: list[str] = []
        search = path in {"/search", "/search/"}
        if file:
            file_path = f"/files/{file[1]}"
            download_path = f"{file_path}/download"
            paths = (file_path, download_path)
        else:
            file_path = download_path = ""
            if search:
                search_path = _search_path(ctx.url, warnings)
                if not search_path:
                    return RouteResult(
                        "final",
                        engine,
                        reason="Thingiverse search needs a valid q parameter",
                        warnings=warnings,
                        no_cache=True,
                    )
                paths = (search_path,)
            else:
                paths = (files_path,) if listing or zipped else (detail_path, files_path)
        values = []
        cut = False  # the file list lacks rows
        with REDACTOR.protect([{"name": "Authorization", "value": token}]):
            for path in paths:
                if problem := changed():
                    return problem
                try:
                    # Leave time to render a valid detail even if its files stall.
                    when = ctx.limit.when() if ctx.limit else None
                    async with asyncio.timeout_at(
                        when - 0.2 if when and values and not file else None
                    ):
                        reply = await _get(
                            ctx,
                            API + path,
                            raw=True,
                            follow_redirects=False,
                            bearer_token=token,
                            user_agent=_APP_USER_AGENT,
                        )
                except TimeoutError:
                    if not values or file:
                        raise
                    warnings.append("Thingiverse API file list timed out")
                    values.append(None)
                    break
                status = reply.http_status
                if status == 401 and not reply.cloudflare_challenge:
                    with self._token_lock:
                        if task is self._app_token:
                            self._app_token = None
                            self._app_rejected_until = self._clock() + _APP_RETRY_S
                    return token_problem(REJECTED_REASON)
                if (
                    values
                    and not file
                    and (reply.cloudflare_challenge or status != 200 or reply.status != "ok")
                ):
                    why = f"HTTP {status}" if status else "request failed"
                    if reply.cloudflare_challenge:
                        why = f"Cloudflare challenge, {why}"
                    warnings.append(f"Thingiverse API file list unavailable ({why})")
                    values.append(None)
                    break
                if reply.cloudflare_challenge:
                    # Cloudflare answers before Thingiverse sees the token.
                    return RouteResult(
                        "final",
                        engine,
                        reason=(
                            f"{API_CHALLENGE} (HTTP {status}) after a retry; "
                            "the token was not checked"
                        ),
                        block=True,
                        no_cache=True,
                    )
                if status == 403 and path == detail_path:
                    return _fallback(engine, "Thingiverse API refused access (HTTP 403)")
                if status == 403:
                    return RouteResult(
                        "final",
                        engine,
                        reason=f"Thingiverse API refused access (HTTP {status})",
                        block=True,
                        no_cache=True,
                    )
                if path == download_path and status in (301, 302, 303, 307, 308):
                    return await self._download(ctx, reply.redirect_to, values[0], token)
                if status != 200 or reply.status != "ok":
                    reason = (
                        f"Thingiverse API returned HTTP {status}"
                        if status
                        else "Thingiverse API request failed"
                    )
                    if path == detail_path:
                        return _fallback(engine, reason)
                    return RouteResult("final", engine, reason=reason, no_cache=True)
                body = reply.raw or b""
                if token.encode() in body:
                    return RouteResult(
                        "final", engine, reason="Unexpected Thingiverse API response", no_cache=True
                    )
                if search:
                    return _search_result(ctx, body, warnings)
                if path == file_path:
                    try:
                        metadata = json.loads(body)
                    except ValueError, RecursionError:
                        metadata = None
                    if (
                        file
                        and isinstance(metadata, dict)
                        and str(metadata.get("id")) == file[1]
                        and isinstance(metadata.get("name"), str)
                        and metadata["name"].strip()
                        and not metadata.get("error")
                    ):
                        values.append(metadata)
                        continue
                if file:
                    return RouteResult(
                        "final",
                        engine,
                        reason="Unexpected Thingiverse file response",
                        no_cache=True,
                    )
                verdict, value = _capture_data(
                    Captured(API + path, status, reply.content_type, body),
                    found,
                    detail=path == detail_path,
                )
                if value is None:
                    if values:
                        warnings.append(
                            "Thingiverse API file list unavailable (unreadable response)"
                        )
                        values.append(None)
                        break
                    return RouteResult(
                        "final", engine, reason="Unreadable Thingiverse API response", no_cache=True
                    )
                if verdict == "partial":
                    cut = True
                    warnings.append("the file list has rows the route could not read")
                values.append(value)

        detail, files = ({}, values[0]) if listing or zipped else values
        creator = detail.get("creator")
        thing = {
            "id": found,
            "name": detail.get("name") or f"Thingiverse files for thing:{found}",
            "creator": {
                "name": creator.get("name") or creator.get("username"),
                "public_url": safe_url(SITE, str(creator.get("public_url") or "")),
            }
            if isinstance(creator, dict)
            else {},
            "created_at": detail.get("created_at") or detail.get("added"),
            "license": detail.get("license"),
            **{key: detail[key] for _, key in COUNTS if _count(detail.get(key))},
        }
        if isinstance(description := detail.get("description_html"), str):
            thing["description_html"] = description
        for row in files or []:
            file_id = str(row.get("id", ""))
            row["public_url"] = safe_url(
                SITE, str(row.get("public_url") or row.get("download_url") or "")
            ) or (f"{SITE}/download:{file_id}" if re.fullmatch(r"[0-9]+", file_id) else "")
        if files is not None and not cut:
            thing.setdefault("file_count", len(files))
        if files is not None and thing.get("file_count", len(files)) != len(files):
            cut = True
            warnings.append("the file list does not match the published file count")
        if zipped:
            warnings.append(
                "No ZIP URL was available from the Thingiverse API. Use the file links."
            )
        return RouteResult(
            "partial" if warnings else "ok",
            engine,
            title=thing["name"],
            no_cache=files is None,
            markdown=await asyncio.to_thread(thing_markdown, thing, files, ctx.url),
            blocks=await asyncio.to_thread(thing_blocks, thing, files),
            warnings=warnings,
            final_url=ctx.url,
            evidence=_evidence(
                thing if detail else None,
                None if cut else files,
                ctx.url,
                detail_path,
                files_path,
            ),
        )

    @staticmethod
    async def _download(
        ctx: RouteContext, redirect: str, metadata: dict, token: str
    ) -> RouteResult:
        engine = ctx.fetcher_id
        try:
            parts = urlparse(redirect)
        except ValueError:
            parts = None
        if (
            parts is None
            or parts.scheme != "https"
            or parts.netloc.lower() != "cdn.thingiverse.com"
            or token in redirect
        ):
            return RouteResult(
                "final", engine, reason="Unexpected Thingiverse download destination", no_cache=True
            )
        try:
            # The CDN is a public Cloudflare site. It challenges the plain client
            # that the API needs, so the file goes through the engine's ordinary
            # browser-like request, with no token and no app user agent.
            reply = await _get(
                ctx, redirect, raw=True, follow_redirects=False, max_bytes=MAX_DOWNLOAD_BYTES
            )
        except ResponseTooLarge:
            return RouteResult(
                "final",
                engine,
                reason="Thingiverse file exceeds the 100 MB download limit",
                no_cache=True,
            )
        if attachment := _file_attachment(reply, metadata, ctx.url, token.encode()):
            return RouteResult(
                "ok",
                engine,
                title=attachment.item.name,
                content_type=attachment.item.content_type,
                discovered=Discovery((attachment,)),
                no_cache=True,
            )
        if reply.cloudflare_challenge:
            return RouteResult(
                "final",
                engine,
                reason=f"{CDN_CHALLENGE} (HTTP {reply.http_status}) after a retry",
                block=True,
                no_cache=True,
            )
        why = (
            "the reply did not match the file metadata"
            if reply.http_status == 200
            else f"HTTP {reply.http_status}"
            if reply.http_status
            else reply.error or "no reply"
        )
        return RouteResult(
            "final",
            engine,
            reason=f"Thingiverse CDN did not return the file ({why})",
            no_cache=True,
        )

    def target(self, url: str) -> str | None:
        parts = urlparse(url)
        if self._tokens is not None:
            if parts.hostname == "api.thingiverse.com":
                if file := _API_FILE.fullmatch(parts.path):
                    return f"{SITE}/download:{file[1]}"
                if listing := _API_LIST.fullmatch(parts.path):
                    return f"{API}/things/{listing[1]}/files"
            if _HOST.fullmatch(parts.hostname or ""):
                if parts.path in {"/search", "/search/"}:
                    return f"{SITE}/search?{parts.query}"
                if file := _PUBLIC_FILE.fullmatch(parts.path):
                    return f"{SITE}/download:{file[1]}"
                if zipped := _ZIP.fullmatch(parts.path):
                    return f"{SITE}/thing:{zipped[1]}/zip"
        found = thing_id(url)
        return f"{SITE}/thing:{found}" if found else None

    async def enrich(self, ctx: RouteContext, html: str, final_url: str) -> RouteResult | None:
        """Keep the public designer and title alongside the fallback page text."""
        found = thing_id(ctx.url)
        if self._tokens is None or not found or thing_id(final_url) != found:
            return None
        thing, _ = await asyncio.to_thread(_public_listing, html, ctx.url, found)
        if not thing:
            return None
        thing.pop("description_html", None)
        return RouteResult("partial", markdown=thing_markdown(thing, None, ctx.url))

    async def run(self, ctx: RouteContext) -> RouteResult:
        found = thing_id(ctx.url) or ""
        if self._tokens is not None:
            if listing := _API_LIST.fullmatch(urlparse(ctx.url).path):
                found = listing[1]
            path = urlparse(ctx.url).path
            search = path in {"/search", "/search/"}
            if not search and (not found or _ZIP.fullmatch(path) or listing):
                return await self._run_api(ctx, self._tokens, found)
            # The chain records an escaped exception only in the attempt log.
            # Finish inside its deadline so the fallback gets a reader warning.
            try:
                async with asyncio.timeout_at(None) as guard:
                    return await self._run_api(ctx, self._tokens, found, guard)
            except budget.LimitExceeded:
                raise
            except TimeoutError:
                reason = (
                    "Thingiverse API search timed out"
                    if search
                    else "Thingiverse API detail request timed out"
                )
            except Exception as exc:  # noqa: BLE001 - preserve the chain's safe fallback
                operation = "search" if search else "route"
                reason = f"Thingiverse API {operation} failed ({type(exc).__name__})"
            if search:
                return RouteResult("final", ctx.fetcher_id, reason=reason, no_cache=True)
            return _fallback(ctx.fetcher_id, reason)
        complete_path = f"/api/v2/things/{found}/complete"
        files_path = f"/api/things/{found}/files"
        complete = ResponseMatch(
            complete_path,
            "",
            SITE,
            "thingiverse-detail",
            lambda capture: _capture_data(capture, found, detail=True)[0],
        )
        file_list = ResponseMatch(
            files_path,
            "",
            SITE,
            "thingiverse-files",
            lambda capture: _capture_data(capture, found, detail=False)[0],
        )
        view = ResponseMatch("/api/v2/auth/view", "", SITE, "thingiverse-view")
        listing = ResponseMatch(f"/thing:{found}", "", SITE, "thingiverse-listing")

        def challenge_label(url: str) -> str | None:
            return next(
                (
                    match.label
                    for match in (listing, view, complete, file_list)
                    if match.matches_url(url)
                ),
                None,
            )

        opts = BrowserOpts(
            timeout_s=ctx.timeout_s,
            wait=ctx.opts.wait,
            capture=(complete, file_list),
            capture_ms=WAIT_MS,
            capture_finish_reserve_s=0.2,
            capture_challenge=challenge_label,
            public_payloads=not ctx.session,
        )
        reply = await ctx.run_page(opts, within_route_deadline=True)
        if reply.error == "capture-access-stop":
            reason = "Cloudflare challenge blocked access"
            if reply.http_status is not None:
                reason += f" (HTTP {reply.http_status})"
            return RouteResult("final", ctx.browser_id, reason=reason, block=True, no_cache=True)
        thing = files = None
        files_partial = False
        for capture in reply.captured:
            if capture.status != 200:
                continue
            if thing is None and complete.matches_url(capture.url):
                _, thing = _capture_data(capture, found, detail=True)
            elif (files is None or files_partial) and file_list.matches_url(capture.url):
                verdict, rows = _capture_data(capture, found, detail=False)
                if verdict == "valid" and (rows or files is None):
                    files, files_partial = rows, False
                elif verdict == "partial" and files is None:
                    files, files_partial = rows, True
        if (
            reply.status != "ok"
            or reply.http_status != 200
            or self.target(reply.final_url) != ctx.url
        ):
            code = reply.http_status
            why = f"HTTP {code}" if code and code >= 400 else "the page sent no thing data"
            status = "blocked" if reply.status == "blocked" else "failed"
            return RouteResult(status, ctx.browser_id, reason=why)
        warnings = []
        evidence = _evidence(thing, files, ctx.url, complete_path, files_path)
        if thing is None:
            thing, fields = await asyncio.to_thread(_public_listing, reply.html, ctx.url, found)
            if not thing:
                return RouteResult("failed", ctx.browser_id, reason="the page sent no thing data")
            evidence.update(fields)
            warnings.append("the page's detail request did not answer")
        zip_names, zip_rejected = _zip_names(thing) if not files else ([], False)
        declared = thing.get("file_count")
        if files is None:
            warnings.append("file sizes missing: the page's file list request did not answer")
        elif zip_names:
            warnings.append("the page's file list is empty, but the ZIP listing names files")
        if files_partial:
            warnings.append("the file list has rows the route could not read")
        if files is not None and not zip_names and _count(declared) and len(files) != declared:
            warnings.append("the file list does not match the published file count")
        if zip_rejected:
            warnings.append("the ZIP listing has rows the route could not read")
        if zip_names:
            evidence["files"] = [
                Observation(
                    tuple(ResourceFile(name) for name in zip_names),
                    f"observed:{complete_path}/zip_data/files",
                )
            ]
        if zip_names or zip_rejected:
            if not _count(declared):
                warnings.append("the published file count is missing")
            elif declared != len(zip_names):
                qualifier = " readable names" if zip_rejected else ""
                warnings.append(
                    f"the published file count ({declared}) differs from the ZIP listing "
                    f"({len(zip_names)}{qualifier})"
                )
                thing = {key: value for key, value in thing.items() if key != "file_count"}
        if any(
            not _count(thing.get(key)) for key in ("like_count", "collect_count", "download_count")
        ):
            warnings.append("some listing counts are missing")
        return RouteResult(
            "partial" if warnings else "ok",
            ctx.browser_id,
            title=str(thing.get("name") or ""),
            markdown=await asyncio.to_thread(thing_markdown, thing, files, ctx.url),
            blocks=await asyncio.to_thread(thing_blocks, thing, files),
            warnings=warnings,
            final_url=ctx.url,
            evidence=evidence,
            evidence_page=replace(
                reply,
                final_url=ctx.url,
                captured=list(public_observations(ctx.url, reply.captured))
                if not ctx.session
                else [],
                raw=None,
            ),
        )
