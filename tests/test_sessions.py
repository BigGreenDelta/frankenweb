import asyncio
import json
import time

import pytest

from frankenweb.logs import Redactor
from frankenweb.secrets import OpError, SessionLocked, TokenHolder
from frankenweb.sessions import (
    SITES,
    OpSessionStore,
    Session,
    SessionError,
    SessionStore,
    refs_from,
    site_cookies,
)
from frankenweb.sessions.sites import StorageStateError, has_login_cookie
from frankenweb.sessions.store import STARTUP_RETRY_DELAYS_S

CANARY = "canary-cookie-value-7f3a9c"


def state(login: bool = True, expires: float = -1) -> dict:
    cookies = [
        {"name": "xman_t", "value": CANARY, "domain": ".aliexpress.com", "path": "/"},
        {"name": "other", "value": "x" + CANARY, "domain": ".tracker.example", "path": "/"},
    ]
    if login:
        cookies.append(
            {"name": "_hvn_login", "value": "13", "domain": ".aliexpress.com", "expires": expires}
        )
    return {"cookies": cookies, "origins": [{"origin": "https://www.aliexpress.com"}]}


class Reader:
    def __init__(self, answer: bytes | Exception = b"", loaded: bool = True) -> None:
        self.answer = answer
        self._loaded = loaded
        self.reads: list[str] = []

    @property
    def loaded(self) -> bool:
        return self._loaded

    def read(self, ref: str) -> bytes:
        self.reads.append(ref)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _list(stub_op, vault: str) -> list:
    """TokenHolder.list_items (the Connect REST API) as the op-shaped stub sees it."""
    return json.loads(stub_op(["item", "list", "--vault", vault, "--format", "json"]))


def store(reader: Reader, clock=time.monotonic) -> OpSessionStore:
    refs = refs_from({"aliexpress": ("op://example-vault/aliexpress/state", ())})
    return OpSessionStore(refs, reader, clock=clock)


def test_get_keeps_only_the_sites_own_cookies_and_hides_them_in_repr():
    s = store(Reader(json.dumps(state()).encode()))
    assert isinstance(s, SessionStore)
    got = asyncio.run(s.get("aliexpress"))
    assert got is not None and got.state == "logged_in"
    assert {c["domain"] for c in got.cookies} == {".aliexpress.com"}
    assert CANARY not in repr(got) and CANARY not in str(got)
    assert CANARY not in json.dumps(s.status())


def test_an_unconfigured_session_is_none():
    s = store(Reader(json.dumps(state()).encode()))
    assert asyncio.run(s.get("amazon")) is None
    assert not s.configured("amazon") and s.configured("aliexpress")


