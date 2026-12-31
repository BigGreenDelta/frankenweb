"""The page judge: is what a chain step got the real page, or should the chain go on?

Pure functions over what an engine returned (status, content type, HTML, the
Markdown the core made of it). No I/O, no engine imports, no environment reads
at import time. chains.py runs the steps and asks judge() after each one.

Verdicts:

- ok: a real page.
- thin: shorter than the chain's min_chars, but not blocked. Kept as a fallback.
- shell: readable, but probably not the real content: a script shell, a page whose
  extracted text is a small share of what it shows, an empty app root that only
  scripts fill, loading placeholders or unrendered templates. A browser step gets a
  go; the text is kept as a fallback.
- challenge: a bot wall, a login wall or an engine that said "blocked".
- not_found: HTTP 404 or 410. An answer, not a block: the chain stops.
- document: a PDF or Office file. Only the documents chain can read it (B1).
- binary: an image, archive or other non-text body. Never passed as text (B1).
- failed: the engine failed.
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urlsplit

from lxml import etree
from lxml.html import fromstring

from .engines.base import EngineReply

type Kind = Literal["ok", "thin", "shell", "challenge", "not_found", "document", "binary", "failed"]
type DocKind = Literal["pdf", "office"]
# What one engine call came to, as tiers_tried and the stats name it (plan 16).
type Outcome = Literal[
    "ok", "partial", "thin", "shell", "blocked", "error", "skipped", "down", "not_found", "document"
]
_OUTCOME: dict[str, Outcome] = {
    "ok": "ok",
    "thin": "thin",
    "shell": "shell",
    "challenge": "blocked",
    "not_found": "not_found",
    "document": "document",
    "binary": "error",
    "failed": "error",
}

DEFAULT_MIN_CHARS = 400
DEFAULT_SHELL_RATIO = 0.01
DEFAULT_MIN_COVERAGE = 0.25

REDDIT_WALL = "join the most real place on the internet"
# Phrases seen only on bot walls, challenge pages and login walls. Checked on short
# pages only, so an article that mentions Cloudflare is not mistaken for one.
CHALLENGE_MARKERS = (
    "just a moment...",
    "checking your browser",
    "cf-browser-verification",
    "challenge-platform",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "please enable js and disable any ad blocker",
    "verify you are human",
    "are you a robot",
    "px-captcha",
    "captcha-delivery.com",
    "access denied",
    "request unsuccessful. incapsula",
    "pardon our interruption",
    # AliExpress and Alibaba slider CAPTCHA after a burst of searches.
    "captcha verification",
    "drag the slider to verify",
    "slide to verify",
    "_____tmd_____/punish",
    # Amazon soft blocks: a "continue shopping" interstitial, a 503 page sent as 200.
    "click the button below to continue shopping",
    "an error occurred when we tried to process your request",
    "503 - service unavailable error",
    # Login walls: the page exists but is not readable without an account.
    "log in to use old reddit",
    # A logged-out Reddit thread can show links and a sign-up banner without comments.
    REDDIT_WALL,
    "log in to continue",
    "sign in to continue",
    # Proof-of-work walls (PMC sends one as HTTP 203 to browser TLS fingerprints).
    "cookies must be enabled",
)
CHALLENGE_SCAN = 6000
# Statuses that end the chain: the page does not exist, another step will not help.
FINAL_STATUSES = (404, 410)

# Script shell: a big HTML document with a tiny share of readable text.
SHELL_MIN_HTML = 100_000  # below this a low ratio is just a small page
SHELL_MAX_TEXT = 4000  # this much text is a real page whatever the ratio
# Coverage: pages with less visible text than this are too small to judge.
COVERAGE_MIN_VISIBLE = 2000
# Loading shell: this many placeholder lines or templates, with less real text than this.
LOADING_MIN_MARKERS = 2
LOADING_MIN_TEMPLATES = 3
LOADING_MAX_REAL_TEXT = 1500
# A rendered page with this little text in this much HTML has not shown its content.
RENDERED_SHELL_RATIO = 0.005
RENDERED_SHELL_MIN_HTML = 150_000
# A <body> that shows less text than this has not rendered its content.
EMPTY_BODY_CHARS = 200
# A short http page is a script app (a browser gets a go) when a script a browser runs
# carries it: a body that shows next to nothing, an empty mount element, or (in a body
# under EMPTY_BODY_CHARS) this much inline code and this many times the body text.
# quotes.toscrape.com/js has 4452 chars of inline code against 74 of text; example.com
# has one external script, no inline code and 156 chars of text.
APP_BARE_BODY_CHARS = 50
APP_MIN_INLINE_CODE = 1000
APP_CODE_RATIO = 10
# Mount points that single-page apps fill, when they show no text. Child elements with
# no text (a spinner) still leave a mount empty.
# Strong: a div, main, section, article or body with one of these ids (any case), or
# <app-root>. They count anywhere, whatever the text around them (an island root).
APP_MOUNT_IDS = frozenset({"root", "app", "__next", "__nuxt", "___gatsby", "svelte"})
APP_MOUNT_TAGS = frozenset({"div", "main", "section", "article", "body"})
# Weak: an id with the token root or app (#q-app, #react-root), or a custom element
# (<my-app>). They count only as direct children of <body>, and only in a body under
# EMPTY_BODY_CHARS: inside the content they are icons, players and widgets.
APP_MOUNT_ID_PATTERN = r"(?:^|[-_])(?:root|app)(?:[-_]|$)"
# Only fixed names may reach attempts and warnings. An arbitrary id can be a URL
# or many times longer than the caller's entire text budget.
_MOUNT_LABELS = {
    spelling: f"#{spelling}"
    for name in APP_MOUNT_IDS | {"q-app", "react-root"}
    for spelling in (name, name.upper())
}
# Ids of portals a complete page keeps empty until a dialog opens: never mounts.
PORTAL_WORDS = ("modal", "portal", "toast", "tooltip", "popover", "dialog", "overlay")
# Elements with no end tag: they do not open a level of nesting.
VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source"}
    | {"track", "wbr"}
)
# Only the outermost mount for each tag needs a depth counter. Bound the number
# of different tags tracked too, even on malformed pages.
MAX_OPEN_MOUNTS = 32
# Script types a browser runs: no type, module, or a JavaScript type. Anything else
# (JSON, ld+json, import maps, text/html or x-template templates) is data.
RUNNABLE_SCRIPT_TYPES = ("javascript", "ecmascript")

# Loading placeholders: "Loading...", "Checking the tracking number ...", rows of dots.
PLACEHOLDER_PATTERNS = (
    r"^[^\S\n]*(?:loading|please wait|one moment)[^\S\n]*(?:\.{1,3}|…)?[^\S\n]*$",
    r"^[^\S\n]*(?:\d+\.[^\S\n]*)?(?:checking|looking up|locating|fetching|retrieving|searching"
    r"|tracking|waiting|loading)\b[^\n]{0,40}?(?:\.\.\.|…)",
    r"^[^\S\n]*[.…·]{3,}[^\S\n]*$",
)
# An unrendered template expression such as {{ item.track_number }}.
TEMPLATE_PATTERN = r"\{\{[^{}\n]{1,80}\}\}"

_PLACEHOLDERS = tuple(re.compile(p, re.IGNORECASE) for p in PLACEHOLDER_PATTERNS)
_TEMPLATE = re.compile(TEMPLATE_PATTERN)
_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
_MD_PREFIX = re.compile(r"^[\s>#*+\-|]*")
_HASH_ROUTE = re.compile(r"#!?/")
_MOUNT_TOKEN = re.compile(APP_MOUNT_ID_PATTERN, re.IGNORECASE)

# B1: what a body is, by content type, then magic bytes, then URL extension.
OFFICE_TYPES = (
    "officedocument",
    "msword",
    "ms-excel",
    "ms-powerpoint",
    "opendocument",
    "application/rtf",
    "text/rtf",
    "epub",
)
OFFICE_EXT = re.compile(r"\.(docx?|xlsx?|pptx?|odt|ods|odp|rtf|epub)$", re.IGNORECASE)
TEXT_TYPES = ("text/", "html", "xml", "json", "javascript", "rss", "atom")
BINARY_TYPES = (
    "image/",
    "audio/",
    "video/",
    "font/",
    "zip",
    "gzip",
    "compress",
    "x-tar",
    "rar",
    "7z",
    "msdownload",
    "executable",
    "wasm",
)
SNIFF_BYTES = 2048


class JudgeError(ValueError):
    pass


@dataclass(frozen=True)
class Thresholds:
    min_chars: int = DEFAULT_MIN_CHARS
    shell_ratio: float = DEFAULT_SHELL_RATIO  # 0 turns the script-shell check off
    min_coverage: float = DEFAULT_MIN_COVERAGE  # 0 turns the coverage check off

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Thresholds:
        """FETCH_SHELL_RATIO and FETCH_MIN_COVERAGE, strict: a bad value is an error.

        min_chars comes from the chain (chains.toml, FETCH_MIN_CHARS); see chains.py.
        """
        env = os.environ if env is None else env
        out: dict[str, float] = {}
        knobs = (("FETCH_SHELL_RATIO", "shell_ratio"), ("FETCH_MIN_COVERAGE", "min_coverage"))
        for var, key in knobs:
            raw = env.get(var, "").strip()
            if not raw:
                continue
            try:
                value = float(raw)
            except ValueError:
                raise JudgeError(f"{var} must be a number from 0 to 1, not {raw!r}") from None
            if not 0 <= value <= 1:
                raise JudgeError(f"{var} must be a number from 0 to 1, not {raw!r}")
            out[key] = value
        return cls(
            shell_ratio=out.get("shell_ratio", DEFAULT_SHELL_RATIO),
            min_coverage=out.get("min_coverage", DEFAULT_MIN_COVERAGE),
        )


@dataclass(frozen=True)
class Verdict:
    kind: Kind
    reason: str = ""
    document: DocKind | None = None
    redirect: bool = False
    inline_only: bool = False
    readable_widget: bool = False
    incomplete_render: str = ""

    @property
    def free_only(self) -> bool:
        """Enough to try a render, too weak to justify spending."""
        return self.inline_only or self.readable_widget

    @property
    def accepted(self) -> bool:
        return self.kind == "ok"

    @property
    def outcome(self) -> Outcome:
        """The stats outcome word (plan 16)."""
        return _OUTCOME[self.kind]


# ---------------------------------------------------------------- text of an HTML page


class _Visible(HTMLParser):
    """Counts the text a visitor sees: no script, style, noscript, template or svg.

    Counts as lxml's text_content() did in the old router, whose thresholds these are:
    adjacent text nodes join without a space, and text after a stray </body> (Amazon
    pages have several) still belongs to the body.
    """

    SKIP = frozenset({"script", "style", "noscript", "template", "svg"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.in_body = False
        self.has_body = False
        self.all: list[str] = []
        self.body: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "body":
            self.in_body = self.has_body = True

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self.skip:
            self.skip -= 1

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        self.all.append(data)
        if self.in_body:
            self.body.append(data)


def _mount_label(
    tag: str, attrs: list[tuple[str, str | None]], body_child: bool
) -> tuple[str, bool] | None:
    """(safe label, strong) for a mount point a single-page app fills."""
    if tag == "app-root":
        return "<app-root>", True
    ident = (dict(attrs).get("id") or "").strip()
    low = ident.lower()
    if tag in APP_MOUNT_TAGS and low in APP_MOUNT_IDS:
        return _MOUNT_LABELS.get(ident, _MOUNT_LABELS[low]), True
    if not body_child or any(w in low for w in PORTAL_WORDS):
        return None
    if "-" in tag:
        return "<my-app>" if tag == "my-app" else "custom element", False
    if tag in APP_MOUNT_TAGS and _MOUNT_TOKEN.search(ident) is not None:
        return _MOUNT_LABELS.get(ident, "app container"), False
    return None


class _AppPage(HTMLParser):
    """One pass: the scripts a browser would run, their inline code, and mounts that
    show no text. Text counts as _Visible counts it (no script, style, template...)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.count = 0
        self.code = 0
        self.inside = False
        self.skip = 0
        self.depth = 0  # open elements, void ones left out
        self.body_depth: int | None = None
        self.strong_open: dict[str, int] = {}
        self.weak_open: dict[str, int] = {}
        self.strong: str | None = None
        self.weak: str | None = None
        self.strong_filled = False
        self.weak_filled = False
        self.redirect = False
        self.excluded_depth: int | None = None
        self.paragraph: list[str] | None = None
        self.prose = False
        self.controls = False

    @classmethod
    def parse(cls, html: str) -> _AppPage:
        page = cls()
        try:
            page.feed(html)
            page.close()
        except Exception:  # noqa: BLE001 - broken markup gives no script evidence
            return cls()
        return page

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.skip:
            if tag in _Visible.SKIP:
                self.skip += 1
            return
        if tag == "script":
            kind = (dict(attrs).get("type") or "").strip().lower()
            if not kind or kind == "module" or any(t in kind for t in RUNNABLE_SCRIPT_TYPES):
                self.count += 1
                self.inside = True
        elif tag == "meta":
            meta = dict(attrs)
            if (meta.get("http-equiv") or "").strip().lower() == "refresh":
                delay, _, target = (meta.get("content") or "").partition(";")
                if delay.strip() == "0" and re.match(r"\s*url\s*=\s*\S", target, re.I):
                    self.redirect = True
        if tag in _Visible.SKIP:
            self.skip += 1
            return
        body_child = self.body_depth is not None and self.depth == self.body_depth + 1
        if tag == "body":
            self.body_depth = self.depth
        if tag not in VOID_TAGS:
            self.depth += 1
        # A consent prompt can be a full paragraph too. Ignore navigation and
        # hidden text when looking for prose, without hiding mounts there.
        if self.body_depth is not None and self.excluded_depth is None:
            if tag in {"button", "form", "input", "select", "dialog"}:
                self.controls = True
            if tag not in VOID_TAGS and (
                tag in {"header", "footer", "nav", "aside"}
                or any(k == "hidden" or (k == "aria-hidden" and v == "true") for k, v in attrs)
            ):
                self.excluded_depth = self.depth
            elif tag == "p" and not self.prose:
                self.paragraph = []
        if self.strong_filled:
            return
        # A strong div can be nested inside a weak div. Count their ends separately.
        for mounts in (self.strong_open, self.weak_open):
            if tag in mounts:
                mounts[tag] += 1
        if found := _mount_label(tag, attrs, body_child):
            label, strong = found
            if strong:  # bounded by the fixed set of strong tags
                self.strong_open.setdefault(tag, 1)
                self.strong = self.strong or label
            elif not self.weak_filled and len(self.weak_open) < MAX_OPEN_MOUNTS:
                self.weak_open.setdefault(tag, 1)
                self.weak = self.weak or label

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.inside = False
        if self.skip:
            if tag in _Visible.SKIP:
                self.skip -= 1
            return
        if tag not in VOID_TAGS and self.depth:
            self.depth -= 1
        if self.excluded_depth is not None and self.depth < self.excluded_depth:
            self.excluded_depth = None
        if tag == "p" and self.paragraph is not None:
            text = " ".join("".join(self.paragraph).split())
            # A single long token could be an identifier or a placeholder.
            self.prose = len(text) >= APP_BARE_BODY_CHARS and " " in text and not _placeholder(text)
            self.paragraph = None
        if tag == "body":
            self.body_depth = None
        for mounts in (self.strong_open, self.weak_open):
            if tag in mounts:
                mounts[tag] -= 1
                if not mounts[tag]:
                    del mounts[tag]

    def handle_data(self, data: str) -> None:
        if self.inside:
            self.code += len(data.strip())
        if not self.skip and self.excluded_depth is None and self.paragraph is not None:
            self.paragraph.append(data)
        if not self.skip and (self.strong_open or self.weak_open) and data.strip():
            # Rendered app content rules out empty widgets, never the reverse.
            self.strong_filled = bool(self.strong_open)
            self.weak_filled = True
            self.strong_open.clear()
            self.weak_open.clear()


