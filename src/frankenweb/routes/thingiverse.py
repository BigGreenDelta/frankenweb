"""Thingiverse thing pages: counts, files and print settings from the site's own API answers.

Thing pages (/thing:<id> and its tabs) are a Next.js app: the served HTML holds only
the JSON-LD product block and the description, and every count, the file list and
the print settings are fetched by the page's own scripts from www.thingiverse.com/api.
Those calls carry a token the page gets for itself, and Cloudflare turns them away
from a plain headless browser. The route opens the thing page in the site's stealth
browser, keeps the JSON answers to two of the page's own requests
(/api/v2/things/<id>/complete and /api/things/<id>/files) and writes them out. It
sends no request of its own and uses no account or API key. The public listing's
JSON-LD supports a partial answer when the detail request is unavailable.
"""

import asyncio
import json
import re
from dataclasses import replace
from datetime import datetime
from html import escape
from typing import Any
from unicodedata import category
from urllib.parse import urlparse

from lxml import etree
from lxml.html import fromstring

from ..engines.base import BrowserOpts, Captured, CaptureVerdict, ResponseMatch
from ..envelope.types import LinkItem, Links, Table
from ..extraction import FieldName, Observation, ResourceFile, resource_file
from ..payloads import MAX_SCAN, public_observations, safe_url
from ._html import inline, to_markdown
from .base import Need, RouteContext, RouteResult

NAME = "thingiverse"
SITE = "https://www.thingiverse.com"
_HOST = re.compile(r"^(www\.)?thingiverse\.com$", re.IGNORECASE)
_THING_PATH = re.compile(r"^/thing:(\d+)(/[a-z]*)?/?$", re.IGNORECASE)
# How long to wait for the page's own API answers once it has loaded.
WAIT_MS = 12000


def thing_id(url: str) -> str | None:
    """The thing id of a Thingiverse thing page URL, or None."""
    parts = urlparse(url)
    if not _HOST.match(parts.hostname or ""):
        return None
    found = _THING_PATH.match(parts.path or "")
    return found.group(1) if found else None


def _md(html: str | None) -> str:
    # Thingiverse links other things as "/thing:123".
    return to_markdown(html, SITE)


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
        else "- " + re.sub(r"([\\\[\]<>&*_\x60])", r"\\\1", n)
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


class ThingiverseRoute:
    name = NAME
    needs: frozenset[Need] = frozenset({"browser"})

    def target(self, url: str) -> str | None:
        found = thing_id(url)
        return f"{SITE}/thing:{found}" if found else None

    async def run(self, ctx: RouteContext) -> RouteResult:
        found = thing_id(ctx.url) or ""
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