def test_auto_discovers_only_at_startup_and_on_refresh(monkeypatch):
    holder = TokenHolder()
    now = 0.0
    calls: list[list[str]] = []
    saved = {name: spec for name, spec in SITES.items() if name != "amazon"}

    def stub_op(args: list[str], **_: object) -> bytes:
        calls.append(args)
        if args[:2] == ["item", "list"]:
            return json.dumps(
                [
                    {"title": f"{spec.title} session", "id": name, "vault": {"id": "vaultid"}}
                    for name, spec in saved.items()
                ]
                + [{"title": "Thingiverse API", "id": "other", "vault": {"id": "vaultid"}}]
            ).encode()
        assert args[:2] == ["read", "--no-newline"]
        vault, name, field = args[2].removeprefix("op://").split("/")
        assert vault == "vaultid" and name in saved and field == "storage_state"
        spec = saved[name]
        cookie, marker = spec.login_cookies[0] if spec.login_cookies else ("test", "")
        return json.dumps(
            {"cookies": [{"name": cookie, "domain": spec.login_domain, "value": marker + CANARY}]}
        ).encode()

    monkeypatch.setattr(holder, "run_op", stub_op)
    monkeypatch.setattr(holder, "list_items", lambda vault: _list(stub_op, vault))
    sessions = OpSessionStore({}, holder, clock=lambda: now, discover=True)

    async def exercise():
        nonlocal now
        assert await sessions.get("amazon") is None
        assert calls == []
        amazon_status = next(i for i in sessions.status() if i["site"] == "amazon")
        assert amazon_status["status"] == "unknown"
        startup = asyncio.create_task(sessions.discover_at_startup())
        await asyncio.sleep(0)
        assert not startup.done() and calls == []
        holder.set(b"test token")
        await startup
        loaded = await asyncio.gather(*(sessions.get(name) for name in SITES))
        assert {s.name for s in loaded if s and s.state == "logged_in"} == saved.keys()
        assert calls[0] == ["item", "list", "--vault", "web-sessions", "--format", "json"]
        assert len(calls) == 1 + len(saved)
        first = len(calls)  # one list and one read per saved site
        assert {"site": "amazon", "status": "not saved"} in sessions.status()
        assert all(i["status"] == "loaded" for i in sessions.status() if i["site"] in saved)
        assert CANARY not in json.dumps(sessions.status())

        saved["amazon"] = SITES["amazon"]
        now = 3600.0
        assert await sessions.get("amazon") is None
        assert len(calls) == first
        assert await sessions.refresh() == {"status": "refreshed"}
        assert await sessions.get("amazon")
        assert calls[-2:] == [
            ["item", "list", "--vault", "vaultid", "--format", "json"],
            ["read", "--no-newline", "op://vaultid/amazon/storage_state"],
        ]
        assert len(calls) == first + 2
        assert await sessions.refresh() == {"status": "rate_limited", "retry_after_s": 60}
        assert len(calls) == first + 2
        now += 60
        assert await sessions.refresh() == {"status": "refreshed"}
        amazon = await sessions.get("amazon")
        assert amazon is not None
        assert len(calls) == first + 4  # Re-read an overwritten item even with the same ID.
        holder.set(None)
        assert sessions.configured("amazon")
        assert not sessions.current(amazon)
        with pytest.raises(SessionError, match="session locked"):
            await sessions.get("amazon")
        holder.set(b"replacement token")
        reloaded = await sessions.get("amazon")
        assert reloaded is not None and reloaded.state == "logged_in"
        assert reloaded.cache_scope != amazon.cache_scope
        holder.set(b"new token without clearing first")
        assert not sessions.current(reloaded)
        replaced = await sessions.get("amazon")
        assert replaced is not None and replaced.cache_scope != reloaded.cache_scope
        assert (
            calls[first + 4 :]
            == [["read", "--no-newline", "op://vaultid/amazon/storage_state"]] * 2
        )

    asyncio.run(exercise())


@pytest.mark.parametrize("recover_at_startup", [True, False])
def test_failed_startup_discovery_retries_with_backoff(monkeypatch, recover_at_startup):
    holder = TokenHolder()
    holder.set(b"test token")
    calls = []
    delays = []
    list_args = ["item", "list", "--vault", "web-sessions", "--format", "json"]

    def stub_op(args, **_):
        calls.append(args)
        if len(calls) < (3 if recover_at_startup else 7):
            raise OSError("op unavailable")
        return b' [{"title":"Amazon session","id":"amazon","vault":{"id":"vaultid"}}]'

    async def stub_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(holder, "run_op", stub_op)
    monkeypatch.setattr(holder, "list_items", lambda vault: _list(stub_op, vault))
    monkeypatch.setattr(asyncio, "sleep", stub_sleep)
    sessions = OpSessionStore({}, holder, discover=True)

    async def exercise():
        await sessions.discover_at_startup()
        if recover_at_startup:
            assert delays == list(STARTUP_RETRY_DELAYS_S[:2])
            assert calls == [list_args] * 3
        else:
            # Connect stays down past the listed delays: the last delay repeats
            # until a read works, with no manual refresh.
            assert delays == [*STARTUP_RETRY_DELAYS_S, *STARTUP_RETRY_DELAYS_S[-1:] * 2]
            assert calls == [list_args] * 7
        assert sessions.configured("amazon")

    asyncio.run(exercise())


