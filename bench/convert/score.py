"""Score converter output against the corpus assertions and the bench expectations.

Standard library only. The corpus assertions are judged the way the gate
judges the Markdown body (corpus/README.md); assertions about the envelope
rather than the Markdown (status, winners, cost, typed blocks other than
links, pagination) are not a converter's job and count as not applicable.
"""

import re
import statistics
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from fixtures import Page

VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
SKIP_TEXT = frozenset(("script", "style", "noscript", "template"))

# ---------------------------------------------------------------- HTML side


class MainRegion(HTMLParser):
    """Text and link targets inside and outside one main-content element.

    The element is the index-th one with the given tag whose attribute holds
    the value as a whole word (no attribute: any element with the tag). Only
    tags with the same name are counted to find its end, which survives the
    unclosed <p>, <li> and <td> tags real pages are full of.
    """

    def __init__(self, tag: str, attr: str | None = None, value: str | None = None, index: int = 0):
        super().__init__(convert_charrefs=True)
        self.tag, self.attr, self.value, self.index = tag, attr, value, index
        self.seen = 0
        self.depth = 0  # >0 while inside the element
        self.done = False
        self.found = False
        self.skip = 0
        self.inside: list[str] = []
        self.outside: list[str] = []
        self.links: list[str] = []

    def _matches(self, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        if tag != self.tag:
            return False
        if self.attr is None:
            return True
        got = dict(attrs).get(self.attr) or ""
        return self.value in got.split()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in SKIP_TEXT:
            self.skip += 1
        if self.depth:
            if tag == self.tag:
                self.depth += 1
            if tag == "a":
                href = dict(attrs).get("href")
                if href:
                    self.links.append(href)
            return
        if not self.done and self._matches(tag, attrs):
            if self.seen == self.index:
                self.depth = 1
                self.found = True
            self.seen += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in VOID or tag != self.tag:
            if tag == "a" and self.depth:
                href = dict(attrs).get("href")
                if href:
                    self.links.append(href)
            return
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TEXT and self.skip:
            self.skip -= 1
        if self.depth and tag == self.tag:
            self.depth -= 1
            if not self.depth:
                self.done = True

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        (self.inside if self.depth else self.outside).append(data)


@dataclass(frozen=True)
class Region:
    found: bool
    inside: str
    outside: str
    links: tuple[str, ...]


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def main_region(html: str, spec: dict[str, Any]) -> Region:
    parser = MainRegion(spec["tag"], spec.get("attr"), spec.get("value"), spec.get("index", 0))
    parser.feed(html)
    parser.close()
    return Region(
        found=parser.found,
        inside=squash("".join(parser.inside)),
        outside=squash("".join(parser.outside)),
        links=tuple(parser.links),
    )


def norm_url(base: str, href: str) -> str | None:
    href = href.strip().replace("\\", "")
    if not href or href.lower().startswith(("javascript:", "data:")):
        return None
    return unquote(urljoin(base, href))


# ---------------------------------------------------------------- Markdown side

IMAGE = re.compile(r"!\[[^\]]*\]\((?:<[^>]*>|[^)]*)\)")
# The URL of an inline link: <...>, or a run that may hold balanced parentheses.
INLINE_LINK = re.compile(r"\]\(\s*(?:<([^>]+)>|((?:[^\s()]|\([^\s()]*\))+))(?:\s+[\"'(][^)]*)?\)")
REF_LINK = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)", re.M)
AUTO_LINK = re.compile(r"<((?:https?|mailto):[^>\s]+)>")
TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
LIST_ITEM = re.compile(r"^(\s*)(?:[-*+•]|\d{1,3}[.)])\s+(.*)$")
FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")


def link_targets(md: str) -> list[str]:
    body = IMAGE.sub("", md)
    out = [a or b for a, b in INLINE_LINK.findall(body)]
    out += REF_LINK.findall(body)
    out += AUTO_LINK.findall(body)
    return out


def plain(text: str) -> str:
    """Markdown inline syntax removed: links become their text, no emphasis or code marks."""
    text = IMAGE.sub("", text)
    text = re.sub(
        r"\[([^\]]*)\]\((?:<[^>]*>|(?:[^\s()]|\([^\s()]*\))*)(?:\s+[\"'(][^)]*)?\)", r"\1", text
    )
    text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|<>~])", r"\1", text)
    text = re.sub(r"[*`]+", "", text)
    text = re.sub(r"(?<!\w)_+|_+(?!\w)", "", text)  # emphasis, not snake_case
    return squash(text)