def _squash(parts: list[str]) -> int:
    return len(" ".join("".join(parts).split()))


def visible_text(html: str) -> tuple[int, int | None]:
    """(visible chars of the whole page, visible chars in <body> or None without one)."""
    p = _Visible()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - broken markup counts as no text, as lxml did
        return 0, None
    return _squash(p.all), (_squash(p.body) if p.has_body else None)


# ---------------------------------------------------------------- single checks


def looks_blocked(text: str, html: str = "", *, ignore_login_prompt: bool = False) -> bool:
    """True for challenge, bot-wall and login-wall pages."""
    if len(text) > CHALLENGE_SCAN:
        return False
    # The HTML head holds the <title>; the text holds what a visitor sees.
    sample = f"{html[:CHALLENGE_SCAN]}\n{text}".lower()
    return any(
        m in sample
        for m in CHALLENGE_MARKERS
        if not ignore_login_prompt or m not in {"sign in to continue", "log in to continue"}
    )


def challenge_reason(reply: EngineReply, html: str) -> str:
    """Name only barriers supported by the response."""
    sample = html[:CHALLENGE_SCAN].lower()
    if reply.cloudflare_challenge or "challenge-platform" in sample:
        return "Cloudflare managed challenge"
    if "captcha-delivery.com" in sample:
        return "DataDome challenge"
    if "access denied" in sample and (
        "errors.edgesuite.net" in sample or "errors&#46;edgesuite&#46;net" in sample
    ):
        return "Akamai access denied"
    if "<title>verifying connection</title>" in sample:
        return (
            "AWS WAF connection verification challenge"
            if ".awswaf.com" in sample
            else "connection verification challenge"
        )
    return ""


