"""Desktop session commands. The browser and vault never share a process."""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import hardening
from .engines import capture as browser
from .sessions import SITES, SiteSpec, describe, has_login_cookie, site_cookies
from .sessions.firefox import FirefoxImportError, find_profile, read_cookies
from .sessions.sites import has_capture_login, live_cookies


def op(*args: str, data: dict | None = None) -> Any:
    """Use desktop authentication only. Suppress diagnostics and disable caching."""
    allowed = {"HOME", "PATH", "USER", "XDG_RUNTIME_DIR", "OP_ACCOUNT", "LANG"}
    proc = subprocess.run(
        ["op", "--cache=false", "--format=json", *args],
        env={k: v for k, v in os.environ.items() if k in allowed},
        input=json.dumps(data).encode() if data is not None else b"",
        capture_output=True,
        timeout=90,
        check=True,
    )
    return json.loads(proc.stdout)


def label(text: str) -> str:
    if not text or not re.fullmatch(r"[\w.][\w. @()-]{0,127}", text):
        raise ValueError("Expected a name or id")
    return text


def save(
    vault: str, item: str, field: str, state: str, overwrite: bool, *, website: str = ""
) -> str:
    matches = [
        row for row in op("item", "list", "--vault", vault) if item in (row["id"], row["title"])
    ]
    if len(matches) > 1 or (matches and not overwrite):
        raise ValueError("Ambiguous or existing item")
    doc: dict[str, Any]
    if matches:
        key = label(matches[0]["id"])
        doc = op("item", "get", key, "--vault", vault)
        if doc["id"] != key:
            raise ValueError("Unexpected item")
        action = ("edit", key)
    else:
        doc = dict(title=item, category="SECURE_NOTE", fields=[])
        action = ("create", "-")
    if website:
        urls = doc.get("urls") or []
        if all(url.get("href") != website for url in urls):
            doc["urls"] = [*urls, dict(href=website, primary=not urls)]
    fields = doc["fields"]
    existing = [f for f in fields if field in (f.get("label"), f.get("id"))]
    if existing:
        if len(existing) != 1 or existing[0]["type"] != "CONCEALED":
            raise ValueError("Expected one concealed field")
        existing[0]["value"] = state
    else:
        fields.append(dict(label=field, type="CONCEALED", value=state))
    saved = op("item", *action, "--vault", vault, data=doc)
    return f"op://{vault}/{label(saved['id'])}/{field}"


def import_firefox(args: argparse.Namespace) -> None:
    site = SITES[args.site]
    profile = find_profile(args.profile)
    cookies, dropped = read_cookies(profile, site)
    confirmed = has_login_cookie(cookies, site) if site.login_cookies else None
    print(f"Firefox profile: {json.dumps(str(profile))}")
    print(f"Importable cookies ({len(cookies)}): {json.dumps(sorted(c['name'] for c in cookies))}")
    print(f"Dropped bot-check cookies ({len(dropped)}): {json.dumps(sorted(dropped))}")
    if confirmed is None:
        print("Signed-in cookie: no cookie check configured for this site")
    else:
        print(f"Signed-in cookie present: {'yes' if confirmed else 'no'}")
    if confirmed is False:
        names = ", ".join(name for name, _ in site.login_cookies)
        raise FirefoxImportError(
            f"No live {site.title} login cookie ({names}) in this profile. "
            "After signing in, quit Firefox to flush recent cookies and retry."
        )
    if not cookies:
        raise FirefoxImportError(f"No live {site.title} cookies in this profile.")
    state = json.dumps({"cookies": cookies, "origins": []}, allow_nan=False)
    save(
        label(args.vault),
        label(args.item or f"{site.title} session"),
        "storage_state",
        state,
        overwrite=True,
        website=site.home_url or site.login_url,
    )


def target(args: argparse.Namespace) -> SiteSpec:
    url = urlsplit(args.start_url)
    if (
        url.scheme != "https"
        or url.username is not None
        or not url.hostname
        or url.query
        or url.fragment
    ):
        raise ValueError("Expected a public HTTPS login page")
    if args.site:
        site = SITES[args.site]
        if not site.covers(url.hostname):
            raise ValueError("Login URL outside site")
        return site
    for site in SITES.values():
        if site.covers(url.hostname):
            return site
    # Unknown sites get exact-host cookies and their subdomains only.
    return SiteSpec("custom", "Custom", args.start_url, (url.hostname,))


def destination(args: argparse.Namespace) -> tuple[str, str, str] | int:
    if args.output.startswith("fd:"):
        fd = int(args.output[3:])
        if fd < 3 or not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise ValueError("Use a dedicated pipe")
        os.set_inheritable(fd, False)
        return fd
    if not args.output.startswith("op://"):
        raise ValueError("Expected vault reference")
    vault, item, field = args.output[5:].split("/")
    return label(vault), label(item), label(field)