# A GFM delimiter row: cells of dashes with optional colons, at least one pipe.
DELIMITER = re.compile(
    r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$|^\s*\|\s*:?-{3,}:?\s*\|\s*$"
)


def table_rows(md: str) -> list[str]:
    """Rows of GFM tables, with or without outer pipes, plus any line framed by pipes.

    A table without outer pipes is a header line, a delimiter row and the
    following lines that hold a pipe.
    """
    lines = md.splitlines()
    rows: set[int] = {i for i, line in enumerate(lines) if TABLE_ROW.match(line)}
    for i, line in enumerate(lines):
        if not DELIMITER.match(line):
            continue
        if i and "|" in lines[i - 1]:
            rows.add(i - 1)
        rows.add(i)
        j = i + 1
        while j < len(lines) and "|" in lines[j] and lines[j].strip():
            rows.add(j)
            j += 1
    return [lines[i] for i in sorted(rows)]


def list_items(md: str) -> list[str]:
    """Each list item with its continuation lines, up to a blank line or the next item."""
    items: list[str] = []
    current: list[str] | None = None
    for line in md.splitlines():
        m = LIST_ITEM.match(line)
        if m:
            if current is not None:
                items.append(" ".join(current))
            current = [m.group(2)]
        elif current is not None and line.strip() and not TABLE_ROW.match(line):
            current.append(line.strip())
        else:
            if current is not None:
                items.append(" ".join(current))
            current = None
    if current is not None:
        items.append(" ".join(current))
    return items


def code_blocks(md: str) -> list[str]:
    """Fenced blocks, and runs of lines indented by four spaces or a tab outside lists."""
    blocks: list[str] = []
    lines = md.splitlines()
    fence: str | None = None
    buf: list[str] = []
    indented: list[str] = []
    prev_blank = True
    in_list = False
    for line in lines:
        m = FENCE.match(line)
        if fence is not None:
            # CommonMark: the closing fence uses the same character, at least as many times.
            if (
                m
                and m.group(1)[0] == fence[0]
                and len(m.group(1)) >= len(fence)
                and not line.strip()[len(m.group(1)) :]
            ):
                blocks.append("\n".join(buf))
                fence, buf = None, []
            else:
                buf.append(line)
            continue
        if m:
            fence = m.group(1)
            continue
        if LIST_ITEM.match(line):
            in_list = True
        elif not line.strip():
            pass
        elif not line.startswith((" ", "\t")):
            in_list = False
        if (
            (line.startswith("    ") or line.startswith("\t"))
            and (indented or prev_blank)
            and not in_list
        ):
            indented.append(line.strip())
        elif indented and line.strip():
            blocks.append("\n".join(indented))
            indented = []
        prev_blank = not line.strip()
    if indented:
        blocks.append("\n".join(indented))
    if fence is not None and buf:
        blocks.append("\n".join(buf))
    return blocks


# ---------------------------------------------------------------- assertions


@dataclass(frozen=True)
class Check:
    name: str
    group: str  # corpus | tables | lists | code | boilerplate | b2
    passed: bool
    detail: str = ""


@dataclass
class PageScore:
    id: str
    stress: bool
    chars: int
    checks: list[Check] = field(default_factory=list)
    links_main: int = 0
    links_kept: int = 0
    error: str = ""

    def group(self, name: str) -> list[Check]:
        return [c for c in self.checks if c.group == name]

    @property
    def corpus_ok(self) -> bool:
        return not self.error and all(c.passed for c in self.group("corpus"))


def corpus_checks(page: Page, md: str) -> list[Check]:
    exp = page.expect
    out: list[Check] = []
    if "min_chars" in exp:
        n = exp["min_chars"]
        out.append(Check(f"min_chars {n}", "corpus", len(md) >= n, f"{len(md)} chars"))
    for s in exp.get("must_contain", []):
        # The Markdown format opens with front matter that holds the title (plan 8.3).
        detail = "title only" if s not in md and s in page.title else ""
        out.append(Check(f"must_contain {s!r}", "corpus", s in md or s in page.title, detail))
    for s in exp.get("must_not_contain", []):
        out.append(Check(f"must_not_contain {s!r}", "corpus", s not in md))
    targets = link_targets(md)
    for block in exp.get("blocks", []):
        if block["type"] == "links" and "min_items" in block:
            n = block["min_items"]
            out.append(Check(f"links >= {n}", "corpus", len(targets) >= n, f"{len(targets)} links"))
    for check in exp.get("checks", []):
        name = check["name"]
        if name == "quote-count":
            n = md.count("“")
            out.append(Check(f"quote-count {check['min']}", "corpus", n >= check["min"], f"{n}"))
        elif name == "story-count":
            ids = {m for t in targets for m in re.findall(r"item\?id=(\d+)", t)}
            n = len(ids)
            out.append(Check(f"story-count {check['min']}", "corpus", n >= check["min"], f"{n}"))
        elif name == "fragment-links-keep-path":
            ok, detail = fragment_links_keep_path(page.url, targets)
            out.append(Check("fragment-links-keep-path", "b2", ok, detail))
    return out


