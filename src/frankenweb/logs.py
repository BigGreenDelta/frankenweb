"""Structured logs for the core: one JSON object per line on stderr.

What a line may carry is an allowlist: a fetch line has the domain (host only),
status, winning step and engine, cache hit and age, wall time, cost class and
credits, whether a session was applied and how many warnings came back. Never a
full URL, a query, page content, a cookie, a token or a session's contents.

As a second layer, a Redactor filter on the handler cleans every record that
reaches it, whatever logger wrote it:

- distinctive cookie values and identified cookie fields become <secret>.
- any URL is cut to its scheme and host: no user part, path, query or fragment.

Every record reaches it: setup() puts the one handler on the root logger, routes
uvicorn through it (serve() passes log_config=None) and takes the console handler
away from engine libraries that add their own (QUIET_LIBRARIES), which also log
below WARNING no more. An exception is logged by its type only.
"""

import html
import json
import logging
import re
import secrets
import sys
import threading
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from typing import Any, TextIO
from urllib.parse import quote, quote_plus

from .engines.base import Cookies

FETCH_FIELDS = (
    "tool",
    "domain",
    "status",
    "step",
    "engine",
    "cache",
    "cache_age_s",
    "wall_s",
    "cost_class",
    "credits",
    "session",
    "warnings",
)
# Engine libraries that log every URL they fetch at INFO, through a handler of their
# own: only WARNING and up, and only through ours.
QUIET_LIBRARIES = ("scrapling",)
_URL = re.compile(r"\b([a-z][a-z0-9+.-]*)://([^\s/?#<>\"\\]*)[^\s<>\"\\]*", re.IGNORECASE)


def _host_only(m: re.Match[str]) -> str:
    return f"{m.group(1)}://{m.group(2).rpartition('@')[2]}"


def cut_urls(text: str) -> str:
    """Every URL in text cut to scheme://host[:port]."""
    return _URL.sub(_host_only, text) if "://" in text else text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": round(record.created, 3),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        fields = getattr(record, "fw", None)
        if isinstance(fields, dict):
            out.update({k: fields[k] for k in FETCH_FIELDS if k in fields})
        if record.exc_info and record.exc_info[0] is not None:
            out["exc"] = record.exc_info[0].__name__
        return json.dumps(out, ensure_ascii=False, default=str)


_COOKIE_HEADER = re.compile(r"(?i)\b((?:set-)?cookie\s*:\s*)[^\r\n]*")
_MIN_DISTINCTIVE = 6
# JSON, stringified JSON, HTML-quoted JSON and a logged dict repr. Keep the
# source spans so surrounding Markdown and unrelated fields are untouched.
_RECORD_TOKEN = re.compile(
    r"""[{}]|(?P<quote>\\?"|'|&quot;|&#x27;)(?P<key>[\w.-]+)(?P=quote)"""
    r"""\s*:\s*(?P=quote)(?P<data>(?:(?!(?P=quote))(?:\\.|[^\\]))*)(?P=quote)"""
)


# Literal HTML delimiters stay in place when masking entity-encoded reflections.
_HTML_RUN = re.compile(r"""(?<![^<>"'])[^<>"'&]*+&[^<>"']*+""")
_INLINE = re.compile(
    r"</?(?:b|i|em|strong|span|u|s|small|mark|code|wbr|sub|sup)\b[^<>]*+>|<!--[^<>]*+-->",
    re.I,
)
# Only examine runs that contain inline formatting. Possessive matches keep
# repeated or unclosed tags from causing backtracking.
_INLINE_RUN = re.compile(
    rf"(?<![^<>])[^<>]*+(?:{_INLINE.pattern})(?:[^<>]++|{_INLINE.pattern})*+", re.I
)


def _forms(value: str) -> set[str]:
    encoded = {quote(value, safe=""), quote_plus(value)}
    lower = {re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), v) for v in encoded}
    return {value, html.escape(value), *encoded, *lower}


