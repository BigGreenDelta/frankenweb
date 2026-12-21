"""The fetch cache: whole envelopes before rendering, with per-domain keep times (plan 8.4).

Every fetch that returns a page (status ok or partial) is stored; blocked and error
results are not, so a declined paid step or a bot wall is never served for a day.
fresh=True skips the lookup and stores the new result.

Key: an opaque sha256 over the normalised URL and the options that change content:
the session actually applied (its random scope, never a cookie or anything read
from 1Password), route variant, ocr and the explicit wait. Format, fields, sections, max_chars and
cursor are not part of it: rendering happens after the cache (S2.4).

Keep times come from chains.toml [cache] (default_ttl_s and [[cache.rule]], first
matching rule wins), worked out at read time, so a TTL edit applies to stored
entries too. A ttl of 0 stores nothing for that host or type. Entries stay
readable by cursor (entry()) for CURSOR_GRACE_S past their keep time, never by a
plain lookup (get()).

Every put gives the entry a new random version. A cursor names the entry by its
ref, "<key>.<version>" (Hit.ref), so a replaced entry is never read through an old
cursor, even one stored in the same second; the check and the write each happen
under one lock.

The cache holds page content only: no cookies, tokens or session data, and no
per-request warnings. Size cap: [cache] max_bytes; expired entries go first, then
the least recently used. Folder 0700, file 0600. Any cache error is a miss.
"""

import datetime as dt
import fnmatch
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .chains import CacheRule, Chains
from .engines.base import PageWait
from .extraction import Intent
from .hosts import canonical_host, canonical_netloc, url_host

LOG = logging.getLogger("frankenweb.cache")
CURSOR_GRACE_S = 3600.0
CACHED_STATUSES = ("ok", "partial")
SWEEP_EVERY = 100  # puts between two sweeps when the cache is under its cap

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    key TEXT PRIMARY KEY,
    cached_at REAL NOT NULL,
    host TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    used_at REAL NOT NULL,
    version TEXT NOT NULL,
    body BLOB NOT NULL
);
"""
COLUMNS = ("key", "cached_at", "host", "content_type", "size", "used_at", "version", "body")


class EntryGone(LookupError):
    """A cursor's entry is gone or was replaced: ask again with fresh=true."""


def normalize_url(url: str) -> str:
    """Cache key part: scheme lower-cased, host canonical (hosts.canonical_host),
    the scheme's default port dropped, fragment dropped.

    A hash route (#/... or #!/...) is a different page of a single-page app, so it
    stays: /track#/results/A and /track#/results/B must not share an entry.
    """
    parts = urlsplit(url.strip())
    fragment = parts.fragment if parts.fragment.startswith(("/", "!/")) else ""
    return urlunsplit(
        (
            parts.scheme.lower(),
            canonical_netloc(parts.scheme, parts.netloc),
            parts.path or "/",
            parts.query,
            fragment,
        )
    )


def make_key(
    url: str,
    session: str = "",
    ocr: bool = False,
    wait: PageWait | None = None,
    cache_variant: str = "",
    *,
    keep_duplicates: bool = False,
    intent: Intent | None = None,
) -> str:
    """Opaque: nothing in it can be read back, and nothing secret goes into it."""
    parts = {
        "reading_revision": 16,
        "url": normalize_url(url),
        "session": session,
        "variant": cache_variant,
        "ocr": ocr,
        "wait": [wait.selector, wait.text, wait.ms] if wait and wait.explicit else None,
    }
    if keep_duplicates:
        # Older entries have already lost repeated paragraphs.
        parts["keep_duplicates"] = True
    if intent is not None:
        parts["intent"] = [intent.kind, list(intent.required)]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def media_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


def ttl_for(host: str, content_type: str, rules: tuple[CacheRule, ...], default_ttl_s: int) -> int:
    """The first rule whose every key matches (host globs, content-type globs) wins."""
    host, ctype = canonical_host(host), media_type(content_type)
    for rule in rules:
        if rule.match and not any(fnmatch.fnmatchcase(host, p.lower()) for p in rule.match):
            continue
        if rule.content_types and not any(
            fnmatch.fnmatchcase(ctype, p.lower()) for p in rule.content_types
        ):
            continue
        return rule.ttl_s
    return default_ttl_s


@dataclass
class Hit:
    key: str
    envelope: dict[str, Any]
    cached_at: str  # ISO, as the envelope says it
    expires_at: str
    age_s: float
    version: str = ""  # random per put
    attachment_targets: frozenset[str] = frozenset()

    @property
    def ref(self) -> str:
        """What a cursor carries to find this very entry again: Cache.entry(ref, ...)."""
        return f"{self.key}.{self.version}"