def script_shell(markdown: str, html: str, ratio: float = DEFAULT_SHELL_RATIO) -> str | None:
    """Why an http page looks like a JavaScript shell, or None."""
    if ratio <= 0 or len(html) < SHELL_MIN_HTML:
        return None
    text = len(markdown.strip())
    if text >= SHELL_MAX_TEXT or text / len(html) >= ratio:
        return None
    return f"script shell ({text} chars of text in {len(html) // 1024} KB of HTML)"


def partial_text(markdown: str, visible: int, floor: float = DEFAULT_MIN_COVERAGE) -> str | None:
    """Why the extracted text looks like a fraction of what the page shows.

    Articles come out at 0.9 or more of the visible text, Amazon product pages at
    0.5; category pages reduced to an intro paragraph at 0.03 to 0.10.
    """
    if floor <= 0 or visible < COVERAGE_MIN_VISIBLE:
        return None
    text = len(markdown.strip())
    if text / visible >= floor:
        return None
    return f"partial text ({text} of {visible} visible chars)"


def _placeholder(line: str) -> bool:
    bare = _MD_PREFIX.sub("", line).strip().replace("\\", "")
    return any(p.search(bare) for p in _PLACEHOLDERS)


def loading_shell(markdown: str, minimum: int = LOADING_MIN_MARKERS) -> str | None:
    """Why markdown looks like a page whose content has not loaded yet.

    Loading placeholders or unrendered {{ templates }}, on pages with little other
    text. Code is left out, so documentation that shows template syntax is not a shell.
    """
    text = _CODE.sub(" ", markdown).replace("\\", "")
    templates = len(_TEMPLATE.findall(text))
    lines = [ln for ln in _TEMPLATE.sub(" ", text).splitlines() if ln.strip()]
    markers = [ln for ln in lines if _placeholder(ln)]
    real = sum(len(ln.strip()) for ln in lines if not _placeholder(ln))
    if real >= LOADING_MAX_REAL_TEXT:
        return None
    if templates >= LOADING_MIN_TEMPLATES:
        return f"unrendered templates ({templates} {{{{ }}}} expressions)"
    if len(markers) >= minimum:
        return f"loading placeholders ({len(markers)} lines, {real} chars of other text)"
    return None


