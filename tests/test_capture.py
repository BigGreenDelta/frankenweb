"""Exercise desktop commands without launching a browser or a vault client."""

import argparse
import json
import os
import secrets
import subprocess
from pathlib import Path
from typing import Any

import pytest

from frankenweb import capture
from frankenweb.engines import capture as browser
from frankenweb.sessions import SITES

ARGS = ["--site", "amazon", "--vault", "Lab", "--item", "Books"]


def jar(marker: str) -> list[dict]:
    return [
        dict(name="at-acbuk", domain=".amazon.co.uk", value=marker),
        dict(name="x-acbuk", domain=".amazon.co.uk", value="dummy-x-acbuk"),
        dict(name="other", domain="amazon.co.uk.test", value="foreign"),
        dict(name="stale", domain=".amazon.co.uk", value="expired", expires=12),
    ]


@pytest.mark.parametrize("value", ["", "dummy-session"])
@pytest.mark.parametrize("domain", [".makerworld.com", "bambulab.com"])
def test_makerworld_capture_checks_the_login_cookie(value: str, domain: str) -> None:
    from frankenweb.sessions import has_login_cookie, site_cookies

    site = SITES["makerworld"]
    assert site.login_url == "https://makerworld.com/en"
    state = {
        "cookies": [
            dict(name="token", domain=domain, value=value),
            dict(name="token", domain="makerworld.com.example", value="foreign"),
            dict(name="cf_clearance", domain=".makerworld.com", value="guest"),
        ]
    }
    cookies = site_cookies(state, site)
    assert len(cookies) == 2
    assert has_login_cookie(cookies, site) is bool(value)


def test_amazon_capture_waits_for_both_uk_cookies() -> None:
    class Tab:
        jar = [
            dict(name="at-acbuk", domain=".amazon.co.uk", value="dummy"),
            dict(name="x-acbuk", domain=".amazon.com", value="foreign"),
        ]
        waits = 0

        def cookies(self) -> list[dict]:
            return self.jar

        def wait_for_timeout(self, delay: int) -> None:
            assert self.waits == 0
            self.waits += 1
            self.jar.append(dict(name="x-acbuk", domain=".amazon.co.uk", value="dummy"))

    tab = Tab()
    args = argparse.Namespace(timeout=10, completion_url=None, accept_unconfirmed=False)
    assert browser.wait(tab, tab, args, SITES["amazon"]) == tab.jar
    assert tab.waits == 1


@pytest.mark.parametrize("existing", [True, False])
def test_login(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], existing: bool
) -> None:
    marker = secrets.token_hex()
    monkeypatch.setattr(browser, "collect", lambda *_: jar(marker))
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", marker)
    monkeypatch.setattr(capture.hardening, "no_dumps", lambda: True)
    saved = []

    def run(argv: list[str], **kw: Any) -> Any:
        assert marker not in str(argv) and marker not in str(kw["env"])
        assert "--cache=false" in argv
        match argv[3:5]:
            case ["vault", "list"]:
                data = [dict(name="Lab")]
            case ["item", "list"]:
                data = [dict(title="Books", id="book")] if existing else []
            case ["item", "get"]:
                data = dict(
                    id="book",
                    fields=[
                        dict(label="storage_state", type="CONCEALED", id="f"),
                        dict(label="note", value="keep"),
                    ],
                )
            case ["item", action]:
                assert action == ("edit" if existing else "create")
                saved.append(json.loads(kw["input"]))
                data = dict(id="book")
            case _:
                pytest.fail("Unexpected call")
        return subprocess.CompletedProcess(argv, 0, json.dumps(data))

    monkeypatch.setattr(subprocess, "run", run)
    assert capture.login(["vaults"]) == 0
    assert capture.login(["items", "--vault", "Lab"]) == 0
    assert capture.login(ARGS) == 0
    output = str(capsys.readouterr())
    assert "op://Lab/book/storage_state" in output and marker not in output
    assert len(saved) == 1 and saved[0]["fields"][0]["type"] == "CONCEALED"
    state = json.loads(saved[0]["fields"][0]["value"])
    assert state["origins"] == []
    assert [c["name"] for c in state["cookies"]] == ["at-acbuk", "x-acbuk"]
    assert state["cookies"][0]["value"] == marker
    if existing:
        assert saved[0]["fields"][1]["value"] == "keep"
        assert saved[0]["fields"][0]["id"] == "f"


