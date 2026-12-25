"""The session store: site sessions read from 1Password, in memory only.

A session is named in chains.toml ([session.<name>] ref = "op://..."), and a
[[site]] rule or the caller (RequestOpts.session) picks it for a request. The store
reads the storage_state through the core's op path (secrets.TokenHolder.read: the
token reaches op only, never this process's environment, argv or a file), keeps
the site's own cookies in memory until refresh, token change, or rejection
by the site.

Nothing here writes to disk. A Session never shows a cookie in its repr, and every
error message names the reason only (never op's diagnostic).

Without a token the store raises SessionError(locked=True): the core then adds the
"session locked" warning and fetches logged out (plan 3.2).
"""

import asyncio
import hmac
import json
import logging
import math
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

from ..engines.base import Cookies
from ..secrets import OpError, SessionLocked, TokenHolder
from .sites import (
    SITES,
    SiteSpec,
    StorageStateError,
    describe,
    has_login_cookie,
    live_cookies,
    site_cookies,
)

# logged_in: the session carries a login for the site. expired: it is configured,
# but its login cookies ran out or sit on another domain.
type SessionState = Literal["logged_in", "expired"]

SESSION_VAULT = "web-sessions"
DISCOVERY_COOLDOWN_S = 60
READ_RETRY_S = 300
# Waits between failed inventory reads after start; the last one repeats until a
# read works, so the inventory comes back by itself when Connect does.
STARTUP_RETRY_DELAYS_S = (30, 60, 120, 300)

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Session:
    """One site session, in memory. repr never shows a cookie."""

    name: str
    state: SessionState
    cookies: Cookies = field(default_factory=list, repr=False)
    why: str = ""  # why the state is not logged_in; never a cookie value
    cache_scope: str = field(default="", repr=False, compare=False)


class SessionError(RuntimeError):
    """A configured session could not be read. locked: no 1Password Connect token is
    loaded. The message names the reason only, never a cookie or a token."""

    def __init__(self, message: str, locked: bool = False) -> None:
        super().__init__(message)
        self.locked = locked


class SessionUnreadable(SessionError):
    """A saved session exists, or may exist, but 1Password did not give it. Routes
    that must not answer logged out (AliExpress) fail fast on it."""


class SessionUnknown(SessionUnreadable):
    """Discovery is on but the session list could not be read: a saved login may
    exist."""


@runtime_checkable
class SessionStore(Protocol):
    """What routes and the core need from the session store."""

    def configured(self, name: str) -> bool:
        """True when a session of this name is set up (it may still be unreadable)."""
        ...

    async def get(self, name: str) -> Session | None:
        """The session, or None when none is configured. Raises SessionError when one
        is configured but cannot be read."""
        ...

    def logged_in(self, name: str, cookies: Cookies) -> bool:
        """True when these cookies still carry the site's login, on its login domain."""
        ...

    def cookies_for(self, session: Session, url: str) -> Cookies | None:
        """The session's cookies when url is on the site's own domains, else None."""
        ...

    def reject(self, session: Session) -> None:
        """Forget a session rejected by the site."""
        ...

    def accept(self, session: Session) -> None:
        """Restore the retry allowance after a signed-in response."""
        ...

    def current(self, session: Session) -> bool:
        """Whether the token, reference and cookies still authorize this read."""
        ...


class SecretWatch(Protocol):
    """Told which secret values are in memory, so logs can scrub them (logs.Redactor)."""

    def hold(self, owner: str, values: list[str]) -> None: ...

    def drop(self, owner: str) -> None: ...


class OpReader(Protocol):
    """The core's op path (secrets.TokenHolder)."""

    @property
    def loaded(self) -> bool: ...

    def read(self, ref: str) -> bytes: ...


@dataclass(frozen=True)
class SessionRef:
    """One configured session: a 1Password reference and the site it belongs to.
    The reference names where the secret lives; it is not a secret itself."""

    name: str
    ref: str
    spec: SiteSpec


