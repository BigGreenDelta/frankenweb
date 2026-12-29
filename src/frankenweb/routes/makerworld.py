"""Read public MakerWorld pages and resolve signed-in downloads."""

import json
import re
from email.message import Message
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from lxml.etree import ParserError
from lxml.html import fromstring

from ..engines.base import BrowserOpts, Cookies, EngineReply, ResponseMatch, request_cookies
from ..envelope import budget
from ..envelope.types import Block, PayloadItem
from ..extraction import entries, facts
from ..payloads import MAX_DOWNLOAD_BYTES, Candidate, media_type
from .base import Need, ResponseTooLarge, RouteContext, RouteResult, SessionError

_NAME = "makerworld-download"
_SITE = "makerworld"
_ORIGINS = {"makerworld.com", "www.makerworld.com"}
_CDN = {"makerworld.bblmw.com", "public-cdn.bblmw.com"}
_API = "/api/v1/design-service"
_ENDPOINT = re.compile(r"(?P<kind>design|instance)/(?P<id>[0-9]+)/(?P<action>model|f3mf)")
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_JSON_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,39}")
_LOGIN = "MakerWorld login is needed. Run /web:login makerworld."
_LOGIN_ERROR = "Please log in to download models."
_FILE_TYPES = {
    ".3mf": "model/3mf",
    ".stl": "model/stl",
    ".zip": "application/zip",
}


def _destination(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme == "https" and parts.netloc.lower() in _ORIGINS | _CDN:
        return parts.netloc.lower()
    return ""


def _download_credentials(url: str, cookies: Cookies | None) -> tuple[Cookies, str]:
    scoped = request_cookies(url, cookies)
    for cookie in cookies or []:
        if cookie["name"] != "token" or cookie["domain"].lower().lstrip(".") != "bambulab.com":
            continue
        value = cookie["value"]
        if _BEARER.fullmatch(value):
            # Keep the imported account cookie in its original domain. This
            # copy is used only for the current HTTPS MakerWorld request.
            scoped = [c for c in scoped if c["name"] != "token"]
            scoped.append(
                dict(name="token", value=value, domain=urlsplit(url).netloc, path="/", secure=True)
            )
            return scoped, value
    return scoped, ""


def _json(reply: EngineReply) -> object:
    media = media_type(reply.content_type)
    if not reply.raw or (media != "application/json" and not media.endswith("+json")):
        return None
    try:
        return json.loads(reply.raw)
    except ValueError, RecursionError:
        return None


def _link(reply: EngineReply, doc: object) -> tuple[str, str]:
    if reply.redirect_to:
        return reply.redirect_to, ""
    if not isinstance(doc, dict):
        return "", ""
    url, filename = doc.get("url"), doc.get("name")
    return (url if isinstance(url, str) else "", filename if isinstance(filename, str) else "")


def _diagnosis(reply: EngineReply, doc: object, credentials: Cookies) -> str:
    def safe(label: str) -> bool:
        return not any(cookie["value"] and cookie["value"] in label for cookie in credentials)

    media = media_type(reply.content_type)
    keys = (
        sorted(key for key in doc if _JSON_KEY.fullmatch(key) and safe(key))[:12]
        if isinstance(doc, dict)
        else []
    )
    return (
        f"(HTTP {reply.http_status or 'unavailable'}, content type "
        f"{media if media and safe(media) else 'unavailable'}, "
        f"JSON keys {', '.join(keys) or 'none'})"
    )


def _attachment(reply: EngineReply, hint: str, source: str) -> Candidate | None:
    body = reply.raw
    if not body or reply.http_status != 200:
        return None
    header = Message()
    header["Content-Disposition"] = reply.content_disposition
    name = (
        header.get_filename() or hint or unquote(urlsplit(reply.final_url).path.rsplit("/", 1)[-1])
    )
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^\w.() -]", "_", name).strip(" .")
    ext = "." + name.rpartition(".")[2].lower()
    media = media_type(reply.content_type)
    if body.startswith(b"PK\x03\x04"):
        ext = ext if ext in {".3mf", ".zip"} else ".zip" if media == "application/zip" else ".3mf"
    elif (len(body) >= 84 and 84 + 50 * int.from_bytes(body[80:84], "little") == len(body)) or (
        body.lstrip().startswith(b"solid ") and b"endsolid" in body[-1024:]
    ):
        ext = ".stl"
    else:
        return None
    if not name.lower().endswith(ext) or len(name) > 160:
        name = "model" + ext
    return Candidate(
        PayloadItem("", name, "observed", _FILE_TYPES[ext], len(body)), source, body, binary=True
    )