def test_pipe_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = secrets.token_hex()
    monkeypatch.setattr(browser, "collect", lambda *_: jar(marker))
    monkeypatch.setattr(capture.hardening, "no_dumps", lambda: True)
    base = ["--site", "amazon", "--output"]
    with (tmp_path / "empty").open("wb") as f:
        for target in ("fd:1", "fd:2", f"fd:{f.fileno()}", str(tmp_path / "never")):
            assert capture.capture([*base, target]) == 1
    assert (tmp_path / "empty").stat().st_size == 0 and not (tmp_path / "never").exists()
    r, w = os.pipe()
    with os.fdopen(w, "wb") as sink, os.fdopen(r, "rb") as source:
        assert capture.capture([*base, f"fd:{sink.fileno()}", "-v"]) == 0
        sink.close()
        state = json.load(source)
        assert [c["value"] for c in state["cookies"]] == [marker, "dummy-x-acbuk"]

    def fail(*args: Any, **kw: Any) -> None:
        raise RuntimeError(marker)

    monkeypatch.setattr(capture, "op", fail)
    capsys.readouterr()
    assert capture.login(["capture", *ARGS]) == 1
    assert capsys.readouterr().err == (
        "RuntimeError: Could not save the capture. "
        "Check the destination and desktop vault access.\n"
    )


def test_ebay_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    cookies = [
        dict(name="example", domain=f".{domain}", value="synthetic")
        for domain in ("ebay.co.uk", "ebay.com", "example.com")
    ]

    def collect(args: argparse.Namespace, site: capture.SiteSpec) -> list[dict]:
        assert site is SITES["ebay"]
        assert args.start_url == "https://www.ebay.co.uk/mye/myebay/summary"
        assert not args.accept_unconfirmed
        return cookies

    def save(vault: str, item: str, field: str, state: str, overwrite: bool) -> str:
        assert (vault, item, field, overwrite) == ("Lab", "eBay session", "storage_state", True)
        assert [c["domain"] for c in json.loads(state)["cookies"]] == [".ebay.co.uk", ".ebay.com"]
        return "op://Lab/example/storage_state"

    monkeypatch.setattr(browser, "collect", collect)
    monkeypatch.setattr(capture, "save", save)
    monkeypatch.setattr(capture.hardening, "no_dumps", lambda: True)
    assert (
        capture.login(["capture", "--site", "ebay", "--vault", "Lab", "--item", "eBay session"])
        == 0
    )


def test_login_browser_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from playwright.sync_api import Error

    def fail(*args: Any) -> None:
        raise Error("Executable doesn't exist. Private diagnostic: " + secrets.token_hex())

    monkeypatch.setattr(browser, "collect", fail)
    monkeypatch.setattr(capture.hardening, "no_dumps", lambda: True)
    assert capture.login(ARGS) == 1
    assert capsys.readouterr() == (
        "",
        "Error: Browser capture failed. Check the Playwright browser installation and access.\n",
    )


def test_playwright_login_timeout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    def fail(*args: Any) -> None:
        raise PlaywrightTimeoutError("Private navigation details")

    monkeypatch.setattr(browser, "collect", fail)
    monkeypatch.setattr(capture.hardening, "no_dumps", lambda: True)
    assert capture.login(ARGS) == 1
    assert capsys.readouterr().err == (
        "TimeoutError: Sign-in was not confirmed before the capture deadline.\n"
    )


def test_sister_domain_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = SITES["aliexpress"]
    now = 0

    class Tab:
        url = ""

        def cookies(self) -> list[dict]:
            d = spec.login_domain if self.url else spec.domains[-1]
            return [dict(name=spec.login_cookies[0][0], domain=d, value="yes")]

        def wait_for_timeout(self, ms: int) -> None:
            nonlocal now
            now += ms / 1000

        def goto(self, url: str, **kw: Any) -> None:
            assert url == spec.home_url
            self.url = url

    tab = Tab()
    monkeypatch.setattr(browser.time, "monotonic", lambda: now)
    args = argparse.Namespace(timeout=12, completion_url=None, accept_unconfirmed=False)
    assert browser.wait(tab, tab, args, spec)[0]["domain"] == spec.login_domain
    assert now >= 5
    args.completion_url = "missing"
    with pytest.raises(TimeoutError):
        browser.wait(tab, tab, args, spec)