def site_spec(name: str, domains: tuple[str, ...] = ()) -> SiteSpec:
    """The built-in site of this name, or a plain one for the given domains."""
    if name in SITES and not domains:
        return SITES[name]
    if not domains:
        raise ValueError(
            f"session {name!r}: not a built-in site ({', '.join(sorted(SITES))}); give domains"
        )
    base = SITES.get(name)
    if base is not None:
        return SiteSpec(
            base.name,
            base.title,
            base.login_url,
            domains,
            base.login_cookies,
            base.main_domain if base.main_domain in domains else "",
            base.home_url,
        )
    return SiteSpec(name, name, "", domains)


class OpSessionStore:
    """Sessions from 1Password through the core's op path."""

    def __init__(
        self,
        refs: Mapping[str, SessionRef],
        reader: OpReader,
        clock: Callable[[], float] = time.monotonic,
        watch: SecretWatch | None = None,
        *,
        discover: bool = False,
    ) -> None:
        self._explicit = dict(refs)
        self.refs = dict(refs)
        self.watch = watch
        self.reader = reader
        self.clock = clock
        self._kept: dict[str, Session] = {}
        self._rejected: dict[str, SessionRef] = {}
        self._failed: dict[str, tuple[SessionRef, float, str]] = {}
        self._lock = threading.Lock()
        self._reads: dict[str, asyncio.Lock] = {}
        self._generation = 0
        self._discover = discover
        self._discovery_lock = asyncio.Lock()
        self._next_discovery = float("-inf")
        self._vault_id = ""
        self._listed = False
        self._list_problem = ""  # why the last inventory failed; never a secret
        # Only the random scope reaches cache keys. The in-memory fingerprint
        # tracks the reference and live cookies that authorize that scope.
        self._key = secrets.token_bytes(32)
        self._identities: dict[str, tuple[SessionRef, bytes, str]] = {}
        self._owner = ""
        self._unsubscribe = (
            reader.on_change(self._token_changed) if isinstance(reader, TokenHolder) else None
        )

    def isolated(self) -> OpSessionStore:
        """A fresh store with independent jars, cache scopes and redaction ownership."""
        other = OpSessionStore(self.refs, self.reader, self.clock, self.watch)
        other._owner = f"probe:{secrets.token_hex(16)}:"
        return other

    def close(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        self.forget()

    def configured(self, name: str) -> bool:
        return name in self.refs

    def auto_site(self, name: str) -> bool:
        return self._discover and name in SITES and name not in self._explicit

    def unlisted(self, name: str) -> str:
        """Why a site's session is unknown: discovery is on, but the inventory has
        not been read, so a saved login may exist. Empty when the session is known
        (saved or not saved)."""
        if not self.auto_site(name) or name in self.refs or self._listed:
            return ""
        return f"{SITES[name].title} session unknown: {self._unlisted_why()}"

    def _unlisted_why(self) -> str:
        if self._list_problem:
            return f"the session list could not be read ({self._list_problem}); retrying"
        if not self.reader.loaded:
            return "no 1Password Connect token loaded yet"
        return "the session list has not been read yet"

    async def discover_now(self) -> None:
        """One inventory read on demand while the list is unknown (a request wants
        an automatic site). The refresh cooldown limits it to one read a minute."""
        if self._discover and not self._listed and self.reader.loaded:
            await self.refresh()

    async def discover_at_startup(self) -> None:
        """Wait for the launcher token, then read the inventory, retrying with
        backoff until a read works (the last delay repeats)."""
        reader = self.reader
        if not self._discover or not isinstance(reader, TokenHolder):
            return
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()

        def wake() -> None:
            loop.call_soon_threadsafe(ready.set)

        unsubscribe = reader.on_change(wake)
        try:
            failures = 0
            while True:
                while not reader.loaded:
                    await ready.wait()
                    ready.clear()
                result = await self.refresh(startup=True)
                if result["status"] == "refreshed":
                    return
                if result["status"] == "locked":
                    continue  # the token went away: wait for the next one
                delay = STARTUP_RETRY_DELAYS_S[min(failures, len(STARTUP_RETRY_DELAYS_S) - 1)]
                failures += 1
                await asyncio.sleep(delay)
        finally:
            unsubscribe()

    async def refresh(self, *, startup: bool = False) -> dict[str, str | int]:
        """Reload saved sites on request and discover their references in auto mode."""
        reader = self.reader
        if self._discover and not isinstance(reader, TokenHolder):
            return {"status": "disabled"}
        async with self._discovery_lock:
            with self._lock:
                if startup and self._listed:
                    return {"status": "refreshed"}
                now = self.clock()
                if not reader.loaded:
                    return {"status": "locked"}
                if not startup and now < self._next_discovery:
                    return {
                        "status": "rate_limited",
                        "retry_after_s": math.ceil(self._next_discovery - now),
                    }
                if not startup:
                    self._next_discovery = now + DISCOVERY_COOLDOWN_S
                if not self._discover:
                    self._forget_locked()
                    return {"status": "refreshed"}
                generation = self._generation
                vault = self._vault_id or SESSION_VAULT
            assert isinstance(reader, TokenHolder)
            try:
                items = await asyncio.to_thread(reader.list_items, vault)
            except Exception as exc:  # noqa: BLE001 - any failure is a status, never a crash
                return self._unavailable(
                    str(exc) if isinstance(exc, OpError) else type(exc).__name__
                )
            if not isinstance(items, list):
                return self._unavailable("the item list is not a list")
            refs = dict(self._explicit)
            sites = {f"{spec.title} session": spec for spec in SITES.values()}
            for item in items:
                if not isinstance(item, dict):
                    return self._unavailable("the item list holds a malformed item")
                title, item_id, location = item.get("title"), item.get("id"), item.get("vault")
                if not isinstance(title, str) or title not in sites:
                    continue
                if not isinstance(item_id, str) or not isinstance(location, dict):
                    return self._unavailable("the item list holds a malformed item")
                vault_id = location.get("id")
                if not isinstance(vault_id, str) or not item_id.isalnum() or not vault_id.isalnum():
                    return self._unavailable("the item list holds a malformed item")
                spec = sites[title]
                refs.setdefault(
                    spec.name,
                    SessionRef(spec.name, f"op://{vault_id}/{item_id}/storage_state", spec),
                )
                vault = vault_id
            with self._lock:
                if generation != self._generation or not reader.loaded:
                    return {"status": "unavailable"}
                # A save can overwrite the cookies in the same item.
                self._forget_locked()
                self.refs = refs
                self._listed = True
                self._list_problem = ""
                if vault != SESSION_VAULT:
                    self._vault_id = vault
            LOG.info("session inventory read: %d saved sites", len(refs.keys() - self._explicit))
            return {"status": "refreshed"}

    def _unavailable(self, problem: str) -> dict[str, str | int]:
        """Record and log why the inventory read failed: a status or an error type,
        never a body or a token."""
        self._list_problem = problem
        LOG.warning("session inventory unavailable: %s", problem)
        return {"status": "unavailable", "reason": problem}

    def _token_changed(self) -> None:
        with self._lock:
            # Keep inventory IDs so a token reload can resolve the same references.
            self._forget_locked()

    def forget(self) -> None:
        with self._lock:
            self._forget_locked()

    def _forget_locked(self) -> None:
        self._generation += 1
        self._identities.clear()
        for name in self._kept:
            self._unwatch(name)
        self._kept.clear()
        self._rejected.clear()
        self._failed.clear()

    def sweep(self) -> None:
        """Forget sessions when the token is cleared and drop expired cookies."""
        if not self.reader.loaded:
            self.forget()
            return
        with self._lock:
            for name in self._kept.keys() | self._rejected.keys():
                self._kept_session_locked(name)

    def reject(self, session: Session) -> None:
        with self._lock:
            # A late response can only invalidate the jar it actually used.
            name = session.name
            if self._kept.get(name) is session and session.state == "logged_in":
                entry = self._identities[name][0]
                del self._kept[name]
                self._identities.pop(name, None)
                self._unwatch(name)
                if self.refs.get(name) != entry:
                    return
                if self._rejected.get(name) == entry:
                    self._kept[name] = self._bind(entry, Session(name, "expired"))
                else:
                    self._rejected[name] = entry

    def accept(self, session: Session) -> None:
        with self._lock:
            name = session.name
            if (
                self._kept.get(name) is session
                and session.state == "logged_in"
                and self._rejected.get(name) == self.refs.get(name)
            ):
                self._rejected.pop(name, None)

    def _unwatch(self, name: str) -> None:
        if self.watch is not None:
            self.watch.drop(self._owner + name)

    def _bind(self, entry: SessionRef, session: Session) -> Session:
        fingerprint = hmac.digest(
            self._key, json.dumps(session.cookies, sort_keys=True).encode(), "sha256"
        )
        old = self._identities.get(entry.name)
        scope = old[2] if old and old[:2] == (entry, fingerprint) else secrets.token_hex(16)
        self._identities[entry.name] = (entry, fingerprint, scope)
        if self.watch is not None:
            self.watch.hold(self._owner + entry.name, [str(c["value"]) for c in session.cookies])
        return replace(session, cache_scope=scope)

    def current(self, session: Session) -> bool:
        """An in-flight request may outlive the token, reference or login."""
        with self._lock:
            identity = self._identities.get(session.name)
            return bool(
                identity
                and identity[0] == self.refs.get(session.name)
                and identity[2] == session.cache_scope
                and self.reader.loaded
                and len(live_cookies(session.cookies)) == len(session.cookies)
            )

    def _kept_session(self, name: str) -> Session | None:
        with self._lock:
            return self._kept_session_locked(name)

    def _kept_session_locked(self, name: str) -> Session | None:
        entry = self.refs.get(name)
        if self._rejected.get(name) != entry:
            self._rejected.pop(name, None)
        if (failed := self._failed.get(name)) and failed[0] != entry:
            self._failed.pop(name)
        session = self._kept.get(name)
        if session is None:
            return None
        if entry is None or self._identities[name][0] != entry:
            del self._kept[name]
            self._identities.pop(name, None)
            self._unwatch(name)
            return None
        live = live_cookies(session.cookies)
        if len(live) != len(session.cookies):
            session = self._bind(entry, self._session(entry, live))
            self._kept[name] = session
        return session

    async def get(self, name: str) -> Session | None:
        if name not in self.refs:
            self._kept_session(name)
            return None
        lock = self._reads.setdefault(name, asyncio.Lock())
        async with lock:  # serialize refreshes and readers of this name
            entry = self.refs.get(name)
            if entry is None:
                return None
            if not self.reader.loaded:
                self.forget()
                raise SessionError("session locked: no 1Password Connect token loaded", locked=True)
            if (kept := self._kept_session(name)) is not None:
                return kept
            with self._lock:
                generation = self._generation
                if (failed := self._failed.get(name)) and failed[0] == entry:
                    if self.clock() < failed[1]:
                        raise SessionUnreadable(failed[2])
                    self._failed.pop(name)
            try:
                session = await asyncio.to_thread(self._read, entry)
            except SessionError as exc:
                with self._lock:
                    if generation != self._generation or self.refs.get(name) != entry:
                        raise
                    if self._rejected.get(name) != entry:
                        if not exc.locked:
                            self._failed[name] = (entry, self.clock() + READ_RETRY_S, str(exc))
                        raise
                session = Session(name, "expired")
            except asyncio.CancelledError:
                # The worker thread may already have spent the one retry.
                with self._lock:
                    if (
                        generation == self._generation
                        and self._rejected.get(name) == entry
                        and self.refs.get(name) == entry
                    ):
                        self._kept[name] = self._bind(entry, Session(name, "expired"))
                raise
            with self._lock:
                if (
                    generation != self._generation
                    or not self.reader.loaded
                    or self.refs.get(name) != entry
                ):
                    raise SessionError(
                        "session locked: reference or token changed during read", locked=True
                    )
                session = self._bind(entry, session)
                self._kept[name] = session
            return session

    def _read(self, entry: SessionRef) -> Session:
        try:
            raw = self.reader.read(entry.ref)
        except SessionLocked:
            raise SessionError(
                "session locked: no 1Password Connect token loaded", locked=True
            ) from None
        except OpError as exc:
            # A time limit is worth naming; op's own diagnostic stays out.
            why = "timed out" if str(exc).endswith("timed out") else "failed"
            raise SessionUnreadable(
                f"session {entry.name}: the 1Password Connect read {why}"
            ) from None
        except Exception as exc:  # noqa: BLE001 - name the type only
            raise SessionUnreadable(f"session {entry.name}: {type(exc).__name__}") from None
        try:
            state = json.loads(raw)
        except ValueError:
            raise SessionUnreadable(f"session {entry.name}: not a storage_state JSON") from None
        try:
            cookies = site_cookies(state, entry.spec)
        except StorageStateError as exc:
            raise SessionUnreadable(f"session {entry.name}: {exc}") from None
        return self._session(entry, live_cookies(cookies))

    def _session(self, entry: SessionRef, cookies: Cookies) -> Session:
        if cookies and (not entry.spec.login_cookies or has_login_cookie(cookies, entry.spec)):
            return Session(entry.name, "logged_in", cookies)
        return Session(entry.name, "expired", cookies, f"no live {entry.spec.title} login cookie")

    def expired_warning(self, name: str) -> str:
        with self._lock:
            session = self._kept_session_locked(name)
            if session is None or session.state != "expired":
                return ""
            title = self._identities[name][0].spec.title
        return f"{title} login expired: run /web:login {name} to sign in again"

    def logged_in(self, name: str, cookies: Cookies) -> bool:
        entry = self.refs.get(name)
        if entry is None:
            return False
        return bool(live_cookies(cookies)) and (
            not entry.spec.login_cookies or has_login_cookie(cookies, entry.spec)
        )

    def cookies_for(self, session: Session, url: str) -> Cookies | None:
        entry = self.refs.get(session.name)
        if entry is None:
            return None
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            return None
        if not host or not entry.spec.covers(host) or session.state != "logged_in":
            return None
        live = live_cookies(session.cookies)
        return live if self.logged_in(session.name, live) else None

    def current_scope(self, name: str, scope: str) -> bool:
        """Check a deferred answer without keeping its cookies alive."""
        session = self._kept_session(name)
        return bool(session and scope and session.cache_scope == scope and self.current(session))

    async def verify(self, name: str) -> list[dict[str, object]]:
        """Read only the named session after an accepted MCP refresh."""
        try:
            await self.get(name)
        except SessionError:
            report = self.status()
            for item in report:
                if item["site"] == name and item["status"] == "saved":
                    item["status"] = "failed"
            return report
        return self.status()

    def status(self) -> list[dict[str, object]]:
        """Non-secret: every configured session, its reference and what memory holds
        (counts and dates only)."""
        out: list[dict[str, object]] = []
        for name, entry in sorted(self.refs.items()):
            item: dict[str, object] = {"site": name, "ref": entry.ref}
            kept = self._kept_session(name)
            if kept is not None:
                item.update(state=kept.state, **describe(kept.cookies, entry.spec))
                item["status"] = "loaded" if kept.state == "logged_in" else "expired"
                if kept.state == "expired":
                    item["message"] = f"Login expired: run /web:login {name}"
            else:
                item["status"] = "saved"
            out.append(item)
        if self._discover:
            why = "" if self._listed else self._unlisted_why()
            for name in SITES.keys() - self.refs.keys():
                if self._listed:
                    out.append({"site": name, "status": "not saved"})
                else:
                    out.append({"site": name, "status": "unknown", "message": why})
        return sorted(out, key=lambda item: str(item["site"]))


def refs_from(
    table: Mapping[str, tuple[str, tuple[str, ...]]], env_value: str = ""
) -> dict[str, SessionRef]:
    """Configured sessions: chains [session.<name>] tables as {name: (ref, domains)},
    then S1's SITE_SESSIONS (site=op://..., comma or semicolon separated) for built-in
    sites the tables do not name. Raises ValueError on a bad entry."""
    out: dict[str, SessionRef] = {}
    for name, (ref, domains) in table.items():
        if not ref.startswith("op://"):
            raise ValueError(f"session.{name}.ref must be an op:// reference")
        out[name] = SessionRef(name, ref, site_spec(name, tuple(d.lower() for d in domains)))
    for part in env_value.replace(";", ",").split(","):
        name, sep, ref = part.partition("=")
        name, ref = name.strip().lower(), ref.strip()
        if sep and name in SITES and name not in out and ref.startswith("op://"):
            out[name] = SessionRef(name, ref, SITES[name])
    return out