class CookieMask:
    """Match short preferences only as fields, never as substrings of prose or IDs."""

    def __init__(self, cookies: Cookies) -> None:
        # An alphanumeric stand-in survives HTML and Markdown conversion. Keep
        # the width of <secret> so restoring it never expands a clipped field.
        self._marker = secrets.token_hex(4) if cookies else ""
        self.fields: dict[str, set[str]] = {}
        self.patterns: list[re.Pattern[str]] = []
        short: dict[str, set[str]] = {}
        values: set[str] = set()
        for cookie in cookies:
            name, value = cookie["name"], cookie["value"]
            if not value:
                continue
            forms = _forms(value)
            self.fields.setdefault(name, set()).update(forms)
            if len(value) >= _MIN_DISTINCTIVE:
                values.update(forms)
            else:
                short.setdefault(name, set()).update(forms)
        self.values = sorted(values, key=len, reverse=True)
        for name, variants in short.items():
            options = "|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True))
            self.patterns.append(
                re.compile(
                    rf"""(?<![\w.-])(["']?{re.escape(name)}["']?\s*[:=]\s*["']?)"""
                    rf"""(?:{options})(?=$|[\s&;,#"'<>\]}})])"""
                )
            )

    def matches(self, name: object, value: object) -> bool:
        return (
            isinstance(name, str) and isinstance(value, str) and value in self.fields.get(name, ())
        )

    def _records(self, text: str, replacement: str) -> str:
        """Match sibling fields in either order, never across objects."""
        stack: list[dict[str, tuple[str, int, int]]] = []
        spans: list[tuple[int, int]] = []
        for token in _RECORD_TOKEN.finditer(text):
            if token[0] == "{":
                stack.append({})
            elif not stack:
                continue
            elif token[0] == "}":
                record = stack.pop()
                if "name" in record and "value" in record:
                    value, start, end = record["value"]
                    if self.matches(record["name"][0], value):
                        spans.append((start, end))
            elif token["key"] in ("name", "value"):
                data = token["data"]
                if token["quote"] == '"' and "\\" in data:
                    try:
                        data = json.loads(f'"{data}"')
                    except ValueError:
                        continue
                stack[-1][token["key"]] = (data, *token.span("data"))
        if not spans:
            return text
        parts: list[str] = []
        pos = 0
        for start, end in sorted(spans):
            parts.extend((text[pos:start], replacement))
            pos = end
        return "".join(parts) + text[pos:]

    def _mask(self, text: str, replacement: str) -> str:
        if self.fields and "name" in text and "value" in text and "{" in text:
            text = self._records(text, replacement)
        for value in self.values:
            text = text.replace(value, replacement)
        for pattern in self.patterns:
            text = pattern.sub(r"\g<1>" + replacement, text)
        return text

    def for_conversion(self, text: str) -> str:
        """Remove echoes before a parser can clip, reformat or escape them."""
        masked = self._mask(text, self._marker)
        if not self.fields:
            return masked

        def scrub(match: re.Match[str]) -> str:
            raw = match[0]
            # A block scanner joins data across inline tags before clipping.
            visible = _INLINE.sub("", raw) if "<" in raw else raw
            try:
                decoded = html.unescape(visible)
            except ValueError:
                # An excessively long numeric reference cannot be decoded safely.
                return self._marker
            clean = self._mask(decoded, self._marker)
            # Decoding must never turn quoted user text into tags or attributes.
            return html.escape(clean) if clean != decoded else raw

        if "&" in masked:
            masked = _HTML_RUN.sub(scrub, masked)
        if _INLINE.search(masked):
            masked = _INLINE_RUN.sub(scrub, masked)
        return masked

    def __call__(self, text: str) -> str:
        if self._marker:
            text = text.replace(self._marker, "<secret>")
        return self._mask(text, "<secret>")


class Redactor(logging.Filter):
    """Replaces known secret values in every record that passes the handler."""

    def __init__(self) -> None:
        super().__init__()
        self._active: set[CookieMask] = set()
        self._values: dict[str, frozenset[str]] = {}
        self._lock = threading.Lock()

    def hold(self, owner: str, values: Iterable[str]) -> None:
        """The secret values one owner (a session name) has in memory now."""
        kept = frozenset(
            form
            for v in values
            if isinstance(v, str) and len(v) >= _MIN_DISTINCTIVE
            for form in _forms(v)
        )
        with self._lock:
            if kept:
                self._values[owner] = kept
            else:
                self._values.pop(owner, None)

    @contextmanager
    def protect(self, cookies: Cookies) -> Generator[CookieMask]:
        """Pin this call's secrets through token changes, including encoded URLs."""
        mask = CookieMask(cookies)
        with self._lock:
            self._active.add(mask)
        try:
            yield mask
        finally:
            with self._lock:
                self._active.discard(mask)

    def drop(self, owner: str) -> None:
        with self._lock:
            self._values.pop(owner, None)

    def clear(self) -> None:
        with self._lock:
            self._values.clear()

    def scrub(self, text: str) -> str:
        # Cut the whole URL before a <secret> replacement can split its query.
        text = _COOKIE_HEADER.sub(r"\g<1><secret>", cut_urls(text))
        with self._lock:
            active = tuple(self._active)
            values = [v for vs in self._values.values() for v in vs]
        for mask in active:
            text = mask(text)
        for v in sorted(values, key=len, reverse=True):
            if v in text:
                text = text.replace(v, "<secret>")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        clean = self.scrub(message)
        if clean != message:
            record.msg, record.args = clean, None
        fields = getattr(record, "fw", None)
        if isinstance(fields, dict):
            record.fw = {k: self.scrub(v) if isinstance(v, str) else v for k, v in fields.items()}
        return True


REDACTOR = Redactor()


def _warnings_only(record: logging.LogRecord) -> bool:
    return record.levelno >= logging.WARNING


def quiet(name: str) -> None:
    """A library logger: WARNING and up only, through the root handler only.

    Works before or after the library is imported. The NullHandler keeps a library
    that adds its console handler only "if not logger.handlers" (scrapling) from
    adding it later, and the filter holds even if the library sets its level again.
    """
    logger = logging.getLogger(name)
    for old in list(logger.handlers):
        logger.removeHandler(old)
    logger.addHandler(logging.NullHandler())
    if _warnings_only not in logger.filters:
        logger.addFilter(_warnings_only)
    logger.setLevel(logging.WARNING)
    logger.propagate = True


def setup(level: int = logging.INFO) -> logging.StreamHandler[TextIO]:
    """JSON lines on stderr through the redactor, for the whole process."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(REDACTOR)
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    for name in QUIET_LIBRARIES:
        quiet(name)
    return handler


def fetch_line(logger: logging.Logger, **fields: Any) -> None:
    """One line per fetch; only FETCH_FIELDS are kept."""
    kept = {k: v for k, v in fields.items() if k in FETCH_FIELDS}
    logger.info("fetch", extra={"fw": kept})
