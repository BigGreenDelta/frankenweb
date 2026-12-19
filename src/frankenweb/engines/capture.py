"""Manual capture on the operator's desktop. Never used by a Core process."""

import argparse
import ipaddress
import os
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import regex

from ..hosts import url_host
from ..sessions import SiteSpec, has_login_cookie
from ..sessions.sites import has_capture_login

type Cookies = list[dict[str, Any]]


def signed_in_page(context: Any, url: str, domain: str, timeout: float) -> bool:
    from playwright.sync_api import Error

    # The browser context's request client shares its cookies and follows redirects
    # without navigating the tab or depending on the page's CORS policy.
    try:
        response = context.request.get(url, timeout=timeout)
    except Error:
        return False
    try:
        host = url_host(response.url)
        return (
            response.ok
            and (host == domain or host.endswith("." + domain))
            and host != "signin." + domain
            and urlsplit(response.url).path.rstrip("/") == urlsplit(url).path
        )
    finally:
        response.dispose()


def wait_for_storefronts(context: Any, page: Any, site: SiteSpec, deadline: float) -> Cookies:
    for index, url in enumerate(site.login_pages):
        domain = url_host(url).removeprefix("www.")
        if index:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            page.goto(url, wait_until="domcontentloaded", timeout=remaining * 1000)
            print(f"Sign in on {domain} if prompted.", flush=True)
        next_probe = 0.0
        while (now := time.monotonic()) < deadline:
            host = url_host(page.url)
            if (
                (host == domain or host.endswith("." + domain))
                and host != "signin." + domain
                and context.cookies(url)
            ):
                if now >= next_probe:
                    next_probe = now + 5
                    if signed_in_page(context, url, domain, min(5, deadline - now) * 1000):
                        break
                if page.locator(site.login_selector).count():
                    break
            else:
                next_probe = 0.0
            page.wait_for_timeout(max(0, min(500, (deadline - time.monotonic()) * 1000)))
        else:
            raise TimeoutError
    if not all(context.cookies(url) for url in site.login_pages):
        raise TimeoutError
    return context.cookies()


def wait(context: Any, page: Any, args: argparse.Namespace, site: SiteSpec) -> Cookies:
    deadline = time.monotonic() + args.timeout
    if site.login_pages and not args.completion_url:
        return wait_for_storefronts(context, page, site, deadline)
    done = regex.compile(args.completion_url) if args.completion_url else None
    sister = None
    visited = False
    while time.monotonic() < deadline:
        jar = context.cookies()
        if done:
            if done.search(page.url, timeout=0.05):
                return jar
        elif has_capture_login(jar, site):
            return jar
        elif (
            site.home_url
            and not visited
            and not has_login_cookie(jar, site)
            and has_login_cookie(jar, site, any_domain=True)
        ):
            sister = sister or time.monotonic()
            if time.monotonic() - sister >= 5:
                visited = True
                page.goto(site.home_url, wait_until="domcontentloaded")
        page.wait_for_timeout(500)
    if args.accept_unconfirmed:
        return context.cookies()
    raise TimeoutError


def local_endpoint(value: str) -> None:
    url = urlsplit(value)
    host = url.hostname or ""
    if (
        url.scheme not in ("http", "ws")
        or url.username is not None
        or url.query
        or url.fragment
        or not url.port
        or (host != "localhost" and not ipaddress.ip_address(host).is_loopback)
    ):
        raise ValueError("Expected local browser")


def collect(args: argparse.Namespace, site: SiteSpec | None) -> Cookies | None:
    from playwright.sync_api import sync_playwright

    if args.cdp_url:
        local_endpoint(args.cdp_url)
    # This is a standalone CLI. The driver must not inherit credentials,
    # debug flags, recording options or a disk-backed temporary directory.
    keep = {
        "HOME",
        "PATH",
        "LANG",
        "DISPLAY",
        "XAUTHORITY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "PLAYWRIGHT_BROWSERS_PATH",
    }
    env = {k: v for k, v in os.environ.items() if k in keep}
    with driver_env(env), sync_playwright() as pw:
        if args.cdp_url:
            browser = pw.chromium.connect_over_cdp(args.cdp_url, timeout=10000)
            contexts = browser.contexts
            if args.list_sessions or args.select:
                for n, c in enumerate(contexts):
                    print(f"Context {n} has {len(c.pages)} tabs")
                if args.list_sessions:
                    return None
            index = int(input("Context number? ")) if args.select else args.cdp_session
            if index is None:
                if len(contexts) != 1:
                    raise ValueError("Choose one context")
                index = 0
            if not 0 <= index < len(contexts):
                raise ValueError("Unknown context")
            ctx = contexts[index]
            if not args.completion_url:
                return [dict(cookie) for cookie in ctx.cookies()]
            if site is None:
                raise ValueError("Expected site")
            return wait(ctx, ctx.pages[-1], args, site)
        if site is None:
            raise ValueError("Expected site")
        browser = pw.chromium.launch(headless=args.headless, chromium_sandbox=True)
        try:
            context = browser.new_context(accept_downloads=False)
            page = context.new_page()
            page.goto(args.start_url, wait_until="domcontentloaded")
            if not args.completion_url:
                if site.login_pages and args.accept_unconfirmed:
                    input("Finish signing in on eBay UK and eBay US, then press Enter. ")
                    return [dict(cookie) for cookie in context.cookies()]
                if not site.login_cookies and not site.login_pages:
                    input("Finish signing in, then press Enter. ")
                    return [dict(cookie) for cookie in context.cookies()]
            return wait(context, page, args, site)
        finally:
            browser.close()


@contextmanager
def driver_env(env: dict[str, str]) -> Generator[None]:
    root = "/dev/shm"  # noqa: S108 - private subdirectory on tmpfs
    mounts = Path("/proc/self/mounts").read_text().splitlines()
    if not any(line.split()[1:3] == [root, "tmpfs"] for line in mounts):
        raise ValueError("Expected temporary memory filesystem")
    if not env.get("PLAYWRIGHT_BROWSERS_PATH"):
        cache = os.environ.get("XDG_CACHE_HOME")
        cache_path = Path(cache) if cache else Path.home() / ".cache"
        env = {**env, "PLAYWRIGHT_BROWSERS_PATH": str(cache_path / "ms-playwright")}
    with tempfile.TemporaryDirectory(dir=root) as temp:
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(env, TMPDIR=temp, XDG_CACHE_HOME=temp, XDG_CONFIG_HOME=temp)
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(saved)
