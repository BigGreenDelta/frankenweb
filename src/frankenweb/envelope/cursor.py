"""next_cursor: an opaque, stateless page pointer into a cached result (plan 8.4).

    fw1.<base64url of JSON [entry, cached_at, offset, sections]>.<checksum>

The checksum (12 hex digits of SHA-256 over the payload) catches a cursor that was
cut or mistyped; it is not a signature. No key: a per-process key would void every
cursor on a core restart, and a stored one would be a secret on disk. Call
authorize before cache access, using a key derived from the request.

Two kinds of failure, both explicit, never a silent refetch:

- BadCursor: not a cursor, or one made for another sections filter. Input error.
- CursorExpired: the entry it names is gone or was refetched (cached_at moved).
  The caller asks again without the cursor, or with fresh=true.
"""

import base64
import binascii
import hashlib
import json
import re

from .types import Cursor

PREFIX = "fw1"
MAX_LEN = 1024
# The cache key S2.3 passes as entry: a digest or a similar token. The charset keeps
# URLs, session names and cookie text out of a cursor the caller gets to see.
ENTRY = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


class CursorError(ValueError):
    pass


class BadCursor(CursorError):
    """Not a cursor this server made, or one made for other sections."""


class CursorExpired(CursorError):
    """The cached result the cursor pages through is gone or was refetched."""

    def __init__(self, why: str) -> None:
        super().__init__(f"cursor expired: {why}; ask again without cursor, or with fresh=true")


def _sum(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()[:12]


def sections_key(sections: tuple[str, ...] | None) -> str:
    """A short digest of a sections filter; "" when there is none."""
    if not sections:
        return ""
    return hashlib.sha256(json.dumps(list(sections)).encode()).hexdigest()[:12]


def encode(c: Cursor) -> str:
    if not ENTRY.fullmatch(c.entry):
        raise ValueError("cursor entry must be an opaque cache key ([A-Za-z0-9_.:-], 1-128)")
    if c.offset < 0:
        raise ValueError("cursor offset must not be negative")
    raw = json.dumps([c.entry, c.cached_at, c.offset, c.sections], separators=(",", ":"))
    payload = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    return f"{PREFIX}.{payload}.{_sum(payload)}"


def decode(text: str) -> Cursor:
    """The Cursor in a next_cursor string; BadCursor when it is not one."""
    bad = BadCursor("cursor is not a next_cursor from this server")
    if not isinstance(text, str) or len(text) > MAX_LEN:
        raise bad
    parts = text.split(".")
    if (
        len(parts) != 3
        or parts[0] != PREFIX
        or not re.fullmatch(r"[A-Za-z0-9_-]+", parts[1])
        or _sum(parts[1]) != parts[2]
    ):
        raise bad
    try:
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        entry, cached_at, offset, sections = json.loads(raw)
    except binascii.Error, UnicodeDecodeError, ValueError, TypeError:
        raise bad from None
    if not (
        isinstance(entry, str)
        and ENTRY.fullmatch(entry)
        and isinstance(cached_at, str)
        and cached_at.isascii()
        and isinstance(offset, int)
        and not isinstance(offset, bool)
        and offset >= 0
        and isinstance(sections, str)
        and sections.isascii()
    ):
        raise bad
    return Cursor(entry, cached_at, offset, sections)


def authorize(c: Cursor, request_key: str) -> None:
    """Before Cache.entry(c.entry, c.cached_at), check the independently derived key.

    Include the eligible session, route variant, OCR and wait options in request_key.
    Only the cache can validate the version. Pass the returned Hit.ref to render.
    """
    key, _, version = c.entry.partition(".")
    if key != request_key or not re.fullmatch(r"[0-9a-f]{16}", version):
        raise CursorExpired("the cached result it pages through is gone")


def check(c: Cursor, entry: str | None, cached_at: str | None, sections: str) -> None:
    """Raise unless c pages through this entry, as cached at cached_at, with these
    sections. entry None: the result was not read from the cache."""
    if entry is None or c.entry != entry:
        raise CursorExpired("the cached result it pages through is gone")
    if c.cached_at != (cached_at or ""):
        raise CursorExpired("the page was fetched again since")
    if c.sections != sections:
        raise BadCursor("cursor was made for other sections; ask with the same sections")