_MODEL = re.compile(r"/(?:[\w-]+/)?models/([0-9]+)(?:-[^/]*)?/?")
_REVIEWS = ResponseMatch(
    "/api/v1/comment-service/commentandrating", origin="https://makerworld.com"
)


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _props(html: str) -> dict[str, Any]:
    try:
        data = fromstring(html).xpath('string(//script[@id="__NEXT_DATA__"])')
        return _object(_object(_object(json.loads(data)).get("props")).get("pageProps"))
    except ValueError, ParserError, RecursionError:
        return {}


def _reviews(reply: EngineReply, model: str) -> dict[str, Any]:
    for response in reply.captured:
        if response.status != 200 or not _REVIEWS.matches_url(response.url):
            continue
        if parse_qs(urlsplit(response.url).query).get("designId") != [model]:
            continue
        try:
            data = _object(json.loads(response.body))
        except ValueError, RecursionError:
            continue
        if isinstance(data.get("hits"), list):
            return data
    return {}


def _rating(design: dict[str, Any]) -> str:
    # The feed includes ratings for profiles absent from the public profile list.
    profiles = design.get("instances")
    if not isinstance(profiles, list):
        return "Print profile rating unavailable"
    points = count = 0
    for profile in profiles:
        n = _count(_object(profile).get("ratingCount"))
        score = _count(_object(profile).get("ratingScoreTotal"))
        if n and score is not None and n <= score <= 5 * n:
            points += score
            count += n
    if not count:
        return "No ratings on listed print profiles"
    return f"Print profile rating {points / count:.2f}/5 ({count} ratings)"


def _review_line(row: dict[str, Any]) -> str:
    user = _object(row.get("user")) or _object(row.get("creator"))
    author = _text(user.get("name")) or _text(user.get("handle")) or "Unknown author"
    date = _text(row.get("createTime"))[:10]
    score = _count(row.get("score"))
    stars = f"{score}/5 stars" if score and score <= 5 else ""
    content = _text(row.get("content")) or _text(row.get("contentTranslated"))
    return "- " + " | ".join(filter(None, [author, date, stars, content]))


def _review(hit: object, model: str) -> str:
    item = _object(hit)
    row = _object(item.get("comment")) or _object(item.get("ratingItem"))
    if str(row.get("designId")) != model:
        return ""
    lines = [_review_line(row)]
    missing = _count(row.get("replyCount")) or 0
    replies = row.get("commentReply") or row.get("instRatingReply")
    if isinstance(replies, list):
        for reply in replies:
            if not isinstance(reply, dict) or str(reply.get("designId", model)) != model:
                continue
            if _text(reply.get("content")) or _text(reply.get("contentTranslated")):
                lines.append("  " + _review_line(reply))
                missing -= 1
    if missing > 0:
        noun = "reply" if missing == 1 else "replies"
        lines.append(f"  - {missing} {noun} not shown")
    return "\n".join(lines)


async def _model_page(ctx: RouteContext, model: str) -> RouteResult:
    failed = RouteResult(
        "failed",
        ctx.browser_id,
        reason="MakerWorld model did not load",
        warnings=["MakerWorld reviews did not load."],
        no_cache=True,
    )
    if not ctx.browser:
        return failed
    try:
        # End before the route's own deadline, so a slow page still reports its warning.
        reply = await ctx.run_page(
            BrowserOpts(timeout_s=ctx.timeout_s * 0.9, capture=(_REVIEWS,), capture_ms=6500),
            within_route_deadline=True,
        )
    except budget.LimitExceeded:
        raise
    except Exception:  # noqa: BLE001 - the chain still reads the page, with the warning
        return failed
    if reply.cloudflare_challenge or reply.http_status in (403, 429):
        return RouteResult("final", ctx.browser_id, block=True, reason="MakerWorld blocked access")
    props = _props(reply.html)
    design = _object(props.get("design"))
    if (
        reply.http_status != 200
        or _destination(reply.final_url) not in _ORIGINS
        or str(design.get("id")) != model
    ):
        return failed
    title = _text(design.get("title"))
    data = _reviews(reply, model)
    total = _count(props.get("commentAndInstRatingCount"))
    comments = _count(data.get("commentCount"))
    ratings = _count(data.get("ratingCount"))
    if comments is not None and ratings is not None:
        total = comments + ratings
    lines = [
        f"# {title}",
        _rating(design),
        "## Reviews & Ratings" + (f" ({total})" if total is not None else ""),
    ]
    if comments is not None and ratings is not None:
        lines.append(f"Comments {comments} | Ratings {ratings}")
    hits = data.get("hits", [])
    rows = [row for hit in hits if (row := _review(hit, model))]
    warnings = []
    if rows:
        available = _count(data.get("total"))
        lines.append(
            f"Showing {len(rows)} of {available} feed entries"
            if available is not None
            else f"Showing {len(rows)} feed entries"
        )
        lines.append("\n".join(rows))
    if len(rows) != len(hits) or (not rows and total != 0):
        warnings.append("MakerWorld reviews did not load in full.")
    blocks: list[Block] = []
    if ctx.convert:
        page = await ctx.convert(reply.html, reply.final_url)
        lines.append(page.markdown)
        blocks = list(page.blocks)
        warnings.extend(page.warnings)
    return RouteResult(
        "partial" if warnings else "ok",
        ctx.browser_id,
        title,
        "\n\n".join(lines),
        blocks=blocks,
        warnings=warnings,
        final_url=reply.final_url,
        no_cache=bool(warnings),
        evidence=facts(
            identity=title,
            licence=_text(design.get("license")),
            likes=_count(design.get("likeCount")),
            collects=_count(design.get("collectionCount")),
            downloads=_count(design.get("downloadCount")),
        ),
    )


