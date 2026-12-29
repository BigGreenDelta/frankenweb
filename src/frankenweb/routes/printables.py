"""Read public Printables models, searches and comments from the site's GraphQL API."""

import asyncio
import json
import re
import weakref
from dataclasses import replace
from functools import partial
from html import escape
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from ..engines.base import Cookies, request_cookies
from ..envelope.types import Block, ImageItem, Images, PayloadItem, Table
from ..extraction import ResourceFile, RouteFacts, entries, facts, resource_file
from ..payloads import (
    MAX_DOWNLOAD_BYTES,
    Candidate,
    Discovery,
    DownloadBlocked,
    LoadedFile,
    media_type,
)
from ._html import inline, to_markdown
from .base import Need, RouteContext, RouteResult, SessionError

SITE = "https://www.printables.com"
API = "https://api.printables.com/graphql/"
MEDIA = "https://media.printables.com/"
_MODEL = re.compile(r"/model/([0-9]+)(?:-[^/]+)?(/files|/comments)?/?")
_IMAGE = re.compile(r"/?(media/prints/[A-Za-z0-9_./%~-]+)")
_FILE_TYPE = {"stls": "stl", "gcodes": "gcode", "slas": "sla", "otherFiles": "other"}
_MIME = {".stl": "model/stl", ".3mf": "model/3mf", ".zip": "application/zip"}
_FILE_HOSTS = {"files.printables.com", "media.printables.com"}
_ACCESS_COOKIE = "auth.access_token"
_COOKIES = {
    _ACCESS_COOKIE,
    "auth.access_token_exp",
    "auth.refresh_token",
    "auth.refresh_token_exp",
    "csrftoken",
}
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_LOGIN = "Printables login is needed. Run /web:login printables."
_TURNSTILE = "Printables requires Turnstile verification. Download the file on Printables."
_UNAVAILABLE = "Printables did not return a file."
_SEARCH = """
query PrintablesSearch($query: String!, $limit: Int, $offset: Int, $ordering: SearchChoicesEnum,
                       $categoryId: ID, $hasMake: Boolean, $licenses: [ID!],
                       $printerIds: [Int], $materialIds: [Int]) {
  searchPrints2(query: $query, limit: $limit, offset: $offset, ordering: $ordering,
                categoryId: $categoryId, hasMake: $hasMake, licenses: $licenses,
                printerIds: $printerIds, materialIds: $materialIds) {
    totalCount
    items {
      id name slug user { publicUsername } datePublished
      ratingAvg ratingCount likesCount downloadCount makesCount
    }
  }
}
"""
_COMMENTS = """
query PrintablesComments($id: ID!, $limit: Int, $offset: Int) {
  print(id: $id) { name commentCount }
  printComments(printId: $id, limit: $limit, offset: $offset) {
    author { publicUsername } created text
    replies { author { publicUsername } created text }
  }
}
"""
_QUERY = """
query PrintablesModel($id: ID!) {
  print(id: $id) {
    name
    description
    ratingAvg ratingCount likesCount downloadCount makesCount commentCount
    tags { name }
    user { publicUsername }
    images { filePath }
    stls { id name fileSize }
    gcodes {
      id name fileSize layerHeight nozzleDiameter printDuration
      material { name }
      printer { name }
      weight
    }
    slas { id name fileSize layerHeight printDuration usedMaterial printer { name } }
    otherFiles { id name fileSize }
  }
}
"""
_DOWNLOAD = """
mutation GetDownloadLink($id: ID!, $printId: ID!, $fileType: DownloadFileTypeEnum!) {
  getDownloadLink(id: $id, printId: $printId, fileType: $fileType, source: model_detail) {
    ok
    errors { messages }
    output { link }
  }
}
"""


