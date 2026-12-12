"""Small Markdown tokens shared by normalisation and pagination."""

import re
from collections.abc import Iterator

ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]++(.*))?$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
LINK = re.compile(r"!?\[([^\[\]\n]*)\]\((?:[^()\n]++|\([^()\n]*\))*+\)")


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
    ticks = list(re.finditer(r"`+", text))
    next_tick: dict[int, int] = {}
    closing: dict[int, int] = {}
    for i in reversed(range(len(ticks))):
        length = ticks[i].end() - ticks[i].start()
        if length in next_tick:
            closing[i] = next_tick[length]
        next_tick[length] = i
    i = 0
    while i < len(ticks):
        if i in closing:
            j = closing[i]
            yield ticks[i].start(), ticks[j].end()
            i = j
        i += 1
