"""Small Markdown tokens shared by normalisation and pagination."""

import re
from collections import Counter
from collections.abc import Iterator

ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]++(.*))?$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
LINK = re.compile(r"!?\[([^\[\]\n]*)\]\((?:[^()\n]++|\([^()\n]*\))*+\)")


def utf8(text: str) -> str:
    """text without lone surrogates: half an emoji in a page's JSON has no UTF-8 form."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return text.encode("utf-8", "replace").decode()
    return text


def heading_text(match: re.Match[str]) -> str:
    # Strip each separated closing hash run, preserving attached hashes like C#.
    text = (match.group(2) or "").rstrip()
    end = len(text)
    while end and text[end - 1] == "#":
        i = end
        while i and text[i - 1] == "#":
            i -= 1
        if i and text[i - 1] not in " \t":
            break
        while i and text[i - 1] in " \t":
            i -= 1
        end = i
    return text[:end]


def code_spans(text: str) -> Iterator[tuple[int, int]]:
    """Pair runs of exactly the same length, skipping unmatched openers."""
    # Count delimiter lengths so even a line of alternating delimiters
    # and letters needs no list of every match and its closing index.
    remaining = Counter(len(m.group()) for m in re.finditer(r"`+", text))
    opening = start = 0
    for tick in re.finditer(r"`+", text):
        length = len(tick.group())
        remaining[length] -= 1
        if length == opening:
            yield start, tick.end()
            opening = 0
        elif not opening and remaining[length]:
            start = tick.start()
            opening = length