def rendered_shell(markdown: str, html: str) -> str | None:
    """Why a browser-rendered page looks like it has not shown its content."""
    reason = loading_shell(markdown)
    if reason:
        return reason
    text = len(markdown.strip())
    if (
        len(html) >= RENDERED_SHELL_MIN_HTML
        and text < LOADING_MAX_REAL_TEXT
        and text / len(html) < RENDERED_SHELL_RATIO
    ):
        return f"script shell ({text} chars of text in {len(html) // 1024} KB of rendered HTML)"
    return None


_SCRIPT_BODY = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
_CLIENT_NAVIGATION = re.compile(
    r"\blocation\s*(?:(?:\.\s*href\s*)?=(?!=)|\.\s*(?:assign|replace)\s*\()"
    r"|\bhistory\s*\.\s*(?:pushState|replaceState)\s*\("
)
_META_REFRESH = re.compile(
    r"""<meta\b[^>]*\shttp-equiv\s*=\s*(?:"refresh"|'refresh'|refresh(?=[\s/>]))""",
    re.IGNORECASE,
)


def may_wait_for_redirect(html: str) -> bool:
    """Wait for a shell only when its HTML hints at client navigation."""
    has_hint = _META_REFRESH.search(html) or any(
        _CLIENT_NAVIGATION.search(script[1]) for script in _SCRIPT_BODY.finditer(html)
    )
    return bool(has_hint) and not looks_blocked("", html)