@pytest.mark.parametrize("us_sign_in", ["carried", "separate", "never", "header"])
def test_ebay_waits_for_both_storefronts(monkeypatch: pytest.MonkeyPatch, us_sign_in: str) -> None:
    spec = SITES["ebay"]
    uk = "https://www.ebay.co.uk/mye/myebay/summary"
    us = "https://www.ebay.com/mye/myebay/summary"
    uk_sign_in = "https://signin.ebay.co.uk/ws/eBayISAPI.dll?SignIn"
    uk_account = "https://my.ebay.co.uk/account"
    now = 0.0
    cookies = [dict(name="cid", domain=f".{domain}", value="guest") for domain in spec.domains]
    probes = []
    disposed = []

    class Response:
        ok = True

        def __init__(self, url: str) -> None:
            self.url = url

        def dispose(self) -> None:
            disposed.append(self.url)

    class Tab:
        url = uk_sign_in

        @property
        def request(self) -> Any:
            return self

        def get(self, url: str, *, timeout: float) -> Response:
            assert 0 < timeout <= 7000
            probes.append(url)
            if url == uk or us_sign_in == "carried" or (us_sign_in == "separate" and now >= 5):
                return Response(url)
            return Response("https://signin.ebay.com/SignIn")

        def cookies(self, url: str | None = None) -> list[dict]:
            if url:
                return [cookie for cookie in cookies if cookie["domain"][1:] in url]
            return cookies

        def locator(self, selector: str) -> Any:
            assert "button#gh-ug" in selector
            assert 'header#gh a[href*="lgout=1" i]' in selector
            return self

        def count(self) -> int:
            return int(us_sign_in == "header" and self.url == us)

        def wait_for_timeout(self, ms: int) -> None:
            nonlocal now
            now += ms / 1000
            if self.url == uk_sign_in:
                self.url = uk_account

        def goto(self, url: str, **kw: Any) -> None:
            assert self.url == uk_account and probes == [uk]
            assert url == us
            self.url = url

    tab = Tab()
    monkeypatch.setattr(browser.time, "monotonic", lambda: now)
    args = argparse.Namespace(timeout=7, completion_url=None, accept_unconfirmed=False)
    if us_sign_in == "never":
        with pytest.raises(TimeoutError):
            browser.wait(tab, tab, args, spec)
    else:
        assert browser.wait(tab, tab, args, spec) == cookies
        assert tab.url == us
    assert probes == ([uk, us, us] if us_sign_in in {"separate", "never"} else [uk, us])
    assert len(disposed) == len(probes)


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://signin.ebay.co.uk/SignIn", True),
        ("https://signin.ebay.com/SignIn", True),
        ("https://www.ebay.co.uk/splashui/challenge", True),
        ("https://www.ebay.co.uk/mye/myebay/summary", False),
        ("https://example.com/mye/myebay/summary", True),
    ],
)
def test_ebay_probe_requires_account_page(url: str, ok: bool) -> None:
    response = argparse.Namespace(url=url, ok=ok, dispose=lambda: None)
    context = argparse.Namespace(request=argparse.Namespace(get=lambda *args, **kw: response))
    assert not browser.signed_in_page(context, SITES["ebay"].login_pages[0], "ebay.co.uk", 5000)


@pytest.mark.parametrize("manual", [False, True])
def test_ebay_enter_requires_explicit_flag(monkeypatch: pytest.MonkeyPatch, manual: bool) -> None:
    from playwright import sync_api

    class Driver:
        def __enter__(self) -> Any:
            self.chromium = self
            return self

        def __exit__(self, *args: Any) -> None: ...
        def launch(self, **kw: Any) -> Any:
            return self

        def new_context(self, **kw: Any) -> Any:
            return self

        def new_page(self) -> Any:
            return self

        def goto(self, url: str, **kw: Any) -> None:
            assert url == SITES["ebay"].login_url

        def close(self) -> None: ...
        def cookies(self) -> list[dict]:
            return []

    def enter(prompt: str) -> str:
        assert manual and "press Enter" in prompt
        return ""

    def wait(*args: Any) -> list[dict]:
        assert not manual
        return []

    monkeypatch.setattr(sync_api, "sync_playwright", Driver)
    monkeypatch.setattr("builtins.input", enter)
    monkeypatch.setattr(browser, "wait", wait)
    spec = SITES["ebay"]
    args = argparse.Namespace(
        cdp_url=None,
        headless=True,
        start_url=spec.login_url,
        completion_url=None,
        accept_unconfirmed=manual,
    )
    assert browser.collect(args, spec) == []


