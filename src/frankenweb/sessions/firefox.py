"""Read one site's cookies from a Firefox profile without modifying the store."""

import configparser
import sqlite3
from contextlib import closing
from pathlib import Path

from ..engines.base import Cookies
from .sites import SiteSpec, live_cookies

_BOT_COOKIES = {"cf_clearance", "_cfuvid", "_abck"}
_BOT_PREFIXES = ("cf_chl", "__cf", "bm_")
_SAME_SITE = {0: "None", 1: "Lax", 2: "Strict"}


class FirefoxImportError(ValueError):
    """An import error safe to display."""


def _default_profile(root: Path) -> Path | None:
    installs = configparser.ConfigParser(interpolation=None)
    profiles = configparser.ConfigParser(interpolation=None)
    installs.read(root / "installs.ini", encoding="utf-8")
    profiles.read(root / "profiles.ini", encoding="utf-8")
    defaults = {
        (root / path).resolve()
        for section in (
            *(installs[name] for name in installs.sections()),
            *(profiles[name] for name in profiles.sections() if name.startswith("Install")),
        )
        if (path := section.get("Default"))
    }
    if len(defaults) > 1:
        raise FirefoxImportError("Multiple Firefox install-default profiles. Use --profile.")
    if defaults:
        return defaults.pop()
    for section in profiles.values():
        if (
            section.name.startswith("Profile")
            and section.get("Default") == "1"
            and (path := section.get("Path"))
        ):
            return (root / path).resolve()
    return None


def find_profile(override: Path | None = None) -> Path:
    if override is not None:
        if not override.is_dir():
            raise FirefoxImportError("Firefox profile directory does not exist.")
        return override.resolve()
    home = Path.home()
    try:
        for root in (home / ".config/mozilla/firefox", home / ".mozilla/firefox"):
            if (profile := _default_profile(root)) is not None and profile.is_dir():
                return profile
    except configparser.Error, UnicodeError, OSError:
        raise FirefoxImportError(
            "Could not read Firefox profile settings. Use --profile."
        ) from None
    raise FirefoxImportError("Could not find the Firefox install-default profile. Use --profile.")


def read_cookies(profile: Path, site: SiteSpec) -> tuple[Cookies, list[str]]:
    db = profile / "cookies.sqlite"
    if not db.is_file():
        raise FirefoxImportError("Firefox profile has no cookies.sqlite.")
    cookies: Cookies = []
    dropped: list[str] = []
    try:
        # Immutable access skips any changes still in Firefox's write-ahead log.
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            # Firefox schema 16 changed expiry from Unix seconds to milliseconds.
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            rows = conn.execute(
                "SELECT name, value, host, path, expiry, isHttpOnly, isSecure, sameSite "
                "FROM moz_cookies WHERE originAttributes = ''"
            )
            for name, value, host, path, expiry, http_only, secure, same_site in rows:
                if not site.covers(host):
                    continue
                lower_name = name.lower()
                if lower_name in _BOT_COOKIES or lower_name.startswith(_BOT_PREFIXES):
                    dropped.append(name)
                    continue
                if not site.keeps_cookie(name, host):
                    continue
                cookie = dict(
                    name=name,
                    value=value,
                    domain=host,
                    path=path,
                    expires=expiry / 1000 if version >= 16 else expiry,
                    httpOnly=bool(http_only),
                    secure=bool(secure),
                )
                if same_site in _SAME_SITE:
                    cookie["sameSite"] = _SAME_SITE[same_site]
                cookies.append(cookie)
    except sqlite3.Error:
        raise FirefoxImportError("Could not read Firefox cookies.sqlite.") from None
    return live_cookies(cookies), dropped