def fragment_links_keep_path(url: str, targets: list[str]) -> tuple[bool, str]:
    """B2: a link to a #fragment of this page names the page path, not a bare #fragment."""
    bare = [t for t in targets if t.startswith("#")]
    path = urlsplit(url).path.rsplit("/", 1)[-1]
    kept = [t for t in targets if "#" in t and not t.startswith("#") and path in t]
    if bare:
        return False, f"{len(bare)} bare #fragment links"
    return bool(kept), f"{len(kept)} fragment links with the page path"


def bench_checks(page: Page, md: str) -> list[Check]:
    spec = page.bench
    out: list[Check] = []
    rows = [plain(r) for r in table_rows(md)]
    for s in spec.get("tables", []):
        out.append(Check(f"table {s!r}", "tables", any(s in r for r in rows)))
    items = [plain(i) for i in list_items(md)]
    for s in spec.get("lists", []):
        out.append(Check(f"list {s!r}", "lists", any(s in i for i in items)))
    blocks = code_blocks(md)
    for s in spec.get("code", []):
        out.append(Check(f"code {s!r}", "code", any(s in b for b in blocks)))
    flat = plain(md)
    for s in spec.get("boilerplate", []):
        out.append(Check(f"no boilerplate {s!r}", "boilerplate", s not in flat))
    return out


def links_kept(page: Page, md: str) -> tuple[int, int]:
    """(main-content links found in the Markdown, main-content links in the page)."""
    spec = page.bench.get("main")
    if not spec:
        return 0, 0
    region = main_region(page.html, spec)
    want = {u for h in region.links if (u := norm_url(page.url, h))}
    got = {u for t in link_targets(md) if (u := norm_url(page.url, t))}
    return len(want & got), len(want)


def score_page(page: Page, md: str, error: str = "") -> PageScore:
    ps = PageScore(id=page.id, stress=page.stress, chars=len(md), error=error)
    ps.checks = corpus_checks(page, md)
    if not page.stress:
        ps.checks += bench_checks(page, md)
        ps.links_kept, ps.links_main = links_kept(page, md)
    return ps


# ---------------------------------------------------------------- summary


@dataclass
class Summary:
    pipeline: str
    corpus_passed: int
    corpus_total: int
    corpus_strict: int  # passed without the title fallback: must_contain in the body only
    pages_ok: int
    pages: int
    groups: dict[str, tuple[int, int]]  # group -> (passed, total)
    links_kept: float  # mean share of main-content links kept
    stress_ok: int
    stress_pages: int
    ms_page: float  # median over the headline pages
    ms_stress: float  # median over the stress pages
    errors: list[str]


def summarise(pipeline: str, scores: list[PageScore], timings: dict[str, float]) -> Summary:
    head = [s for s in scores if not s.stress]
    stress = [s for s in scores if s.stress]
    corpus = [c for s in head for c in s.group("corpus")]
    groups = {}
    for g in ("tables", "lists", "code", "boilerplate", "b2"):
        cs = [c for s in head for c in s.group(g)]
        groups[g] = (sum(c.passed for c in cs), len(cs))
    shares = [s.links_kept / s.links_main for s in head if s.links_main]

    def median_ms(ids: list[str]) -> float:
        vals = [timings[i] * 1000 for i in ids if i in timings]
        return statistics.median(vals) if vals else float("nan")

    return Summary(
        pipeline=pipeline,
        corpus_passed=sum(c.passed for c in corpus),
        corpus_strict=sum(c.passed and c.detail != "title only" for c in corpus),
        corpus_total=len(corpus),
        pages_ok=sum(s.corpus_ok for s in head),
        pages=len(head),
        groups=groups,
        links_kept=statistics.fmean(shares) if shares else 0.0,
        stress_ok=sum(s.corpus_ok for s in stress),
        stress_pages=len(stress),
        ms_page=median_ms([s.id for s in head]),
        ms_stress=median_ms([s.id for s in stress]),
        errors=[f"{s.id}: {s.error}" for s in scores if s.error],
    )
