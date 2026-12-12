"""Standalone route contract until the session store is installed."""

from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

from ..engines.base import Cookies

# logged_in: the session carries a login for the site. expired: it is configured
# but its login cookies ran out or sit on another domain.
type SessionState = Literal["logged_in", "expired"]


@dataclass(frozen=True)
class Session:
    """One site session, in memory. repr never shows a cookie."""

    name: str
    state: SessionState
    cookies: Cookies = field(default_factory=list, repr=False)
    why: str = ""  # why the state is not logged_in; never a cookie value


class SessionError(RuntimeError):
    """A configured session could not be read (store locked, op failed). The message
    names the reason only, never a cookie or a token."""


@runtime_checkable
class SessionStore(Protocol):
    """The session store S2.3 builds. Routes need only this."""

    def configured(self, name: str) -> bool:
        """True when a session of this name is set up (it may still be unreadable)."""
        ...

    async def get(self, name: str) -> Session | None:
        """The session, or None when none is configured. Raises SessionError when one is
        configured but cannot be read."""
        ...

    def logged_in(self, name: str, cookies: Cookies) -> bool:
        """True when these cookies (a browser context's, after a page load) still carry
        the site's login, on the site's own login domain."""
        ...

    def cookies_for(self, session: Session, url: str) -> Cookies | None:
        """Return cookies only when the session covers this URL."""
        ...