def empty_app_root(body_chars: int | None) -> str | None:
    """An app root that only scripts fill: the text came from metadata tags only."""
    if body_chars is None or body_chars >= EMPTY_BODY_CHARS:
        return None
    return f"empty app root ({body_chars} chars shown in <body>, text only from page metadata)"


def script_app(html: str, *, include_redirects: bool = False) -> str | None:
    """Why a short http page looks like a script app that has not run, or None.

    A short page is often the whole page (example.com). It is a script app when a
    script a browser runs carries it: a body that shows next to nothing, a mount
    element that shows no text, or a body under EMPTY_BODY_CHARS with much more inline
    code than text. A readable paragraph outweighs weak mounts and inline code alone.
    """
    scripts = _AppPage.parse(html)
    if include_redirects and scripts.redirect:
        return "meta refresh redirect"
    verdict = _script_verdict(scripts, html)
    return verdict.reason if verdict and verdict.kind == "shell" else None


def empty_script_mount(html: str) -> bool:
    """Tell an empty primary app mount from a short server-rendered page."""
    if "<script" not in html.lower():
        return False
    scripts = _AppPage.parse(html)
    return bool(
        scripts.count and scripts.strong and not scripts.strong_filled and not scripts.prose
    )


def _script_verdict(
    scripts: _AppPage, html: str, markdown_chars: int | None = None
) -> Verdict | None:
    if not scripts.count:
        return None
    visible, body = visible_text(html)
    shown = visible if body is None else body
    if shown < APP_BARE_BODY_CHARS:
        return Verdict(
            "shell", f"script app ({shown} chars shown in <body>, {scripts.count} scripts)"
        )
    # A strong mount counts before the body cap: a server-rendered header and footer
    # around an empty island root show text, but the page itself never loaded. The
    # caller already gates on markdown under min_chars.
    if scripts.strong and not scripts.strong_filled:
        return Verdict(
            "shell", f"script app (empty mount {scripts.strong}, {shown} chars shown in <body>)"
        )
    if shown >= EMPTY_BODY_CHARS:
        return None
    # A readable paragraph can stand on its own beside a widget or a large
    # theme or hydration script. An empty strong root still takes precedence.
    readable = scripts.prose and not scripts.controls and markdown_chars != 0
    if scripts.weak and not scripts.weak_filled:
        if readable:
            return Verdict(
                "thin", f"thin page ({markdown_chars or shown} chars)", readable_widget=True
            )
        return Verdict(
            "shell", f"script app (empty mount {scripts.weak}, {shown} chars shown in <body>)"
        )
    if scripts.code >= APP_MIN_INLINE_CODE and scripts.code >= APP_CODE_RATIO * shown:
        if readable:
            return Verdict("thin", f"thin page ({markdown_chars or shown} chars)", inline_only=True)
        return Verdict(
            "shell",
            f"script app ({scripts.code} chars of inline script, {shown} chars shown in <body>)",
            inline_only=True,
        )
    return None


