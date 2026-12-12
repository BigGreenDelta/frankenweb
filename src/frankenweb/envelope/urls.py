"""Bounded URL resolution for page metadata, Markdown and generic blocks."""

from urllib.parse import urljoin, urlsplit

URL_MAX = 4096


def warn(warnings: list[str] | None, message: str) -> None:
    if warnings is not None and message not in warnings:
        warnings.append(message)


def resolve(base: str, raw: str | None, warnings: list[str] | None = None) -> str:
    if not raw:
        return ""
    if len(raw) > URL_MAX or len(base) > URL_MAX:
        warn(warnings, "skipped oversized URL")
        return ""
    target = raw.strip()
    if not target or any(ord(c) < 32 or ord(c) == 127 for c in target):
        return ""
    try:
        result = urljoin(base, target)
        parsed = urlsplit(result)
        if parsed.scheme in ("javascript", "vbscript", "data"):
            return ""
        if parsed.scheme in ("http", "https") and not parsed.hostname:
            return ""
        _ = parsed.port  # malformed and out-of-range ports raise ValueError
    except ValueError:
        return ""
    if len(result) > URL_MAX:
        warn(warnings, "skipped oversized URL")
        return ""
    return result