class Cache:
    def __init__(
        self,
        folder: Path,
        chains: Chains,
        clock: Callable[[], float] = time.time,
        grace_s: float = CURSOR_GRACE_S,
    ) -> None:
        self.rules = chains.cache_rules
        self.default_ttl_s = chains.cache_default_ttl_s
        self.max_bytes = chains.cache_max_bytes
        self.clock = clock
        self.grace_s = grace_s
        self.path = folder / "fetch.sqlite"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(folder, 0o700)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        os.chmod(self.path, 0o600)
        self._conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        cols = tuple(r[1] for r in self._conn.execute("PRAGMA table_info(entries)"))
        if cols and cols != COLUMNS:  # an older layout: a cache can always start empty
            self._conn.execute("DROP TABLE entries")
        self._conn.executescript(SCHEMA)
        self._lock = threading.Lock()
        self._puts = 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def ttl(self, host: str, content_type: str) -> int:
        return ttl_for(host, content_type, self.rules, self.default_ttl_s)

    def _hit(self, key: str, grace: float) -> Hit | None:
        with self._lock:  # one read: the version and the body belong together
            row = self._conn.execute(
                "SELECT cached_at, host, content_type, version, body FROM entries WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            cached_at, host, ctype, version, body = row
            expires = cached_at + self.ttl(host, ctype)
            now = self.clock()
            if now >= expires + grace:
                return None
            self._conn.execute("UPDATE entries SET used_at = ? WHERE key = ?", (now, key))
            self._conn.commit()
        envelope = json.loads(zlib.decompress(body))
        if not isinstance(envelope, dict) or envelope.get("cached_at") != iso(cached_at):
            return None
        targets = envelope.pop("_attachment_targets", [])
        if not isinstance(targets, list) or not all(isinstance(url, str) for url in targets):
            return None
        age = max(0.0, now - cached_at)
        return Hit(key, envelope, iso(cached_at), iso(expires), age, version, frozenset(targets))

    def get(self, key: str) -> Hit | None:
        """A live entry for this key, or None. Any error is a miss."""
        try:
            return self._hit(key, 0.0)
        except Exception as exc:  # noqa: BLE001 - a broken cache is a miss
            LOG.error("cache read failed: %s", type(exc).__name__)
            return None

    def discard(self, key: str) -> None:
        """Invalidate an older answer when a fresh route reports a stale session."""
        try:
            with self._lock, self._conn:
                self._conn.execute("DELETE FROM entries WHERE key = ?", (key,))
        except sqlite3.Error as exc:
            LOG.error("cache delete failed: %s", type(exc).__name__)

    def entry(self, ref: str, cached_at: str) -> Hit:
        """The entry a cursor names by its ref (Hit.ref), if it is still that very
        entry: same version, same cached_at. Raises EntryGone."""
        key, _, version = ref.partition(".")
        hit = None
        if version:
            try:
                hit = self._hit(key, self.grace_s)
            except Exception as exc:  # noqa: BLE001
                LOG.error("cache read failed: %s", type(exc).__name__)
        if hit is None or hit.version != version or hit.cached_at != cached_at:
            raise EntryGone("cursor expired: the cached page is gone; ask again with fresh=true")
        return hit

    def put(
        self,
        key: str,
        envelope: dict[str, Any],
        *,
        attachment_targets: frozenset[str] = frozenset(),
    ) -> Hit | None:
        """Store an envelope; None when it is not cached (status, ttl 0 or an error)."""
        if envelope.get("status") not in CACHED_STATUSES:
            return None
        host = url_host(str(envelope.get("url", "")))
        ctype = str(envelope.get("content_type", ""))
        ttl = self.ttl(host, ctype)
        if ttl <= 0:
            return None
        try:
            return self._put(key, envelope, host, ctype, ttl, attachment_targets)
        except Exception as exc:  # noqa: BLE001 - a broken cache stores nothing
            LOG.error("cache write failed: %s", type(exc).__name__)
            return None

    def _put(
        self,
        key: str,
        envelope: dict[str, Any],
        host: str,
        ctype: str,
        ttl: int,
        attachment_targets: frozenset[str],
    ) -> Hit | None:
        version = secrets.token_hex(8)
        with self._lock:
            now = self.clock()
            stored = dict(envelope, from_cache=False, cached_at=iso(now), expires_at=iso(now + ttl))
            record = dict(stored, _attachment_targets=sorted(attachment_targets))
            body = zlib.compress(json.dumps(record, ensure_ascii=False).encode())
            if len(body) > self.max_bytes:
                # It would push every other entry out and then itself: keep the rest.
                self._conn.execute("DELETE FROM entries WHERE key = ?", (key,))
                self._conn.commit()
                return None
            self._conn.execute(
                "INSERT OR REPLACE INTO entries (key, cached_at, host, content_type, size, used_at,"
                " version, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (key, now, host, ctype, len(body), now, version, body),
            )
            self._conn.commit()
            self._puts += 1
            (total,) = self._conn.execute("SELECT COALESCE(SUM(size), 0) FROM entries").fetchone()
        if total > self.max_bytes or self._puts % SWEEP_EVERY == 0:
            self.sweep()
        return Hit(key, stored, iso(now), iso(now + ttl), 0.0, version, attachment_targets)

    def sweep(self) -> None:
        """Drop entries past their keep time and cursor grace, then the least recently
        used ones until the cache fits max_bytes."""
        now = self.clock()
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, cached_at, host, content_type, size FROM entries ORDER BY used_at"
            ).fetchall()
            gone = [
                (k,)
                for k, at, host, ct, _size in rows
                if now >= at + self.ttl(host, ct) + self.grace_s
            ]
            self._conn.executemany("DELETE FROM entries WHERE key = ?", gone)
            dead = {k for (k,) in gone}
            total = sum(size for k, *_rest, size in rows if k not in dead)
            drop = []
            for k, *_rest, size in rows:
                if total <= self.max_bytes:
                    break
                if k not in dead:
                    drop.append((k,))
                    total -= size
            self._conn.executemany("DELETE FROM entries WHERE key = ?", drop)
            self._conn.commit()

    def size(self) -> int:
        with self._lock:
            (total,) = self._conn.execute("SELECT COALESCE(SUM(size), 0) FROM entries").fetchone()
        return int(total)
