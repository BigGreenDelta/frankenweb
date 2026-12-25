"""Which sites have logged-in sessions, and how to tell a login from its cookies.

A site session is the cookie part of a Playwright storage_state for one site. It is
a secret: it never goes to a file, a log, the cache, a command line or an
environment variable. Only cookies of the site's own domains are kept; local
storage and every other domain are dropped on the way in, so a session can never
reach another site. Errors name what was wrong, never a value.
"""

import math
import time
from dataclasses import dataclass
from typing import Any

from ..hosts import canonical_host


@dataclass(frozen=True)
class SiteSpec:
    """What the core needs to know about one site's session."""

    name: str
    title: str
    login_url: str
    # Registrable domains. A cookie belongs to the site when its domain is one of
    # these or a subdomain of one.
    domains: tuple[str, ...]
    # Cookie names that only a signed-in browser holds, with an optional text the
    # value must contain. Unverified per site until a real login shows it.
    login_cookies: tuple[tuple[str, str], ...] = ()
    # The domain pages are loaded from (default: the first of domains). A login
    # counts only when its cookie is on this domain: a site can sign in on a sister
    # domain first (AliExpress sets the login on .aliexpress.us before
    # .aliexpress.com), and those cookies are never sent.
    main_domain: str = ""
    # A page on the main domain. Opening it after a login on a sister domain lets
    # the site carry the login over.
    home_url: str = ""
    # Signed-in-only pages to probe on each storefront in order during capture.
    # The selector is a fallback when a probe cannot confirm sign-in.
    login_selector: str = ""
    login_pages: tuple[str, ...] = ()
    # Account domains whose cookies can also establish sign-in for this site.
    login_account_domains: tuple[str, ...] = ()
    cookie_names: frozenset[str] | None = None
    # Additional cookies that must arrive before the interactive window closes.
    capture_cookies: tuple[str, ...] = ()

    @property
    def login_domain(self) -> str:
        return self.main_domain or self.domains[0]

    def covers(self, host: str) -> bool:
        """True when a request to host may carry this site's cookies."""
        host = canonical_host(host.strip().lstrip("."))
        return any(host == d or host.endswith("." + d) for d in self.domains)

    def keeps_cookie(self, name: str, domain: str) -> bool:
        return self.covers(domain) and (self.cookie_names is None or name in self.cookie_names)


_EBAY_UK_SUMMARY = "https://www.ebay.co.uk/mye/myebay/summary"

SITES: dict[str, SiteSpec] = {
    "aliexpress": SiteSpec(
        name="aliexpress",
        title="AliExpress",
        login_url="https://login.aliexpress.com/",
        domains=("aliexpress.com", "aliexpress.us"),
        main_domain="aliexpress.com",
        home_url="https://www.aliexpress.com/",
        # Havana (Alibaba's login) sets _hvn_login after sign-in, and xman_us_t
        # carries x_lid (the login id) only for a signed-in buyer.
        login_cookies=(("_hvn_login", ""), ("xman_us_t", "x_lid=")),
    ),
    "amazon": SiteSpec(
        name="amazon",
        title="Amazon",
        login_url="https://www.amazon.co.uk/gp/sign-in.html",
        domains=("amazon.co.uk",),
        home_url="https://www.amazon.co.uk/",
        login_cookies=(("at-acbuk", ""),),
        capture_cookies=("x-acbuk",),
        cookie_names=frozenset(
            {
                "at-acbuk",
                "sess-at-acbuk",
                "session-id",
                "session-id-time",
                "session-token",
                "sso-state-acbuk",
                "sst-acbuk",
                "ubid-acbuk",
                "x-acbuk",
                "i18n-prefs",
                "lc-acbuk",
                "csd-key",
                "rxc",
            }
        ),
    ),
    "ebay": SiteSpec(
        name="ebay",
        title="eBay",
        # My eBay redirects signed-out visitors to the storefront's sign-in.
        login_url=_EBAY_UK_SUMMARY,
        domains=("ebay.co.uk", "ebay.com"),
        login_selector='button#gh-ug, header#gh a[href*="lgout=1" i]',
        login_pages=(
            _EBAY_UK_SUMMARY,
            "https://www.ebay.com/mye/myebay/summary",
        ),
    ),
    "makerworld": SiteSpec(
        name="makerworld",
        title="MakerWorld",
        login_url="https://makerworld.com/en",
        domains=("makerworld.com", "bambulab.com"),
        login_cookies=(("token", ""),),
        login_account_domains=("bambulab.com",),
    ),
    "reddit": SiteSpec(
        name="reddit",
        title="Reddit",
        login_url="https://www.reddit.com/login/",
        domains=("reddit.com",),
        home_url="https://www.reddit.com/",
        # reddit_session (on .reddit.com) is set only at sign-in. token_v2, loid,
        # csv and edgebucket are handed to logged-out visitors too, so they prove
        # nothing on their own.
        login_cookies=(("reddit_session", ""),),
    ),
    "printables": SiteSpec(
        name="printables",
        title="Printables",
        login_url="https://www.printables.com/",
        domains=("printables.com",),
        login_cookies=(("auth.access_token", ""),),
    ),
}


