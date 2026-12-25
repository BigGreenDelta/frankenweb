"""Logged-in site sessions, in memory only (plan 3.2, S2.3).

Other lanes import from here: Session, SessionError, SessionStore (the protocol a
route needs), OpSessionStore (the core's store) and the site specs.
"""

from .sites import SITES, SiteSpec, describe, has_login_cookie, login_expiry, site_cookies
from .store import (
    OpReader,
    OpSessionStore,
    Session,
    SessionError,
    SessionRef,
    SessionState,
    SessionStore,
    SessionUnknown,
    SessionUnreadable,
    refs_from,
    site_spec,
)

__all__ = [
    "SITES",
    "OpReader",
    "OpSessionStore",
    "Session",
    "SessionError",
    "SessionRef",
    "SessionState",
    "SessionStore",
    "SessionUnknown",
    "SessionUnreadable",
    "SiteSpec",
    "describe",
    "has_login_cookie",
    "login_expiry",
    "refs_from",
    "site_cookies",
    "site_spec",
]