def test_explicit_site_sessions_do_not_discover(monkeypatch):
    holder = TokenHolder()
    holder.set(b"test token")
    ref = "op://example-vault/aliexpress/state"
    calls = []

    def stub_op(args, **_):
        calls.append(args)
        return json.dumps(state()).encode()

    monkeypatch.setattr(holder, "run_op", stub_op)
    monkeypatch.setattr(holder, "list_items", lambda vault: _list(stub_op, vault))
    sessions = OpSessionStore(refs_from({}, f"aliexpress={ref}"), holder)
    assert asyncio.run(sessions.get("aliexpress"))
    assert asyncio.run(sessions.get("amazon")) is None
    assert calls == [["read", "--no-newline", ref]]


def test_no_token_is_locked_and_forgets_what_memory_held():
    r = Reader(json.dumps(state()).encode())
    s = store(r)
    assert asyncio.run(s.get("aliexpress")) is not None
    r._loaded = False
    with pytest.raises(SessionError) as err:
        asyncio.run(s.get("aliexpress"))
    assert err.value.locked
    assert s._kept == {}
    r._loaded = True
    asyncio.run(s.get("aliexpress"))
    assert len(r.reads) == 2  # read again after the lock, not served from memory


def test_token_change_drops_cookies_and_rejects_an_inflight_read(monkeypatch):
    holder = TokenHolder()
    holder.set(b"first")
    refs = refs_from({"aliexpress": ("op://example-vault/aliexpress/state", ())})
    watch = Redactor()
    sessions = OpSessionStore(refs, holder, watch=watch)
    payload = json.dumps(state()).encode()
    monkeypatch.setattr(holder, "read", lambda ref, **_: payload)
    assert asyncio.run(sessions.get("aliexpress"))
    assert watch.scrub(CANARY) == "<secret>"
    holder.set(None)
    assert not sessions._kept and watch.scrub(CANARY) == CANARY

    def replace_token(ref: str, **_: object) -> bytes:
        holder.set(None)
        holder.set(b"replacement")
        return payload

    holder.set(b"second")
    monkeypatch.setattr(holder, "read", replace_token)
    with pytest.raises(SessionError, match="token changed"):
        asyncio.run(sessions.get("aliexpress"))
    assert not sessions._kept and watch.scrub(CANARY) == CANARY


def test_reader_locked_mid_call_is_locked():
    s = store(Reader(SessionLocked("session locked")))
    with pytest.raises(SessionError) as err:
        asyncio.run(s.get("aliexpress"))
    assert err.value.locked


def test_parallel_gets_read_once():
    r = Reader(json.dumps(state()).encode())
    s = store(r)

    async def both():
        return await asyncio.gather(s.get("aliexpress"), s.get("aliexpress"))

    a, b = asyncio.run(both())
    assert a is b and len(r.reads) == 1


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (OpError("op read failed: " + CANARY), "read failed"),
        (b"not json " + CANARY.encode(), "not a storage_state JSON"),
        (
            json.dumps(
                {"cookies": [{"name": "a", "value": CANARY, "domain": ".x.example"}]}
            ).encode(),
            "no AliExpress cookies",
        ),
        (
            json.dumps(
                {"cookies": [{"name": "a", "value": 5, "domain": ".aliexpress.com"}]}
            ).encode(),
            "cookie 0 has no name or value",
        ),
        (RuntimeError(CANARY), "RuntimeError"),
    ],
)
def test_errors_name_the_reason_never_the_value(answer, says):
    s = store(Reader(answer))
    with pytest.raises(SessionError) as err:
        asyncio.run(s.get("aliexpress"))
    assert says in str(err.value)
    assert CANARY not in str(err.value) and not err.value.locked


def test_a_session_without_a_live_login_is_expired():
    s = store(Reader(json.dumps(state(login=True, expires=1000)).encode()))
    got = asyncio.run(s.get("aliexpress"))
    assert got is not None and got.state == "expired" and "login cookie" in got.why
    s2 = store(Reader(json.dumps(state(login=False)).encode()))
    got2 = asyncio.run(s2.get("aliexpress"))
    assert got2 is not None and got2.state == "expired"