_SEARCH = re.compile(r"/(?:[\w-]+/)?search/models/?")
_COUNTS = {
    "likeCount": "Likes",
    "collectionCount": "Collections",
    "downloadCount": "Downloads",
    "printCount": "Prints",
    "commentCount": "Comments and ratings",
    "boostCnt": "Boosts",
}


def _search_row(value: object) -> tuple[str, str, str] | None:
    """(title, link, Markdown line)"""
    item = _object(value)
    model = _count(item.get("id"))
    title = _text(item.get("title"))
    if not model or not title:
        return None
    creator = _object(item.get("designCreator"))
    designer = _text(creator.get("name")) or _text(creator.get("handle")) or "Unknown designer"
    counts = [
        f"{label} {n}" for key, label in _COUNTS.items() if (n := _count(item.get(key))) is not None
    ]
    url = f"https://makerworld.com/en/models/{model}"
    link = "[" + re.sub(r"([\\\[\]])", r"\\\1", title) + f"]({url})"
    return title, url, "- " + " | ".join([link, f"Designer {designer}", *counts])


async def _search_page(ctx: RouteContext) -> RouteResult:
    failed = RouteResult(
        "final", ctx.browser_id, reason="MakerWorld search results did not load", no_cache=True
    )
    if not ctx.browser:
        return failed
    reply = await ctx.run_page(BrowserOpts(timeout_s=ctx.timeout_s), within_route_deadline=True)
    if reply.cloudflare_challenge or reply.http_status in (403, 429):
        return RouteResult("final", ctx.browser_id, block=True, reason="MakerWorld blocked access")
    if (
        reply.http_status != 200
        or _destination(reply.final_url) not in _ORIGINS
        or not _SEARCH.fullmatch(urlsplit(reply.final_url).path)
    ):
        return failed
    props = _props(reply.html)
    designs = props.get("designs")
    total = _count(props.get("total"))
    if not isinstance(designs, list):
        return failed
    rows = [row for item in designs if (row := _search_row(item))]
    title = "MakerWorld model search"
    if not rows:
        if total != 0 or designs:
            return failed
        return RouteResult(
            "ok",
            ctx.browser_id,
            title,
            "No matching models.",
            final_url=reply.final_url,
            evidence=facts(entries=(), total=0),
        )
    actual = _text(_object(props.get("searchInstead")).get("actualQuery"))
    if actual:
        title += f" for {actual}"
    heading = f"# {title}"
    if total is not None:
        heading += f"\n\nShowing {len(rows)} of {total} results"
    partial = len(rows) != len(designs)
    return RouteResult(
        "partial" if partial else "ok",
        ctx.browser_id,
        title,
        heading + "\n\n" + "\n".join(line for _, _, line in rows),
        final_url=reply.final_url,
        evidence=facts(entries=entries((name, url) for name, url, _ in rows), total=total),
        warnings=["Some search results did not load."] if partial else [],
        no_cache=partial,
    )