def needs_browser(markdown: str, html: str, t: Thresholds) -> str | None:
    """Why an accepted http page should still be rendered, or None."""
    # One placeholder is enough for a free render: a project page can name itself and
    # list its links before the README arrives.
    if reason := loading_shell(markdown, 1) or script_shell(markdown, html, t.shell_ratio):
        return reason
    if not html:
        return None
    if footer_only_app(html):
        return "empty main content with scripted components and a footer"
    visible, body = visible_text(html)
    return empty_app_root(body) or partial_text(markdown, visible, t.min_coverage)


def footer_only_app(html: str) -> bool:
    """Recognize an empty main region even when the footer has plenty of text."""
    lower = html.lower()
    if not all(tag in lower for tag in ("<main", "<footer", "<script")):
        return False
    try:
        tree = fromstring(html)
    except etree.ParserError, ValueError:
        return False
    regions = tree.xpath("//main")
    if len(regions) != 1 or not tree.xpath("//footer[not(ancestor::main)]"):
        return False
    main = regions[0]
    if not tree.xpath(
        "//script[@src and (not(@type) or @type='module' or @type='text/javascript')]"
    ):
        return False
    if not main.xpath(".//*[contains(local-name(), '-') and not(ancestor::template)]"):
        return False
    if main.xpath(".//img[@src] | .//picture | .//video | .//audio | .//iframe"):
        return False
    return not any(
        text.strip()
        for text in main.xpath(
            ".//text()[not(ancestor::script or ancestor::style or ancestor::template"
            " or ancestor::noscript or ancestor::svg)]"
        )
    )