@pytest.mark.parametrize(
    ("override", "cache", "expected"),
    [
        (None, None, "/test-home/.cache/ms-playwright"),
        (None, "/test-cache", "/test-cache/ms-playwright"),
        ("/test-browsers", "/test-cache", "/test-browsers"),
        ("0", None, "0"),
    ],
)
def test_cdp(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    override: str | None,
    cache: str | None,
    expected: str,
) -> None:
    from playwright import sync_api

    for endpoint in ("http://browser.test:9222", "ws://user@localhost:9222/", "file:///"):
        with pytest.raises(ValueError):
            browser.local_endpoint(endpoint)
    marker = secrets.token_hex()
    monkeypatch.setenv("DEBUG", marker)
    monkeypatch.setenv("HOME", "/test-home")
    for name, value in (("PLAYWRIGHT_BROWSERS_PATH", override), ("XDG_CACHE_HOME", cache)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    class Driver:
        def __enter__(self) -> Any:
            assert marker not in str(os.environ)
            assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == expected
            assert Path(os.environ["XDG_CACHE_HOME"]).parent == Path("/dev/shm")
            self.chromium = self
            self.contexts = [self, self]
            self.pages = [marker]
            return self

        def __exit__(self, *args: Any) -> None: ...
        def connect_over_cdp(self, *args: Any, **kw: Any) -> Any:
            return self

        def cookies(self) -> list[dict]:
            return jar(marker)

    monkeypatch.setattr(sync_api, "sync_playwright", Driver)
    monkeypatch.setattr(capture.hardening, "no_dumps", lambda: True)
    base = ["--cdp-url", "http://127.0.0.1:9222"]
    assert capture.capture([*base, "--list-sessions"]) == 0
    assert "Context 1" in capsys.readouterr().out
    assert os.environ["DEBUG"] == marker
    opts = argparse.Namespace(
        cdp_url=base[1], cdp_session=None, select=False, list_sessions=False, completion_url=None
    )
    with pytest.raises(ValueError):
        browser.collect(opts, SITES["amazon"])
    opts.cdp_session = 1
    assert browser.collect(opts, SITES["amazon"]) == jar(marker)
    assert marker not in str(capsys.readouterr())


def test_guided_login_discovery(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(capture.hardening, "no_dumps", lambda: True)

    def list_names(*args: str) -> list[dict[str, str]]:
        match args:
            case ("vault", "list"):
                return [{"name": "Test Vault", "id": "vault-id"}]
            case ("item", "list", "--vault", "Test Vault"):
                return [{"title": "Shop Login", "id": "item-id"}]
            case _:
                pytest.fail(f"Unexpected discovery call {args}")

    monkeypatch.setattr(capture, "op", list_names)
    monkeypatch.setattr(browser, "collect", lambda *_: pytest.fail("Discovery opened a browser"))
    with pytest.raises(SystemExit) as help_exit:
        capture.login(["capture", "--help"])
    assert help_exit.value.code == 0
    assert "--site {" + ",".join(SITES) + "}" in capsys.readouterr().out

    assert capture.login(["vaults"]) == 0
    assert json.loads(capsys.readouterr().out) == ["Test Vault"]
    assert capture.login(["items", "--vault", "Test Vault"]) == 0
    assert json.loads(capsys.readouterr().out) == ["Shop Login"]


@pytest.mark.parametrize("new_vault", [False, True])
def test_guided_login_launch_arguments(monkeypatch: pytest.MonkeyPatch, new_vault: bool) -> None:
    def launch(args: argparse.Namespace) -> int:
        assert (args.action, args.site, args.vault, args.item) == (
            "capture",
            "amazon",
            "Test Vault",
            "Shop Login",
        )
        assert args.new_vault is new_vault
        assert not args.headless and not args.accept_unconfirmed
        return 0

    monkeypatch.setattr(capture, "run", launch)
    args = ["capture", "--site", "amazon", "--vault", "Test Vault", "--item", "Shop Login"]
    if new_vault:
        args.append("--new-vault")
    assert capture.login(args) == 0