def _entries(obj: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = obj.get(key)
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _label(value: Any) -> str:
    return inline(escape(value)) if isinstance(value, str) else ""


def _name(value: Any, key: str = "name") -> str:
    return _label(value.get(key)) if isinstance(value, dict) else ""


def _measure(value: Any, unit: str = "") -> str:
    if type(value) in (int, float) or isinstance(value, str):
        text = _label(str(value))
        if text:
            return f"{text} {unit}".strip()
    return ""


def _blocks(model: dict[str, Any]) -> list[Block]:
    blocks: list[Block] = []
    files: list[list[str]] = []
    settings: list[list[str]] = []
    for key in _FILE_TYPE:
        for entry in _entries(model, key):
            name = _name(entry)
            if not name:
                continue
            size = entry.get("fileSize")
            files.append([name, str(size) if type(size) is int and size >= 0 else ""])
            if key in ("gcodes", "slas"):
                cells = [
                    _name(entry.get("printer")),
                    _name(entry.get("material")),
                    _measure(entry.get("layerHeight"), "mm"),
                    _measure(entry.get("nozzleDiameter"), "mm"),
                    _measure(entry.get("weight"), "g"),
                    _measure(entry.get("usedMaterial"), "ml"),
                    _measure(entry.get("printDuration")),
                ]
                if any(cells):
                    settings.append([name, *cells])
    if files:
        blocks.append(Table("Files", ["File", "Size (bytes)"], files))
    if settings:
        blocks.append(
            Table(
                "Print settings",
                [
                    "File",
                    "Printer",
                    "Material",
                    "Layer height",
                    "Nozzle",
                    "Weight",
                    "Resin used",
                    "Print duration",
                ],
                settings,
            )
        )
    sources = {}
    for image in _entries(model, "images"):
        path = image.get("filePath")
        if isinstance(path, str) and (match := _IMAGE.fullmatch(path)):
            src = MEDIA + match[1]
            sources[src] = ImageItem(src)
    if sources:
        blocks.append(Images(list(sources.values())))
    return blocks


async def _download(ctx: RouteContext, print_id: str, file_id: str, file_type: str) -> LoadedFile:
    store = ctx.sessions
    if store is None:
        raise DownloadBlocked(_LOGIN)
    try:
        session = await ctx.load_session()
        if session is None or session.name != "printables" or not store.current(session):
            raise DownloadBlocked(_LOGIN)
        cookies = [
            cookie
            for cookie in request_cookies(API, store.cookies_for(session, API))
            if cookie["name"] in _COOKIES
        ]
        token = next((c["value"] for c in cookies if c["name"] == _ACCESS_COOKIE), "")
        if not _BEARER.fullmatch(token):
            raise DownloadBlocked(_LOGIN)
        ctx = replace(ctx, resolved=session)
        async with asyncio.timeout(ctx.timeout_s):
            body = await _download_file(ctx, print_id, file_id, file_type, cookies, token)
            store.accept(session)
    except SessionError:
        raise DownloadBlocked(_LOGIN) from None
    session_ref = weakref.ref(session)

    def authorized() -> bool:
        current = session_ref()
        return current is not None and store.current(current)

    return LoadedFile(body, authorized)


async def _download_file(
    ctx: RouteContext,
    print_id: str,
    file_id: str,
    file_type: str,
    cookies: Cookies,
    token: str,
) -> bytes:
    reply = await ctx.post_json(
        API,
        {
            "query": _DOWNLOAD,
            "variables": {"id": file_id, "printId": print_id, "fileType": file_type},
        },
        cookies=cookies,
        bearer_token=token,
    )
    if reply.cloudflare_challenge or reply.http_status in {403, 429, 503}:
        raise DownloadBlocked(_UNAVAILABLE)
    if cookies and reply.http_status == 401:
        ctx.reject_session()
        raise DownloadBlocked(_LOGIN)
    if reply.status != "ok" or not reply.raw:
        raise DownloadBlocked(_UNAVAILABLE)
    try:
        result = json.loads(reply.raw)["data"]["getDownloadLink"]
        if any(
            isinstance(messages := error.get("messages"), list)
            and "turnstile_verification_failed" in messages
            for error in _entries(result, "errors")
        ):
            raise DownloadBlocked(_TURNSTILE)
        url = result["output"]["link"] if result["ok"] is True else ""
        parts = urlparse(url) if isinstance(url, str) else None
    except ValueError, KeyError, TypeError, AttributeError, RecursionError:
        raise DownloadBlocked(_UNAVAILABLE) from None
    if not parts or parts.scheme != "https" or parts.netloc not in _FILE_HOSTS:
        raise DownloadBlocked(_UNAVAILABLE)
    ctx._check_session()
    file = await ctx.get(url, raw=True, follow_redirects=False, max_bytes=MAX_DOWNLOAD_BYTES)
    media = media_type(file.content_type)
    if (
        file.http_status == 200
        and file.status == "ok"
        and media not in {"text/html", "application/json", "application/xml", "text/xml"}
        and file.raw
    ):
        return file.raw
    raise DownloadBlocked(_UNAVAILABLE)


def _files(ctx: RouteContext, model: dict[str, Any], print_id: str) -> Discovery:
    from ..chains import RequestOpts

    # Resolve the login when the caller requests a file. The crawl retains no cookies.
    download = RouteContext(
        ctx.url,
        ctx.timeout_s,
        RequestOpts(),
        fetcher=ctx.fetcher,
        pacer=ctx.pacer,
        sessions=ctx.sessions,
        session="printables",
    )
    candidates = []
    for key, file_type in _FILE_TYPE.items():
        for entry in _entries(model, key):
            file_id = entry.get("id")
            if not isinstance(file_id, str) or not re.fullmatch(r"[0-9]+", file_id):
                continue
            original = entry.get("name")
            if not isinstance(original, str) or not original.strip():
                continue
            basename = original.replace("\\", "/").rsplit("/", 1)[-1]
            name = re.sub(r"[^\w.() -]", "_", basename).strip(" .")
            suffix = "." + name.rpartition(".")[2].lower() if "." in name else ""
            if name in {"", "-"} or len(name.encode()) > 160:
                name = "model" + (suffix if len(suffix) <= 12 else "")
            size = entry.get("fileSize")
            size = size if type(size) is int and size >= 0 else None
            item = PayloadItem(
                "", name, "linked", _MIME.get(suffix, "application/octet-stream"), size
            )
            candidates.append(
                Candidate(
                    item,
                    ctx.url,
                    binary=True,
                    load=partial(_download, download, print_id, file_id, file_type),
                )
            )
    return Discovery(tuple(candidates))


async def _request(
    ctx: RouteContext, query: str, variables: dict[str, Any], gaps: set[str]
) -> dict[str, Any] | RouteResult:
    reply = await ctx.post_json(API, {"query": query, "variables": variables})
    if reply.status == "blocked":
        return RouteResult("blocked", ctx.fetcher_id, reason="model API blocked")
    if reply.status != "ok" or not reply.raw:
        return RouteResult("failed", ctx.fetcher_id, reason="model API unavailable")
    try:
        payload = json.loads(reply.raw)
    except ValueError, UnicodeError:
        return RouteResult("failed", ctx.fetcher_id, reason="invalid model API response")
    if isinstance(payload, dict) and payload.get("errors"):
        gaps.add("GraphQL errors")
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return _missing(ctx, "missing model API data", gaps)
    return data


def _warnings(gaps: set[str]) -> list[str]:
    return ["Incomplete Printables response: " + ", ".join(sorted(gaps))] if gaps else []


def _missing(ctx: RouteContext, reason: str, gaps: set[str]) -> RouteResult:
    return RouteResult(
        "failed", ctx.fetcher_id, reason=reason, warnings=_warnings(gaps), no_cache=True
    )


def _count(obj: dict[str, Any], key: str, gaps: set[str]) -> int | None:
    value = obj.get(key)
    if type(value) is int and value >= 0:
        return value
    gaps.add(f"missing or invalid {key}")
    return None


def _stats(model: dict[str, Any], gaps: set[str], *, search: bool = False) -> str:
    rating = _measure(model.get("ratingAvg"))
    if re.fullmatch(r"[0-9]+\.[0-9]+", rating):
        rating = f"{float(rating):.2f}"
    count = _count(model, "ratingCount", gaps)
    fields = []
    if count == 0:
        fields.append("Rating: unrated (0)")
    elif count is not None:
        if not rating:
            gaps.add("missing ratingAvg")
        fields.append(f"Rating: {rating or 'unknown'} ({count})")
    for key, label in (
        ("likesCount", "Likes"),
        ("downloadCount", "Downloads"),
        ("makesCount", "Makes"),
        ("commentCount", "Comments"),
    ):
        if search and key == "commentCount":
            continue
        if (value := _count(model, key, gaps)) is not None:
            fields.append(f"{label}: {value}")
    return " | ".join(fields)


def _model_files(model: dict[str, Any]) -> tuple[ResourceFile, ...] | None:
    """Every file of the model, or None when the API left out a list or a file's name."""
    files = []
    for key in _FILE_TYPE:
        rows = model.get(key)
        if not isinstance(rows, list):
            return None
        for row in rows:
            entry = row if isinstance(row, dict) else {}
            file = resource_file("", entry.get("name"), "", entry.get("id"))
            if file is None:
                return None
            files.append(file)
    return tuple(files)


def _model_facts(model: dict[str, Any]) -> RouteFacts:
    files = _model_files(model)
    return facts(
        identity=model["name"],
        files=files,
        file_count=len(files) if files is not None else None,
        likes=_count(model, "likesCount", set()),
        downloads=_count(model, "downloadCount", set()),
        rating=_measure(model.get("ratingAvg")) if model.get("ratingCount") else None,
    )


def _paging(params: dict[str, list[str]], maximum_limit: int = 100) -> dict[str, Any]:
    def number(key: str, default: int, maximum: int) -> int:
        match params.get(key):
            case [value] if re.fullmatch(r"[0-9]{1,8}", value) and 1 <= int(value) <= maximum:
                del params[key]
                return int(value)
        return default

    limit = number("limit", 20, maximum_limit)
    return {"limit": limit, "offset": (number("page", 1, 1000000) - 1) * limit}


def _filters(params: dict[str, list[str]]) -> dict[str, Any]:
    variables = _paging(params)
    for key, values in list(params.items()):
        value = values[0] if len(values) == 1 else ""
        match key:
            case "ordering" | "sort" if (
                value
                in {
                    "latest",
                    "popular",
                    "best_match",
                    "rating",
                    "makes_count",
                }
                and "ordering" not in variables
            ):
                variables["ordering"] = value
            case "category" | "categoryId" if re.fullmatch(r"[0-9]+", value):
                variables["categoryId"] = value
            case "hasMake" if value.lower() in {"true", "false", "1", "0"}:
                variables[key] = value.lower() in {"true", "1"}
            case "licenses" | "printerIds" | "materialIds":
                ids = ",".join(values).split(",")
                if not all(re.fullmatch(r"[0-9]{1,9}", item) for item in ids):
                    continue
                variables[key] = [int(item) for item in ids]
            case _:
                continue
        del params[key]
    return variables


def _listing(
    ctx: RouteContext,
    title: str,
    lines: list[str],
    params: dict[str, list[str]],
    paging: dict[str, Any],
    more: bool,
    total: int | None,
    unit: str,
    gaps: set[str],
    evidence: RouteFacts,
) -> RouteResult:
    if not lines and total is not None and (paging["offset"] or total):
        if paging["offset"] and paging["offset"] >= total:
            gaps.add("page past the last result served by Printables")
        else:
            gaps.add(f"empty page despite a reported total of {total} {unit}")
    if total is not None and (total or not paging["offset"]):
        count = "10000+" if unit == "models" and total == 10000 else str(total)
        title += f" ({count} {unit})"
    if more:
        parts = urlparse(ctx.url)
        query = parse_qs(parts.query, keep_blank_values=True)
        query["page"] = [str(paging["offset"] // paging["limit"] + 2)]
        query["limit"] = [str(paging["limit"])]
        next_page = f"{SITE}{parts.path}?{urlencode(query, doseq=True)}"
        lines.append(f"[Next page]({next_page})")
        evidence = evidence | facts(next_page=next_page)
    return RouteResult(
        "ok",
        ctx.fetcher_id,
        title=title,
        markdown="\n\n".join([f"# {title}", *lines]) + "\n",
        warnings=_warnings(gaps)
        + [f"Unsupported Printables parameter: {_label(key)}" for key in params],
        no_cache=bool(gaps),
        final_url=ctx.url,
        evidence=evidence,
    )


async def _search(ctx: RouteContext) -> RouteResult:
    params = parse_qs(urlparse(ctx.url).query, keep_blank_values=True)
    query = params.pop("q", [""])[0].strip()
    if not query:
        return RouteResult("failed", ctx.fetcher_id, reason="missing search query")
    variables: dict[str, Any] = {"query": query, **_filters(params)}
    gaps: set[str] = set()
    data = await _request(ctx, _SEARCH, variables, gaps)
    if isinstance(data, RouteResult):
        return data
    result = data.get("searchPrints2")
    if not isinstance(result, dict):
        return _missing(ctx, "missing search results", gaps)
    lines = []
    found = []
    items = result.get("items")
    if not isinstance(items, list):
        gaps.add("missing search rows")
        items = []
    for item in items:
        if not isinstance(item, dict):
            gaps.add("invalid search row")
            continue
        model_id = item.get("id")
        if (
            not isinstance(model_id, str)
            or not model_id.isascii()
            or not model_id.isdigit()
            or not (name := _name(item))
        ):
            gaps.add("invalid search row")
            continue
        slug = item.get("slug")
        suffix = (
            f"-{slug}" if isinstance(slug, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", slug) else ""
        )
        found.append((item["name"], f"{SITE}/model/{model_id}{suffix}"))
        author = _name(item.get("user"), "publicUsername")
        date = _name(item, "datePublished")[:10]
        lines.append(
            f"## [{name}]({SITE}/model/{model_id}{suffix})\n\n"
            f"{author} | {date} | {_stats(item, gaps, search=True)}"
        )
    total = _count(result, "totalCount", gaps)
    return _listing(
        ctx,
        _label(query),
        lines,
        params,
        variables,
        bool(lines) and total is not None and variables["offset"] + variables["limit"] < total,
        total,
        "models",
        gaps,
        facts(
            entries=entries(found)
            if found or total == 0 and not gaps & {"missing search rows", "invalid search row"}
            else None,
            total=total if total != 10000 else None,  # the API stops counting there
        ),
    )


def _comment(entry: dict[str, Any], *, reply: bool = False) -> str:
    author = _name(entry.get("author"), "publicUsername") or "Unknown author"
    date = _name(entry, "created")[:10]
    text = _name(entry, "text") or "[No text]"
    heading = "Reply by " if reply else ""
    return f"**{heading}{author}** ({date})\n\n{text}"


async def _comments(ctx: RouteContext, model_id: str) -> RouteResult:
    params = parse_qs(urlparse(ctx.url).query, keep_blank_values=True)
    paging = _paging(params, maximum_limit=99)
    # The total includes replies. Page over top-level comments with one lookahead.
    limit = paging["limit"]
    gaps: set[str] = set()
    data = await _request(
        ctx, _COMMENTS, {"id": model_id, "offset": paging["offset"], "limit": limit + 1}, gaps
    )
    if isinstance(data, RouteResult):
        return data
    model = data.get("print")
    comments = data.get("printComments")
    if not isinstance(model, dict) and not comments:
        return _missing(ctx, "missing model comments", gaps)
    total = _count(model if isinstance(model, dict) else {}, "commentCount", gaps)
    if not isinstance(comments, list):
        gaps.add("missing comments")
        comments = []
    lines = []
    for entry in comments[:limit]:
        if not isinstance(entry, dict) or "text" not in entry:
            gaps.add("invalid comment")
            continue
        lines.append(_comment(entry))
        replies = entry.get("replies")
        if not isinstance(replies, list):
            gaps.add("missing replies")
            continue
        for reply in replies:
            if not isinstance(reply, dict) or "text" not in reply:
                gaps.add("invalid reply")
                continue
            lines.append(_comment(reply, reply=True))
    return _listing(
        ctx,
        _name(model) or f"Model {model_id}",
        lines,
        params,
        paging,
        len(comments) > limit,
        total,
        "comments",
        gaps,
        facts(identity=model.get("name") if isinstance(model, dict) else None, total=total),
    )


class PrintablesRoute:
    name = "printables"
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        parts = urlparse(url)
        if parts.hostname in {"printables.com", "www.printables.com"}:
            if parts.path in {"/search/models", "/search/models/"}:
                return f"{SITE}/search/models?{parts.query}"
            if match := _MODEL.fullmatch(parts.path):
                query = f"?{parts.query}" if match[2] == "/comments" and parts.query else ""
                return f"{SITE}/model/{match[1]}{match[2] or ''}{query}"
        return None

    async def run(self, ctx: RouteContext) -> RouteResult:
        if urlparse(ctx.url).path.rstrip("/") == "/search/models":
            return await _search(ctx)
        match = _MODEL.fullmatch(urlparse(ctx.url).path)
        if match is None:
            return RouteResult("failed", reason="invalid model path")
        if match[2] == "/comments":
            return await _comments(ctx, match[1])
        gaps: set[str] = set()
        data = await _request(ctx, _QUERY, {"id": match[1]}, gaps)
        if isinstance(data, RouteResult):
            return data
        model = data.get("print")
        if not isinstance(model, dict) or not (title := _name(model)):
            return _missing(ctx, "model API returned no model", gaps)

        author = _name(model.get("user"), "publicUsername")
        tags = [name for item in _entries(model, "tags") if (name := _name(item))]
        lines = [f"# {title}"]
        if author:
            lines.append(f"**Author:** {author}")
        if stats := _stats(model, gaps):
            lines.append(stats)
        if tags:
            lines.append(f"**Tags:** {', '.join(tags)}")
        description = model.get("description")
        if isinstance(description, str) and (markdown := to_markdown(description, SITE)):
            lines.append(markdown)
        return RouteResult(
            "ok",
            ctx.fetcher_id,
            title=title,
            markdown="\n\n".join(lines) + "\n",
            blocks=_blocks(model),
            final_url=ctx.url,
            warnings=_warnings(gaps),
            no_cache=bool(gaps),
            discovered=_files(ctx, model, match[1]),
            evidence=_model_facts(model),
        )
