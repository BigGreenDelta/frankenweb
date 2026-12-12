"""Score converter output against the corpus assertions and the bench expectations.

Standard library plus markdown-it-py, which parses the Markdown as CommonMark
with GFM tables, so structure inside code blocks never counts and lists in
block quotes do. The corpus assertions are judged the way the gate
judges the Markdown body (corpus/README.md); assertions about the envelope
rather than the Markdown (status, winners, cost, typed blocks other than
links, pagination) are not a converter's job and count as not applicable.
"""

import re
import statistics
from dataclasses import dataclass, field
from functools import lru_cache
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from fixtures import Page
from markdown_it import MarkdownIt
from markdown_it.token import Token

VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
SKIP_TEXT = frozenset(("script", "style", "noscript", "template"))
# Text inside these elements of the main element is kept apart, so expect.toml
# strings can be checked against the structure they claim: tables, lists, code.
WITHIN = {"tables": "table", "lists": "li", "code": "pre"}
NESTING = frozenset(("table", "li", "pre", "ul", "ol"))

# ---------------------------------------------------------------- HTML side


class MainRegion(HTMLParser):
    """Text and link targets inside and outside one main-content element.

    The element is the index-th one with the given tag whose attribute holds
    the value as a whole word (no attribute: any element with the tag). Only
    tags with the same name are counted to find its end, which survives the
    unclosed <p>, <li> and <td> tags real pages are full of. Inside it, an
    open <li> closes at the next <li> of the same list or at the list's end.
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
        self.open: list[str] = []  # NESTING elements open inside the main element
        self.within: dict[str, list[str]] = {key: [] for key in WITHIN}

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
            if tag == "li" and self.open and self.open[-1] == "li":
                self.open.pop()
            if tag in NESTING:
                self.open.append(tag)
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
        if self.depth and tag in NESTING and tag in self.open:
            while self.open.pop() != tag:
                pass
        if self.depth and tag == self.tag:
            self.depth -= 1
            if not self.depth:
                self.done = True

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        (self.inside if self.depth else self.outside).append(data)
        if self.depth:
            for key, tag in WITHIN.items():
                if tag in self.open:
                    self.within[key].append(data)


@dataclass(frozen=True)
class Region:
    found: bool
    inside: str
    outside: str
    links: tuple[str, ...]
    within: dict[str, str]  # WITHIN key -> text inside those elements of the main element


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def main_region(html: str, spec: dict[str, Any]) -> Region:
    parser = MainRegion(spec["tag"], spec.get("attr"), spec.get("value"), spec.get("index", 0))
    parser.feed(html)
    parser.close()
    return Region(
        found=parser.found,
        within={key: squash("".join(v)) for key, v in parser.within.items()},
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
MD = MarkdownIt("commonmark").enable("table")


@dataclass(frozen=True)
class Parsed:
    """What the scorer needs from one Markdown document, parsed as CommonMark."""

    links: tuple[str, ...]  # link destinations, images left out
    table_rows: tuple[str, ...]  # each row's cell texts joined with " | "
    list_items: tuple[str, ...]  # each item's own text, nested lists apart
    code: tuple[str, ...]  # fenced and indented code blocks


def inline_text(tok: Token) -> str:
    """The visible text of an inline token: no link targets, emphasis or code marks."""
    parts: list[str] = []
    for child in tok.children or []:
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return squash("".join(parts))


@lru_cache(maxsize=16)
def parse(md: str) -> Parsed:
    links: list[str] = []
    rows: list[str] = []
    items: list[str] = []
    code: list[str] = []
    row: list[str] | None = None
    open_items: list[list[str]] = []
    for tok in MD.parse(md):
        match tok.type:
            case "tr_open":
                row = []
            case "tr_close":
                if row is not None:
                    rows.append(" | ".join(row))
                row = None
            case "list_item_open":
                open_items.append([])
            case "list_item_close":
                items.append(" ".join(open_items.pop()))
            case "fence" | "code_block":
                code.append(tok.content.rstrip("\n"))
            case "inline":
                text = inline_text(tok)
                if row is not None:
                    row.append(text)
                elif open_items:
                    open_items[-1].append(text)
                for child in tok.children or []:
                    if child.type == "link_open":
                        href = child.attrGet("href")
                        if isinstance(href, str):
                            links.append(href)
    return Parsed(tuple(links), tuple(rows), tuple(items), tuple(code))


def link_targets(md: str) -> list[str]:
    return list(parse(md).links)


def table_rows(md: str) -> list[str]:
    return list(parse(md).table_rows)


def list_items(md: str) -> list[str]:
    return list(parse(md).list_items)


def code_blocks(md: str) -> list[str]:
    return list(parse(md).code)


def plain(text: str) -> str:
    """Markdown inline syntax removed from raw text, for the boilerplate check.

    It reads the whole output, code and raw HTML included: chrome anywhere counts.
    """
    text = IMAGE.sub("", text)
    text = re.sub(
        r"\[([^\]]*)\]\((?:<[^>]*>|(?:[^\s()]|\([^\s()]*\))*)(?:\s+[\"'(][^)]*)?\)", r"\1", text
    )
    text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|<>~])", r"\1", text)
    text = re.sub(r"[*`]+", "", text)
    text = re.sub(r"(?<!\w)_+|_+(?!\w)", "", text)  # emphasis, not snake_case
    return squash(text)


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
    rows = table_rows(md)
    for s in spec.get("tables", []):
        out.append(Check(f"table {s!r}", "tables", any(s in r for r in rows)))
    items = list_items(md)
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