class MakerWorldRoute:
    name = _NAME
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.netloc.lower() not in _ORIGINS or parts.scheme not in {"http", "https"}:
            return None
        if _MODEL.fullmatch(parts.path) or _SEARCH.fullmatch(parts.path):
            return parts._replace(scheme="https", netloc="makerworld.com").geturl()
        path = parts.path.removeprefix(_API).strip("/")
        endpoint = _ENDPOINT.fullmatch(path)
        if endpoint is None:
            return None
        kind, action = endpoint["kind"], endpoint["action"]
        if kind == "design" and action == "model":
            return f"https://{parts.netloc.lower()}{_API}/{path}"
        if (
            kind == "instance"
            and action == "f3mf"
            and parse_qs(parts.query, keep_blank_values=True).get("type") == ["download"]
        ):
            return f"https://{parts.netloc.lower()}{_API}/{path}?type=download"
        return None

    async def run(self, ctx: RouteContext) -> RouteResult:
        if match := _MODEL.fullmatch(urlsplit(ctx.url).path):
            return await _model_page(ctx, match[1])

        if _SEARCH.fullmatch(urlsplit(ctx.url).path):
            return await _search_page(ctx)

        def login_needed(reason: str = _LOGIN) -> RouteResult:
            return RouteResult("final", ctx.fetcher_id, block=True, reason=reason, no_cache=True)

        try:
            session = await ctx.load_session()
        except SessionError:
            return login_needed()
        if not session or session.name != _SITE or session.state != "logged_in" or not ctx.sessions:
            return login_needed()

        design_details = ctx.url.removesuffix("/model") if ctx.url.endswith("/model") else ""
        url, name = design_details or ctx.url, ""
        for _ in range(5):
            origin = _destination(url)
            cookies, bearer = [], ""
            if origin in _ORIGINS and url != design_details:
                cookies, bearer = _download_credentials(url, ctx.sessions.cookies_for(session, url))
                if not any(cookie["name"] == "token" and cookie["value"] for cookie in cookies):
                    return login_needed()
            try:
                reply = await ctx.get(
                    url,
                    raw=True,
                    cookies=cookies,
                    bearer_token=bearer,
                    follow_redirects=False,
                    max_bytes=MAX_DOWNLOAD_BYTES,
                )
            except ResponseTooLarge as exc:
                reason = "MakerWorld file exceeds the 100 MB download limit"
                if exc.content_length is not None:
                    reason += f" (reported size {exc.content_length:,} bytes)"
                return RouteResult("final", ctx.fetcher_id, reason=reason, no_cache=True)
            except SessionError:
                return login_needed()
            if not ctx.sessions.current(session):
                return login_needed()
            doc = _json(reply)
            if (
                cookies
                and isinstance(doc, dict)
                and doc.get("code") == 1
                and doc.get("error") == _LOGIN_ERROR
            ):
                ctx.reject_session()
                return login_needed(
                    f"MakerWorld: {_LOGIN_ERROR} {_diagnosis(reply, doc, session.cookies)} "
                    "The session may need a fresh import. Run /web:login makerworld."
                )
            if cookies and reply.http_status == 401 and not reply.cloudflare_challenge:
                ctx.reject_session()
                return login_needed(
                    f"MakerWorld returned HTTP {reply.http_status}. "
                    "The session may need a fresh import. Run /web:login makerworld."
                )
            if (
                reply.cloudflare_challenge
                or reply.status == "blocked"
                or reply.http_status in {403, 429, 503}
            ):
                suffix = f" (HTTP {reply.http_status})" if reply.http_status else ""
                return RouteResult(
                    "final",
                    ctx.fetcher_id,
                    reason="MakerWorld access blocked" + suffix,
                    block=True,
                    no_cache=True,
                )
            reason = (
                f"MakerWorld did not return a model file {_diagnosis(reply, doc, session.cookies)}"
            )
            if url == design_details:
                instance = doc.get("defaultInstanceId") if isinstance(doc, dict) else None
                if reply.http_status != 200 or type(instance) is not int or instance <= 0:
                    break
                url = f"https://{origin}{_API}/instance/{instance}/f3mf?type=download"
                continue
            if attachment := _attachment(reply, name, ctx.url):
                ctx.sessions.accept(session)
                return RouteResult(
                    "ok",
                    ctx.fetcher_id,
                    title="MakerWorld download",
                    content_type=attachment.item.content_type,
                    attachment=attachment,
                    no_cache=True,
                )
            link, filename = _link(reply, doc) if reply.status == "ok" else ("", "")
            if not link:
                break
            try:
                url = urljoin(url, link)
            except ValueError:
                break
            if not _destination(url):
                break
            name = filename or name
        return RouteResult("final", ctx.fetcher_id, reason=reason, no_cache=True)
