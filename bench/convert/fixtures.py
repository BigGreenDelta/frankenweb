"""Load the HTML pages of the offline corpus for the converter bake-off.

Standard library only, so the tests in tests/bench/ run in the main project
environment without the candidate libraries.
"""

import gzip
import html as htmllib
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CORPUS_DIR = ROOT / "corpus"
CORPUS_TOML = CORPUS_DIR / "corpus.toml"
FIXTURES = CORPUS_DIR / "fixtures"
EXPECT_TOML = Path(__file__).resolve().parent / "expect.toml"

# Cases whose fixture is the full HTML page the assertions are about. They make
# the headline score.
HEADLINE = (
    "example-domain",
    "wikipedia-article",
    "govuk-guidance",
    "arxiv-abstract",
    "mdn-reference",
    "quotes-static",
    "books-product",
    "python-docs-asyncio-task",
    "hn-front",
    "python-docs-stdtypes",
)
# Large real-world product pages. In the router a site route reads them, so
# they only count for speed and robustness (title and length), not the score.
STRESS = ("amazon-variants-1d", "amazon-variants-2d", "amazon-frame-only")


@dataclass(frozen=True)
class Page:
    id: str
    url: str
    html: str
    title: str  # the page's <title>: the envelope carries it in the Markdown front matter
    expect: dict[str, Any]  # [case.expect] from corpus.toml
    bench: dict[str, Any] = field(default_factory=dict)  # this page's table in expect.toml
    stress: bool = False


def load_corpus(path: Path = CORPUS_TOML) -> dict[str, dict[str, Any]]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return {case["id"]: case for case in data["case"]}


def load_expect(path: Path = EXPECT_TOML) -> dict[str, dict[str, Any]]:
    return tomllib.loads(path.read_text(encoding="utf-8"))["page"]


def charset(content_type: str) -> str:
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value:
            return value.strip("\"'")
    return "utf-8"


def read_html(case_id: str, fixtures: Path = FIXTURES) -> str:
    """The first recorded body of a case, decoded as text."""
    folder = fixtures / case_id
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    exchange = manifest["exchanges"][0]
    raw = (folder / exchange["body"]).read_bytes()
    if exchange["stored"] == "gzip":
        raw = gzip.decompress(raw)
    content_type = exchange.get("headers", {}).get("content-type", "")
    return raw.decode(charset(content_type), errors="replace")


TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)


def page_title(html: str) -> str:
    m = TITLE.search(html)
    return re.sub(r"\s+", " ", htmllib.unescape(m.group(1))).strip() if m else ""


def load_pages(ids: tuple[str, ...] | None = None) -> list[Page]:
    corpus = load_corpus()
    expect = load_expect()
    wanted = ids if ids is not None else HEADLINE + STRESS
    pages = []
    for case_id in wanted:
        case = corpus[case_id]
        html = read_html(case_id)
        pages.append(
            Page(
                id=case_id,
                url=case["url"],
                html=html,
                title=page_title(html),
                expect=case["expect"],
                bench=expect.get(case_id, {}),
                stress=case_id in STRESS,
            )
        )
    return pages
