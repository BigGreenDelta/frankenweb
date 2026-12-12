"""Structured logs for the core: one JSON object per line on stderr.

What a line may carry is an allowlist: a fetch line has the domain (host only),
status, winning step and engine, cache hit and age, wall time, cost class and
credits, whether a session was applied and how many warnings came back. Never a
full URL, a query, page content, a cookie, a token or a session's contents.

As a second layer, a Redactor filter on the handler replaces any value it was told
about (the cookie values of the sessions in memory) with <secret> in every
message, whatever logger wrote it. An exception is logged by its type only.
"""

import json
import logging
import sys
import threading
from collections.abc import Iterable
from typing import Any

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
MIN_SECRET = 6  # shorter values would redact ordinary words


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


class Redactor(logging.Filter):
    """Replaces known secret values in every record that passes the handler."""

    def __init__(self) -> None:
        super().__init__()
        self._values: dict[str, frozenset[str]] = {}
        self._lock = threading.Lock()

    def hold(self, owner: str, values: Iterable[str]) -> None:
        """The secret values one owner (a session name) has in memory now."""
        kept = frozenset(v for v in values if isinstance(v, str) and len(v) >= MIN_SECRET)
        with self._lock:
            if kept:
                self._values[owner] = kept
            else:
                self._values.pop(owner, None)

    def drop(self, owner: str) -> None:
        with self._lock:
            self._values.pop(owner, None)

    def clear(self) -> None:
        with self._lock:
            self._values.clear()

    def scrub(self, text: str) -> str:
        with self._lock:
            values = [v for vs in self._values.values() for v in vs]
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


def setup(level: int = logging.INFO) -> logging.Handler:
    """JSON lines on stderr through the redactor, for the whole process."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(REDACTOR)
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    return handler


def fetch_line(logger: logging.Logger, **fields: Any) -> None:
    """One line per fetch; only FETCH_FIELDS are kept."""
    kept = {k: v for k, v in fields.items() if k in FETCH_FIELDS}
    logger.info("fetch", extra={"fw": kept})