@pytest.mark.parametrize("answer", [OpError("missing item"), b"invalid storage state"])
def test_failed_read_waits_between_attempts_until_refresh_or_token_change(monkeypatch, answer):
    holder = TokenHolder()
    holder.set(b"first")
    now = 0.0
    calls = []

    def read(ref: str) -> bytes:
        calls.append((ref, now))
        if isinstance(answer, OpError):
            raise answer
        return answer

    monkeypatch.setattr(holder, "read", read)
    refs = refs_from({}, "aliexpress=op://test/ali/state,amazon=op://test/amazon/state")
    sessions = OpSessionStore(refs, holder, clock=lambda: now)

    async def exercise() -> None:
        nonlocal now
        for instant in (0, 1, 299, 300, 301):
            now = instant
            with pytest.raises(SessionError):
                await sessions.get("aliexpress")
        assert [instant for _, instant in calls] == [0, 300]
        with pytest.raises(SessionError):
            await sessions.get("amazon")
        assert calls[-1] == (refs["amazon"].ref, 301)
        assert await sessions.refresh() == {"status": "refreshed"}
        with pytest.raises(SessionError):
            await sessions.get("aliexpress")
        holder.set(b"second")
        with pytest.raises(SessionError):
            await sessions.get("aliexpress")
        assert [instant for _, instant in calls] == [0, 300, 301, 301, 301]

    asyncio.run(exercise())


@pytest.mark.parametrize("replacement_live", [True, False])
def test_rejected_session_retries_once_and_forgets_on_reference_change(replacement_live):
    name = "aliexpress"
    reader = Reader(json.dumps(state()).encode())
    sessions = store(reader)
    first = asyncio.run(sessions.get(name))
    assert first is not None
    sessions.reject(first)
    reader.answer = json.dumps(state(login=replacement_live)).encode()
    second = asyncio.run(sessions.get(name))
    assert second is not None and second is not first
    sessions.reject(first)
    assert asyncio.run(sessions.get(name)) is second
    if replacement_live:
        assert sessions.current(second)
        sessions.reject(second)
        assert not sessions.current(second)
    expired = asyncio.run(sessions.get(name))
    assert expired and expired.state == "expired" and len(reader.reads) == 2

    sessions.refs[name] = refs_from({name: ("op://example-vault/replacement/state", ())})[name]
    reader.answer = json.dumps(state()).encode()
    replaced = asyncio.run(sessions.get(name))
    assert replaced and replaced.state == "logged_in" and len(reader.reads) == 3


def test_login_expires_during_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = Reader(json.dumps(state(expires=101)).encode())
    sessions = store(reader)
    url = "https://www.aliexpress.com/"
    monkeypatch.setattr(time, "time", lambda: 100)
    first = asyncio.run(sessions.get("aliexpress"))
    assert first and sessions.cookies_for(first, url)
    monkeypatch.setattr(time, "time", lambda: 101)
    assert sessions.cookies_for(first, url) is None
    again = asyncio.run(sessions.get("aliexpress"))
    assert again and again.state == "expired"
    assert [c["name"] for c in again.cookies] == ["xman_t"]
    assert len(reader.reads) == 1


def test_logged_in_counts_the_main_domain_only():
    s = store(Reader(b""))
    on_us = [{"name": "_hvn_login", "value": "1", "domain": ".aliexpress.us", "expires": -1}]
    on_com = [{"name": "_hvn_login", "value": "1", "domain": ".aliexpress.com", "expires": -1}]
    assert not s.logged_in("aliexpress", on_us)
    assert s.logged_in("aliexpress", on_com)
    assert has_login_cookie(on_us, SITES["aliexpress"], any_domain=True)
    assert not s.logged_in("amazon", on_com)


@pytest.mark.parametrize(
    ("url", "sent"),
    [
        ("https://www.aliexpress.com/item/1.html", True),
        ("https://aliexpress.com/", True),
        ("https://de.aliexpress.us/x", True),
        ("https://evil-aliexpress.com/", False),
        ("https://aliexpress.com.evil.example/", False),
        ("https://www.amazon.co.uk/", False),
        ("not a url", False),
    ],
)
def test_cookies_go_only_to_the_sites_own_hosts(url, sent):
    s = store(Reader(b""))
    sess = Session(
        "aliexpress",
        "logged_in",
        [{"name": "_hvn_login", "domain": ".aliexpress.com", "value": CANARY}],
    )
    assert (s.cookies_for(sess, url) is not None) is sent


