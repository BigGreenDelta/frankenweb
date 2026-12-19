"""Shared fakes for the site route tests: a strict corpus replay, a session store, a context."""

import gzip
import json
from pathlib import Path

from frankenweb import chains
from frankenweb.engines.base import Cookies, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.routes.base import RouteContext, Session, SessionError

REPO = Path(__file__).resolve().parents[2]
CORPUS = REPO / "corpus" / "fixtures"
HERE = Path(__file__).resolve().parent / "fixtures"


def reply_for(status: int, ctype: str, body: bytes, url: str, final: str = "") -> EngineReply:
    """An EngineReply the way the http engine maps a status and a body."""
    final = final or url
    if ctype and not ctype.startswith(("text/", "application/xhtml", "application/xml")):
        return EngineReply("ok" if status < 400 else "failed", status, final, ctype, raw=body)
    st = (
        "not_found"
        if status in (404, 410)
        else "blocked"
        if status in (401, 403, 429, 503)
        else "failed"
        if status >= 400
        else "ok"
    )
    return EngineReply(
        st, status, final, ctype or "text/html", html=body.decode("utf-8", "replace")
    )


class Replay(FakeFetcher):
    """Serves a corpus case's recorded exchanges. A URL it has no record for is kept in
    unknown and answered 599, so a test can fail on any request the recording lacks."""

    def __init__(self, case_id: str, engine_id: str = "http-replay") -> None:
        super().__init__(engine_id)
        manifest = json.loads((CORPUS / case_id / "manifest.json").read_text())
        self.exchanges = {e["url"]: e for e in manifest["exchanges"]}
        self.case_id = case_id
        self.unknown: list[str] = []

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        self.calls.append(url)
        self.opts.append(opts)
        ex = self.exchanges.get(url)
        if ex is None:
            self.unknown.append(url)
            return EngineReply("failed", 599, url, "text/plain")
        body = (CORPUS / self.case_id / ex["body"]).read_bytes()
        if ex.get("stored") == "gzip":
            body = gzip.decompress(body)
        ctype = ex["headers"].get("content-type", "")
        return reply_for(ex["status"], ctype, body, url, ex.get("final_url") or "")


class Store:
    """A SessionStore fake. sessions: name -> Session, or an exception get() raises."""

    def __init__(
        self, sessions: dict[str, Session | Exception | None] | None = None, login: bool = True
    ) -> None:
        self.sessions = sessions or {}
        self.login = login
        self.asked: list[str] = []
        self.checked: list[Cookies] = []
        self.rejected: list[Session] = []

    def configured(self, name: str) -> bool:
        return name in self.sessions

    async def get(self, name: str) -> Session | None:
        self.asked.append(name)
        found = self.sessions.get(name)
        if isinstance(found, Exception):
            raise found
        return found

    def logged_in(self, name: str, cookies: Cookies) -> bool:
        self.checked.append(cookies)
        return self.login

    def cookies_for(self, session: Session, url: str) -> Cookies | None:
        return session.cookies

    def reject(self, session: Session) -> None:
        self.rejected.append(session)

    def current(self, session: Session) -> bool:
        return self.sessions.get(session.name) is session


def broken_store(why: str = "store locked") -> Store:
    return Store({"aliexpress": SessionError(why), "amazon": SessionError(why)})


def context(url: str, **kw) -> RouteContext:
    kw.setdefault("timeout_s", 5.0)
    kw.setdefault("opts", chains.RequestOpts())
    return RouteContext(url=url, **kw)
