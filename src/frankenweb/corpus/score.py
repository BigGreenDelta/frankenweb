"""Check S5.1 assertions inside the core. Only fixed failure codes leave it."""

import json
import math
import re
from urllib.parse import urlsplit

from ..chains import Attempt
from ..envelope.blocks import markdown_tables
from ..envelope.render import RenderOpts, render
from ..envelope.sections import headings
from ..envelope.types import (
    Block,
    EngineRef,
    Envelope,
    Images,
    Links,
    ProductFacts,
    Table,
    Variants,
)
from . import DEFAULT_BUDGET, Case


def matches(block: Block, spec: dict) -> bool:
    if block.type != spec["type"]:
        return False
    rows = getattr(block, "rows", [])
    if not spec.get("min_rows", 0) <= len(rows) <= spec.get("max_rows", math.inf):
        return False
    if len(getattr(block, "items", [])) < spec.get("min_items", 0):
        return False
    if spec.get("priced") or "currency" in spec:
        prices = [block.price] if isinstance(block, ProductFacts) else [r.price for r in rows]
        return bool(prices) and all(
            p
            and math.isfinite(p.amount)
            and p.amount > 0
            and p.currency == spec.get("currency", p.currency)
            for p in prices
        )
    return True


def paginates(env: Envelope, entry: str | None, minimum: int) -> bool:
    cursor = None
    offset = 0
    for n in range(1, 1001):
        opts = RenderOpts(("json",), max_chars=30_000, cursor=cursor, fields=("body",))
        page = render(env, opts, entry)
        text = json.loads(page.texts[0])["markdown"]
        if not text or not env.markdown.startswith(text, offset):
            return False
        offset += len(text)
        cursor = page.next_cursor
        if not cursor:
            return not page.truncated and n >= minimum and offset == len(env.markdown)
    return False


def check(env: Envelope, spec: dict, entry: str | None) -> bool:
    md = env.markdown
    minimum = spec.get("min", 1)
    links = [i.href for b in env.blocks if isinstance(b, Links) for i in b.items]
    match spec["name"]:
        case "paginates":
            return paginates(env, entry, minimum)
        case "sections":
            name = spec["value"]
            opts = RenderOpts(("json",), sections=(name,), fields=("body",))
            part = json.loads(render(env, opts).texts[0])["markdown"]
            first, *rest = list(headings(part)) or [None]
            return bool(
                first
                and name in first.text
                and first.start == 0
                and all(h and h.level > first.level for h in rest)
            )
        case "fragment-links-keep-path":
            target = urlsplit(env.final_url)
            fragments = [urlsplit(h) for h in re.findall(r"\]\(([^)\s]*#[^)\s]+)", md)]
            return any(
                f.netloc == target.netloc and f.path == target.path for f in fragments
            ) and all(f.path not in ("", "/") for f in fragments)
        case "no-zip-bytes":
            return "PK\x03\x04" not in md and "[Content_Types].xml" not in md
        case "parsed-locally":
            return bool(env.engine and env.engine.step == "docs")
        case "raw-passthrough":
            return bool(re.search(r"(?m)^==+[^=\n].*?==+\s*$", md) or "[[" in md or "{{" in md)
        case "not-page-frame":
            return bool(
                env.title.strip()
                and "## Product facts" in md
                and any(isinstance(b, ProductFacts) and b.price for b in env.blocks)
            )
        case "whose-prices-line":
            line = next((s for s in md.splitlines() if s.startswith("- **Prices:**")), "")
            return (
                "your own, logged in" in line
                if spec["value"] == "logged-in"
                else "logged out" in line and "new-shopper" in line
            )
        case "sku-table":
            lines = md.partition("| SKU |")[2].splitlines()
            skus = {
                s.rstrip("| ").rsplit("|", 1)[-1].strip() for s in lines[2:] if s.startswith("| ")
            }
            return any(
                isinstance(b, Variants) and len(skus & {r.sku for r in b.rows if r.sku}) >= minimum
                for b in env.blocks
            )
        case "description-image-ocr":
            return any(i.ocr.strip() for b in env.blocks if isinstance(b, Images) for i in b.items)
        case "comment-depth":
            return any(
                len(line) - len(line.lstrip(" ")) >= 2 * minimum
                for line in md.splitlines()
                if line.lstrip().startswith("- **u/")
            )
        case "post-count":
            return len(set(links)) >= minimum
        case "story-count":
            return len(set(re.findall(r"\bitem\?id=(\d+)", md))) >= minimum
        case "quote-count":
            return md.count("“") >= minimum and md.count("”") >= minimum
        case "file-list":
            return md.partition("## Files (")[2].count("\n- ") >= minimum
        case "counts":
            return all(re.search(rf"\b{key} \d", md) for key in ("Likes", "Collects", "Downloads"))
        case _:
            raise ValueError("unknown check")