class StorageStateError(ValueError):
    """The input is not a usable storage_state. The message holds no value."""


_COOKIE_KEYS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure")
_SAME_SITE = ("Strict", "Lax", "None")


def site_cookies(state: Any, spec: SiteSpec) -> list[dict[str, Any]]:
    """The site's own cookies from a storage_state, checked field by field.

    Raises StorageStateError (never echoing a value) when the input is not a
    storage_state. Cookies of other domains and all local storage are dropped.
    """
    if not isinstance(state, dict) or not isinstance(state.get("cookies"), list):
        raise StorageStateError("not a storage_state: expected an object with a cookies list")
    out = []
    for index, raw in enumerate(state["cookies"]):
        if not isinstance(raw, dict):
            raise StorageStateError(f"cookie {index} is not an object")
        name, value, domain = raw.get("name"), raw.get("value"), raw.get("domain")
        if not (isinstance(name, str) and name and isinstance(value, str)):
            raise StorageStateError(f"cookie {index} has no name or value")
        if not isinstance(domain, str) or not domain:
            raise StorageStateError(f"cookie {index} has no domain")
        if not spec.keeps_cookie(name, domain):
            continue
        cookie: dict[str, Any] = {k: raw[k] for k in _COOKIE_KEYS if k in raw}
        cookie.setdefault("path", "/")
        expires = cookie.get("expires", -1)
        if (
            type(expires) not in (int, float)
            or not math.isfinite(expires)
            or (expires < 0 and expires != -1)
        ):
            raise StorageStateError(f"cookie {index} has a bad expiry")
        cookie["expires"] = expires
        if raw.get("sameSite") in _SAME_SITE:
            cookie["sameSite"] = raw["sameSite"]
        out.append(cookie)
    if not out:
        raise StorageStateError(f"no {spec.title} cookies in this storage_state")
    return out


def live_cookies(cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Playwright uses -1 for a browser session. All other expiries are Unix times."""
    now = time.time()
    return [c for c in cookies if c.get("expires", -1) == -1 or c["expires"] > now]


def _on_domain(cookie: dict[str, Any], domain: str) -> bool:
    host = str(cookie.get("domain", "")).strip().lstrip(".").lower()
    return host == domain or host.endswith("." + domain)


def _login_cookies(
    cookies: list[dict[str, Any]], spec: SiteSpec, domains: tuple[str, ...]
) -> list[dict[str, Any]]:
    out = []
    for cookie in cookies:
        if domains and not any(_on_domain(cookie, domain) for domain in domains):
            continue
        for name, must in spec.login_cookies:
            value = cookie.get("value")
            if (
                cookie.get("name") == name
                and isinstance(value, str)
                and value.strip()
                and must in value
            ):
                out.append(cookie)
                break
    return out


def has_login_cookie(
    cookies: list[dict[str, Any]],
    spec: SiteSpec,
    now: float | None = None,
    *,
    any_domain: bool = False,
) -> bool:
    """Whether the cookies include one that only a signed-in browser holds.

    The site's main and account domains count, unless any_domain is set.
    """
    now = time.time() if now is None else now
    domains = () if any_domain else (spec.login_domain, *spec.login_account_domains)
    for cookie in _login_cookies(cookies, spec, domains):
        expires = cookie.get("expires", -1)
        if expires == -1 or expires > now:
            return True
    return False


def login_expiry(cookies: list[dict[str, Any]], spec: SiteSpec) -> float | None:
    """When the site's login cookies run out (Unix seconds); None for
    browser-session cookies."""
    times = [
        c["expires"]
        for c in _login_cookies(cookies, spec, (spec.login_domain, *spec.login_account_domains))
        if isinstance(c.get("expires"), int | float) and c["expires"] > 0
    ]
    return max(times) if times else None


def has_capture_login(cookies: list[dict[str, Any]], spec: SiteSpec) -> bool:
    live = live_cookies(cookies)
    names = {
        cookie["name"]
        for cookie in live
        if _on_domain(cookie, spec.login_domain) and str(cookie.get("value") or "").strip()
    }
    return has_login_cookie(live, spec) and all(name in names for name in spec.capture_cookies)


def describe(cookies: list[dict[str, Any]], spec: SiteSpec) -> dict[str, Any]:
    """Non-secret facts about a session: counts and dates only."""
    expiry = login_expiry(cookies, spec)
    return {
        "site": spec.name,
        "cookies": len(cookies),
        "login_cookie": has_login_cookie(cookies, spec),
        "expires": time.strftime("%Y-%m-%d", time.gmtime(expiry)) if expiry else None,
    }