def hash_route(url: str) -> bool:
    """True for single-page-app routes such as /track#/results/X: only a browser renders them."""
    _, _, fragment = url.partition("#")
    return bool(fragment) and _HASH_ROUTE.match("#" + fragment) is not None


# ---------------------------------------------------------------- B1: what a body is


def _looks_textual(head: bytes) -> bool:
    if not head:
        return True
    if b"\x00" in head:
        return False
    decoded = head.decode("utf-8", errors="replace")
    return decoded.count("�") <= len(decoded) * 0.05


def body_kind(content_type: str, head: bytes, url: str) -> DocKind | Literal["binary"] | None:
    """ "pdf" or "office" for a document, "binary" for other non-text, None for text.

    Content type first, then magic bytes: a PDF sent as application/octet-stream, or
    with no type, is still a PDF. A ZIP that the URL names .docx is an Office file.
    """
    ctype = content_type.lower()
    if "pdf" in ctype or head.lstrip()[:5] == b"%PDF-":
        return "pdf"
    if any(t in ctype for t in OFFICE_TYPES) or head.startswith(b"{\\rtf"):
        return "office"
    try:
        path = urlsplit(url).path
    except ValueError:
        path = ""
    if head.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0")) and OFFICE_EXT.search(path):
        return "office"
    if is_text_type(ctype):
        # A text type is text, as in the old router: a page decoded with the wrong
        # charset is still a page a browser can read. Only a NUL byte says otherwise.
        return "binary" if b"\x00" in head else None
    if any(t in ctype for t in BINARY_TYPES):
        return "binary"
    return None if _looks_textual(head) else "binary"


# A timed-out transfer is judged on narrower evidence than a whole reply: its media
# type alone, with no parameter and no substring match, or its first bytes. Either
# one names the document on its own. Registered aliases (shared-mime-info) that
# body_kind already names a document are listed by their exact name: image/pdf,
# application/nappdf and application/x-msword. text/pdf is not a registered alias,
# but it is kept as an exact compatibility value: a whole reply has always been a
# document under it, and a cut one stopped on it before. An alias body_kind does
# not accept is left out, so a cut reply never stops where the whole reply would not.
PDF_MEDIA_TYPES = frozenset(
    {"application/pdf", "application/x-pdf", "application/nappdf", "image/pdf", "text/pdf"}
)
OFFICE_MEDIA_TYPES = frozenset(
    {
        "application/msword",
        "application/x-msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
        "application/rtf",
        "text/rtf",
        "application/epub+zip",
    }
)
OFFICE_MEDIA_PREFIXES = (
    "application/vnd.openxmlformats-officedocument.",
    "application/vnd.oasis.opendocument.",
    "application/vnd.ms-excel.",
    "application/vnd.ms-powerpoint.",
)


def media_type(content_type: str) -> str:
    """The type and subtype of a Content-Type, lowercased, without its parameters."""
    return content_type.partition(";")[0].strip().lower()


def media_kind(content_type: str) -> DocKind | None:
    """ "pdf" or "office" when the media type itself is a document type, else None."""
    essence = media_type(content_type)
    if essence in PDF_MEDIA_TYPES:
        return "pdf"
    if essence in OFFICE_MEDIA_TYPES or essence.startswith(OFFICE_MEDIA_PREFIXES):
        return "office"
    return None


def signature_kind(head: bytes, url: str) -> DocKind | None:
    """ "pdf" or "office" when the first bytes are a document signature, else None.

    A ZIP or OLE container is an Office file only when the URL names one.
    """
    if head.lstrip()[:5] == b"%PDF-":
        return "pdf"
    if head.startswith(b"{\\rtf"):
        return "office"
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    if head.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0")) and OFFICE_EXT.search(path):
        return "office"
    return None


def is_text_type(content_type: str) -> bool:
    ctype = content_type.lower()
    return any(t in ctype for t in TEXT_TYPES)


def reply_kind(reply: EngineReply) -> DocKind | Literal["binary"] | None:
    """body_kind of an engine reply, from its raw bytes or the start of its text."""
    if reply.raw is not None:
        head = reply.raw[:SNIFF_BYTES]
    else:
        head = (reply.html or reply.markdown)[:SNIFF_BYTES].encode("utf-8", errors="replace")
    return body_kind(reply.content_type, head, reply.final_url)