def run(args: argparse.Namespace) -> int:
    failure = "Could not initialize capture."
    try:
        hardening.no_dumps()
        if args.action == "vaults":
            failure = "Could not list vaults. Check desktop vault access."
            print(json.dumps([v["name"] for v in op("vault", "list")]))
            return 0
        if args.action == "items":
            failure = "Could not list items. Check the vault and desktop vault access."
            print(
                json.dumps([i["title"] for i in op("item", "list", "--vault", label(args.vault))])
            )
            return 0
        if args.action == "import-firefox":
            failure = "Could not import Firefox cookies. Check the destination and vault access."
            import_firefox(args)
            return 0
        failure = "Check the site, destination and capture options."
        if not 1 <= args.timeout <= 3600:
            raise ValueError("Invalid timeout")
        if not args.cdp_url and (args.select or args.cdp_session is not None or args.list_sessions):
            raise ValueError("Expected CDP endpoint")
        if args.list_sessions:
            failure = "Could not list browser sessions. Check the local browser endpoint."
            browser.collect(args, None)
            return 0
        if not args.start_url and args.site:
            args.start_url = SITES[args.site].login_url
        site = target(args)
        if args.action == "capture":
            vault = label(args.vault or input("Vault name? "))
            item = label(args.item or input("Item title? "))
            dest = vault, item, label(args.field)
        else:
            dest = destination(args)
        failure = "Browser capture failed. Check the Playwright browser installation and access."
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        try:
            captured = browser.collect(args, site)
        except TimeoutError, PlaywrightTimeoutError:
            failure = "Sign-in was not confirmed before the capture deadline."
            raise
        failure = "Could not confirm login. Check that sign-in completed."
        cookies = live_cookies(site_cookies({"cookies": captured}, site))
        if not cookies or (
            args.action == "capture"
            and site.login_cookies
            and not args.accept_unconfirmed
            and not has_capture_login(cookies, site)
        ):
            raise ValueError("Missing login")
        state = json.dumps({"cookies": cookies, "origins": []}, allow_nan=False)
        if isinstance(dest, int):
            failure = "Could not write the capture to the destination pipe."
            with os.fdopen(os.dup(dest), "wb") as pipe:
                pipe.write(state.encode())
        else:
            failure = "Could not save the capture. Check the destination and desktop vault access."
            vault, item, field = dest
            if args.new_vault:
                vault = label(op("vault", "create", vault)["id"])
            print(save(vault, item, field, state, args.overwrite))
        if args.verbose:
            print(json.dumps(describe(cookies, site)), file=sys.stderr)
        return 0
    except FirefoxImportError as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("KeyboardInterrupt: Capture cancelled.", file=sys.stderr)
        return 1
    except Exception as exc:
        # Browser and vault errors can contain credentials or other sensitive data.
        print(f"{type(exc).__name__}: {failure}", file=sys.stderr)
        return 1


def login(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="site-login", description="Sign in manually on this desktop."
    )
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("vaults")
    subs.add_parser("items").add_argument("--vault", required=True)
    firefox = subs.add_parser("import-firefox", help="Save a site login from your Firefox profile")
    firefox.add_argument("--site", choices=list(SITES), required=True)
    firefox.add_argument("--profile", type=Path, help="Firefox profile directory")
    firefox.add_argument("--vault", default="web-sessions")
    firefox.add_argument("--item", help="Item title or ID (defaults to the site's session title)")
    p = subs.add_parser("capture")
    p.add_argument("--site", choices=list(SITES), default="aliexpress")
    p.add_argument("--vault")
    p.add_argument("--new-vault", action="store_true")
    p.add_argument("--item")
    p.add_argument("--field", default="storage_state")
    p.add_argument("--login-url", dest="start_url")
    p.add_argument(
        "--accept-unconfirmed",
        action="store_true",
        help="Allow saving an unconfirmed login (eBay asks for Enter instead of polling)",
    )
    p.add_argument("--headless", action="store_true")
    p.add_argument("--timeout", type=int, default=600)
    p.set_defaults(
        cdp_url=None,
        list_sessions=False,
        select=False,
        cdp_session=None,
        completion_url=None,
        overwrite=True,
        verbose=True,
    )
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0].startswith("-"):
        args = ["capture", *args]
    return run(parser.parse_args(args))


def capture(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="crawl-capture", description="Export one site's cookies.")
    p.add_argument("--start-url", help="HTTPS page identifying the site to export")
    p.add_argument("--site", choices=list(SITES))
    p.add_argument("--completion-url", help="URL pattern that signals completion")
    p.add_argument("--output", default="", help="op://vault/item/field or a pipe fd:N (N >= 3)")
    p.add_argument("--cdp-url", help="Local browser endpoint")
    p.add_argument("--list-sessions", action="store_true")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--cdp-session", type=int)
    group.add_argument("--select", action="store_true")
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--headless", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(action="export", accept_unconfirmed=False, new_vault=False)
    return run(p.parse_args(argv))