def test_refs_from_config_then_s1_env():
    refs = refs_from(
        {"shop": ("op://example-vault/shop/state", ("shop.example",))},
        "aliexpress=op://v/a/f; amazon=https://not-op ; nosuch=op://v/n/f",
    )
    assert set(refs) == {"shop", "aliexpress"}
    assert refs["shop"].spec.covers("www.shop.example")
    assert refs["aliexpress"].spec is SITES["aliexpress"]
    # config wins over the env for the same name
    refs = refs_from({"aliexpress": ("op://v/cfg/f", ())}, "aliexpress=op://v/env/f")
    assert refs["aliexpress"].ref == "op://v/cfg/f"


def test_refs_from_rejects_bad_entries():
    with pytest.raises(ValueError, match="op://"):
        refs_from({"aliexpress": ("https://x", ())})
    with pytest.raises(ValueError, match="give domains"):
        refs_from({"shop": ("op://v/i/f", ())})


def test_site_cookies_drops_local_storage_and_keeps_fields():
    got = site_cookies(state(), SITES["aliexpress"])
    assert all(
        set(c) <= {"name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite"}
        for c in got
    )
    with pytest.raises(StorageStateError):
        site_cookies([], SITES["aliexpress"])


class Watch:
    def __init__(self) -> None:
        self.held: dict[str, list[str]] = {}

    def hold(self, owner: str, values: list[str]) -> None:
        self.held[owner] = values

    def drop(self, owner: str) -> None:
        self.held.pop(owner, None)


def test_sweep_forgets_everything_once_the_token_is_cleared():
    r = Reader(json.dumps(state()).encode())
    w = Watch()
    refs = refs_from({"aliexpress": ("op://example-vault/aliexpress/state", ())})
    s = OpSessionStore(refs, r, watch=w)
    asyncio.run(s.get("aliexpress"))
    s.sweep()
    assert s._kept and CANARY in w.held["aliexpress"]  # control: the token is loaded
    r._loaded = False
    s.sweep()  # no read needed
    assert s._kept == {} and w.held == {}


def test_sweep_keeps_the_session_and_redaction_across_days():
    now = [100.0]
    r = Reader(json.dumps(state()).encode())
    w = Watch()
    refs = refs_from({"aliexpress": ("op://example-vault/aliexpress/state", ())})
    s = OpSessionStore(refs, r, clock=lambda: now[0], watch=w)
    original = asyncio.run(s.get("aliexpress"))
    for _ in range(48):
        now[0] += 3600
        s.sweep()
        assert asyncio.run(s.get("aliexpress")) is original
    assert len(r.reads) == 1 and CANARY in w.held["aliexpress"]


def test_refresh_reads_each_site_once_then_keeps_it():
    """A refresh follows a login just saved: each site is read once more, then the
    value read is kept in memory instead of re-read."""
    reader = Reader(json.dumps(state()).encode())
    s = store(reader)

    async def logged_in() -> bool:
        got = await s.get("aliexpress")
        return got is not None and got.state == "logged_in"

    async def exercise():
        assert await logged_in()
        assert (await s.refresh())["status"] == "refreshed"
        assert await logged_in()
        assert await logged_in()

    asyncio.run(exercise())
    assert len(reader.reads) == 2