def document_url(url: str) -> DocKind | None:
    """ "pdf" or "office" when the URL path names a document file."""
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return None
    if path.endswith(".pdf"):
        return "pdf"
    if OFFICE_EXT.search(path):
        return "office"
    return None


# ---------------------------------------------------------------- the verdict

type StepShape = Literal["http", "rendered", "document", "final"]


def judge(
    reply: EngineReply,
    markdown: str,
    html: str,
    shape: StepShape,
    t: Thresholds,
    *,
    ignore_login_prompt: bool = False,
) -> Verdict:
    """The verdict on one step's result.

    shape: "http" for a plain fetch (may still need a browser), "rendered" for a
    browser, "document" for a document reader (no length minimum: a one-page form
    is all there is), "final" for a last step that nothing comes after (the paid
    step): blocks and length only. markdown is what the core made of the reply.
    """
    if reply.http_status in FINAL_STATUSES or reply.status == "not_found":
        return Verdict("not_found", f"HTTP {reply.http_status or 404}")
    if reply.status == "blocked" or reply.cloudflare_challenge:
        reason = challenge_reason(reply, html)
        return Verdict(
            "challenge",
            reason or (f"HTTP {reply.http_status}" if reply.http_status else "access blocked"),
        )
    # An error reply is an error whatever its body: never a document or a binary stop.
    if reply.status == "failed":
        return Verdict(
            "failed",
            reply.transport_failure
            or (f"HTTP {reply.http_status}" if reply.http_status else "engine reported a failure"),
        )
    if shape != "document":
        kind = reply_kind(reply)
        if kind == "binary" and is_text_type(reply.content_type):
            # Binary bytes under a text type: this answer is broken, another step may not be.
            return Verdict("failed", "binary bytes under a text content type")
        if kind == "binary":
            return Verdict("binary", f"binary content ({reply.content_type or 'no content type'})")
        if kind is not None:
            return Verdict("document", f"document ({kind}): needs a document reader", kind)
    if (
        len(markdown) <= CHALLENGE_SCAN
        and "hang on, checking your connection - bgp.tools" in html[:CHALLENGE_SCAN].lower()
        and urlsplit(reply.final_url).hostname == "bgp.tools"
        and urlsplit(reply.final_url).path == "/captcha"
    ):
        return Verdict("challenge", "bgp.tools CAPTCHA page")
    if looks_blocked(markdown, html, ignore_login_prompt=ignore_login_prompt):
        wall = "Reddit login wall" if REDDIT_WALL in markdown.lower() else "challenge page"
        return Verdict("challenge", challenge_reason(reply, html) or wall)
    text = len(markdown.strip())
    if shape == "document":
        return Verdict("ok") if text else Verdict("thin", "no text in the document")
    # A redirect is still a stub at any length, even in a browser snapshot.
    # Parse short pages once for both redirects and mount evidence.
    scripts = None
    if (shape in {"http", "rendered"} and text < t.min_chars) or "http-equiv" in html.lower():
        scripts = _AppPage.parse(html)
        if scripts.redirect:
            return Verdict("shell", "meta refresh redirect", redirect=True)
    if text < t.min_chars:
        # A short loading skeleton is a shell, not a short page.
        if reason := loading_shell(markdown):
            return Verdict("shell", reason)
        # A short script app is a shell too: only a browser shows its content.
        if shape == "http" and scripts and (app := _script_verdict(scripts, html, text)):
            return app
        # Preserve selection and ties. Only the winning render carries this
        # warning. A lone placeholder needs independent script-app evidence.
        incomplete = ""
        if shape == "rendered" and scripts:
            lines = markdown.strip().splitlines()
            if scripts.strong and not scripts.strong_filled:
                incomplete = f"empty mount {scripts.strong}"
            elif len(lines) == 1 and _placeholder(lines[0]):
                app = _script_verdict(scripts, html, text)
                if app and app.kind == "shell":
                    incomplete = "loading placeholder"
        return Verdict("thin", f"thin page ({text} chars)", incomplete_render=incomplete)
    if shape == "http":
        if reason := needs_browser(markdown, html, t):
            return Verdict("shell", reason)
    elif shape == "rendered" and (reason := rendered_shell(markdown, html)):
        return Verdict("shell", reason)
    return Verdict("ok")
