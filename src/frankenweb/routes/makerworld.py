"""Resolve signed-in MakerWorld model and print-profile downloads."""

import json
import re
from email.message import Message
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from ..engines.base import Cookies, EngineReply, request_cookies
from ..envelope.types import PayloadItem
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


class MakerWorldRoute:
    name = _NAME
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.netloc.lower() not in _ORIGINS or parts.scheme not in {"http", "https"}:
            return None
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