def risk_grid(blocks: list[Block]) -> bool:
    """The second label spans two columns. The third position must stay blank."""
    labels = [
        "Facility / Activity",
        "Identify the hazards",
        "",
        "Who/what may be harmed",
        "Risk likelihood",
        "Severity of harm",
        "Overall risk",
        "Existing control measures",
        "Recommendations/ further action required",
    ]

    def plain(cell: str) -> str:
        text = " ".join(cell.split())
        return re.sub(r"^(\*\*|__)(.+)\1$", r"\2", text).strip()

    # Either a heading or a body row can hold the labels. Ignore unused
    # form rows but reject another, contradictory projection of the grid.
    tables = [b for b in blocks if isinstance(b, Table)]
    if len(tables) != 1:
        return False
    table = tables[0]
    populated = []
    for row in (table.columns, *table.rows):
        if len(row) != len(labels):
            return False
        cells = [plain(cell) for cell in row]
        if any(cells):
            populated.append(cells)
    return populated == [labels]


def _document_history(attempts: list[Attempt], reader: str) -> bool:
    """One winning reader, immediately after successful byte acquisition."""
    if not attempts:
        return False
    *before, last = attempts
    if (last.step, last.engine, last.outcome) != ("docs", reader, "ok"):
        return False
    if reader == "firecrawl-local":
        # The offline baseline can read a URL directly with Docling absent.
        if before and (before[-1].step, before[-1].engine, before[-1].outcome) == (
            "docs",
            "docling",
            "skipped",
        ):
            before.pop()
        if not before:
            return True
    if not before:
        return False
    acquisition = before.pop()
    if acquisition.outcome != "document" or not acquisition.engine:
        return False
    if acquisition.step == "http":
        return all(
            a.step == "http" and a.outcome in ("blocked", "error", "skipped") for a in before
        )
    if acquisition.step == "vpn":
        return any(a.outcome in ("blocked", "error") for a in before) and all(
            a.step in ("http", "browser", "stealth", "vpn")
            and a.outcome in ("blocked", "error", "skipped")
            for a in before
        )
    return False


def failures(
    case: Case,
    env: Envelope,
    attempts: list[Attempt],
    entry: str | None,
    *,
    document_reader: EngineRef | None = None,
) -> list[str]:
    exp = case["expect"]
    ran = {a.step for a in attempts if a.outcome != "skipped"}
    winner = env.engine.step if env.engine else ""
    text = env.markdown
    tests = {
        "status": env.status in exp["status"],
        "min_chars": len(env.markdown) >= exp.get("min_chars", 0),
        "content_type": env.content_type.startswith(exp.get("content_type", "")),
        "final_url_contains": exp.get("final_url_contains", "") in env.final_url,
        "winners": winner in exp.get("winners", [winner]),
        "forbid_steps": ran.isdisjoint(exp.get("forbid_steps", [])),
        "cost": env.cost.cost_class == "free"
        and env.cost.credits == 0
        and "paid" not in ran
        and winner != "paid"
        and all(a.cost_class == "free" and a.credits == 0 for a in attempts),
        "max_wall_s": 0 <= env.cost.wall_s <= exp.get("max_wall_s", DEFAULT_BUDGET),
    }
    # Preserve each failed requirement. Losing a second price or phrase is
    # a regression even when the first one was already missing on live.
    for name in ("must_contain", "must_not_contain", "blocks"):
        items = exp.get(name, [])
        for index, item in enumerate(items):
            label = name if len(items) == 1 else f"{name}[{index}]"
            if name == "blocks":
                tests[label] = sum(matches(b, item) for b in env.blocks) >= item.get("min_count", 1)
            else:
                tests[label] = (item in text) == (name == "must_contain")
    if case.get("id") == "govuk-docx":
        tests["blocks"] = (
            tests.get("blocks", True) and risk_grid(env.blocks) and risk_grid(markdown_tables(text))
        )
    if document_reader is not None and case.get("kind") in ("pdf", "arxiv-pdf", "docx"):
        # HTTP discovery can precede conversion. Neither a retry nor a
        # recovered primary failure proves that the first reader worked.
        tests["winners"] = (
            tests["winners"]
            and env.status == "ok"
            and not env.from_cache
            and bool(document_reader.version)
            and env.engine == document_reader
            and env.tiers_tried == [a.label() for a in attempts]
            and _document_history(attempts, document_reader.id)
        )
    bad = [name for name, ok in tests.items() if not ok]
    return bad + [s["name"] for s in exp.get("checks", []) if not check(env, s, entry)]
