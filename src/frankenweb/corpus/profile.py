"""Per-operation evidence for the corpus item reads. Never serialized."""

from collections.abc import Callable
from dataclasses import replace

from ..chains import Attempt, ChainResult
from ..engines.base import BrowserOpts, Cookies, EngineReply, request_cookies
from ..envelope.types import Envelope
from ..routes import aliexpress
from ..sessions import OpSessionStore, Session


def matches(expected: Cookies, actual: Cookies) -> bool:
    """Compare complete jars, allowing driver defaults and session expiry normalization."""
    remaining = list(actual)
    for cookie in expected:
        fields = {k: v for k, v in cookie.items() if k != "expires"}
        for i, got in enumerate(remaining):
            if all(got.get(k) == v for k, v in fields.items()):
                remaining.pop(i)
                break
        else:
            return False
    return not remaining


class Profile:
    """One browser call, its fresh session, and the answer that reached the scorer."""

    def __init__(self, name: str, url: str) -> None:
        self.name = name
        self.url = url
        self.store: OpSessionStore | None = None
        self.session: Session | None = None
        self.expected: Cookies = []
        self.engine = ""
        self.observed = False
        self.reply: EngineReply | None = None
        self.snapshot: EngineReply | None = None
        self.applied = False

    def resolved(self, session: Session) -> None:
        if self.session is not None or session.name != self.name:
            raise ValueError("unexpected profile")
        self.session = session
        # Take an independent snapshot before the route prepares its options.
        self.expected = [dict(c) for c in request_cookies(self.url, session.cookies)]

    def current(self) -> bool:
        if self.name == "none":
            return self.store is None and self.session is None
        return bool(
            self.name == "aliexpress"
            and self.store
            and self.session
            and self.session.state == "logged_in"
            and self.store.current_scope(self.name, self.session.cache_scope)
            and aliexpress._login_marker(self.expected)
        )

    def watch(self, engine: str, url: str, opts: BrowserOpts) -> BrowserOpts:
        if self.engine or url != self.url or not self.current():
            raise ValueError("profile unavailable")
        self.engine = engine
        return replace(opts, observe=self.before)

    def before(self, url: str, cookies: Cookies) -> Callable[[EngineReply], None]:
        if (
            self.observed
            or url != self.url
            or not self.current()
            or not matches(aliexpress._with_region(self.expected), request_cookies(url, cookies))
        ):
            raise ValueError("unexpected browser context")
        self.observed = True

        def finish(reply: EngineReply) -> None:
            if self.reply is not None:
                raise ValueError("duplicate browser result")
            self.reply = reply
            self.snapshot = replace(reply, captured=list(reply.captured))

        return finish

    def returned(self, reply: EngineReply) -> None:
        self.applied = reply is self.reply and reply == self.snapshot

    def valid(
        self, generation: str, env: Envelope, res: ChainResult, attempts: list[Attempt]
    ) -> bool:
        return bool(
            self.applied
            and self.current()
            and not env.from_cache
            and not res.from_cache
            and env.engine
            and env.engine.generation == generation
            and env.engine.id == res.engine_id == self.engine
            and env.engine.step == res.step == f"route:{aliexpress.NAME}"
            and env.url == env.final_url == res.final_url == self.url
            and res.attempts is attempts
            and env.status == res.status
            and env.markdown == res.markdown
            and env.blocks == res.blocks
        )