def test_inventory_comes_from_the_connect_rest_api(monkeypatch):
    """The whole discovery path with a real TokenHolder: vaults, then items, over
    Connect's REST API; no op item list, no service account."""
    import httpx

    holder = TokenHolder({"FW_OP_CONNECT_HOST": "https://connect.example"})
    holder.set(b"connect-token")
    requests: list[str] = []

    def connect(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        assert request.headers["authorization"] == "Bearer connect-token"
        if request.url.path == "/v1/vaults":
            return httpx.Response(200, json=[{"id": "vaultid", "name": "web-sessions"}])
        assert request.url.path == "/v1/vaults/vaultid/items"
        return httpx.Response(
            200, json=[{"id": "aeitem", "title": "AliExpress session", "vault": {"id": "vaultid"}}]
        )

    holder.connect_transport = httpx.MockTransport(connect)
    ops: list[list[str]] = []

    def run_op(args: list[str]) -> bytes:
        ops.append(args)
        return json.dumps(state()).encode()

    monkeypatch.setattr(holder, "run_op", run_op)
    sessions = OpSessionStore({}, holder, discover=True)
    assert sessions.unlisted("aliexpress") == (
        "AliExpress session unknown: the session list has not been read yet"
    )

    async def exercise():
        assert await sessions.refresh() == {"status": "refreshed"}
        return await sessions.get("aliexpress")

    got = asyncio.run(exercise())
    assert got is not None and got.state == "logged_in"
    assert requests == ["/v1/vaults", "/v1/vaults/vaultid/items"]
    assert ops == [["read", "--no-newline", "op://vaultid/aeitem/storage_state"]]
    assert sessions.unlisted("aliexpress") == "" and sessions.unlisted("amazon") == ""
    assert {"site": "amazon", "status": "not saved"} in sessions.status()


def test_connect_down_leaves_the_inventory_unknown_with_the_reason():
    import httpx

    holder = TokenHolder({"FW_OP_CONNECT_HOST": "https://connect.example"})
    holder.set(b"connect-token")

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    holder.connect_transport = httpx.MockTransport(down)
    sessions = OpSessionStore({}, holder, discover=True)
    assert asyncio.run(sessions.refresh()) == {
        "status": "unavailable",
        "reason": "Connect request failed (ConnectError)",
    }
    why = "the session list could not be read (Connect request failed (ConnectError)); retrying"
    assert sessions.unlisted("aliexpress") == f"AliExpress session unknown: {why}"
    assert {"site": "aliexpress", "status": "unknown", "message": why} in sessions.status()


def test_any_inventory_failure_is_logged_and_reported_not_raised(monkeypatch, caplog):
    """A missing module (httpx was dev only) or any other error is a status with its
    type name, logged as a warning; it never escapes into the MCP call or kills the
    startup task. Only the status or type is logged, never a body or the token."""
    holder = TokenHolder({"FW_OP_CONNECT_HOST": "https://connect.example"})
    holder.set(b"connect-token-secret")

    def broken(vault: str) -> list:
        raise ModuleNotFoundError("No module named 'httpx'")

    monkeypatch.setattr(holder, "list_items", broken)
    sessions = OpSessionStore({}, holder, discover=True)
    with caplog.at_level("WARNING", logger="frankenweb.sessions.store"):
        result = asyncio.run(sessions.refresh())
    assert result == {"status": "unavailable", "reason": "ModuleNotFoundError"}
    assert [r.getMessage() for r in caplog.records] == [
        "session inventory unavailable: ModuleNotFoundError"
    ]
    assert "connect-token-secret" not in caplog.text
    assert "ModuleNotFoundError" in sessions.unlisted("aliexpress")


def test_status_says_when_no_token_is_loaded_yet():
    sessions = OpSessionStore({}, TokenHolder(), discover=True)
    item = next(i for i in sessions.status() if i["site"] == "aliexpress")
    assert item == {
        "site": "aliexpress",
        "status": "unknown",
        "message": "no 1Password Connect token loaded yet",
    }


def test_a_failed_read_names_connect_and_a_time_limit():
    for answer, why in (
        (OpError("op read timed out"), "the 1Password Connect read timed out"),
        (OpError("op read failed: [ERROR] secret diagnostic"), "the 1Password Connect read failed"),
    ):
        s = store(Reader(answer))
        with pytest.raises(SessionError) as err:
            asyncio.run(s.get("aliexpress"))
        assert str(err.value) == f"session aliexpress: {why}"
        assert "diagnostic" not in str(err.value)
