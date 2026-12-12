"""Print the Markdown tables for RESULTS.md from the committed result files.

uv run spikes/obscura/report.py
"""

import json
import statistics
from pathlib import Path
from typing import Any

from metrics import markdown_table

RESULTS = Path(__file__).resolve().parent / "results"
ENGINES = ["chromium", "obscura-stealth", "obscura-plain"]


def probe_table() -> str:
    runs = {
        name: json.loads((RESULTS / f"probe-{name}.json").read_text())["checks"] for name in ENGINES
    }
    rows = []
    for i, check in enumerate(runs["chromium"]):
        rows.append([check["check"], *(runs[e][i]["status"] for e in ENGINES)])
    return markdown_table(["check", *ENGINES], rows)


def live_table() -> str:
    data: list[dict[str, Any]] = json.loads((RESULTS / "live.json").read_text())
    rows = []
    for r in data:
        if "skipped" in r:
            rows.append([r["id"], r["engine"], "skipped: " + r["skipped"]] + [""] * 5)
            continue
        if "error" in r:
            rows.append([r["id"], r["engine"], r["error"]] + [""] * 5)
            continue
        extra = []
        if "quotes" in r:
            extra.append(f"quotes={r['quotes']}")
        if "variant_rows" in r:
            extra.append(f"variants={r['variant_rows']}")
        if r.get("block"):
            extra.append(f"block={r['block']}")
        if r.get("idle_timeout"):
            extra.append("idle timeout")
        if r.get("ready_timeout"):
            extra.append("ready timeout")
        if r.get("xhr_hosts"):
            extra.append("xhr=" + ",".join(f"{h}:{n}" for h, n in r["xhr_hosts"].items()))
        missing = ", ".join(r["missing"]) if r["missing"] else "-"
        rows.append(
            [
                r["id"],
                r["engine"],
                r["status"],
                r["text_chars"],
                r["load_s"],
                r["total_s"],
                missing,
                "; ".join(extra) or "-",
            ]
        )
    header = ["case", "engine", "HTTP", "text chars", "load s", "total s", "missing", "notes"]
    return markdown_table(header, rows)


def live_summary() -> str:
    data = [r for r in json.loads((RESULTS / "live.json").read_text()) if "load_s" in r]
    rows = []
    for e in ENGINES:
        mine = [r for r in data if r["engine"] == e]
        if not mine:
            continue
        rss = [r["rss_mb"] for r in mine if "rss_mb" in r]
        rows.append(
            [
                e,
                len(mine),
                round(statistics.median(r["load_s"] for r in mine), 2),
                round(sum(r["load_s"] for r in mine), 1),
                sum(1 for r in mine if not r["missing"] and not r.get("block")),
                f"{max(rss):.0f}" if rss else "-",
            ]
        )
    header = [
        "engine",
        "pages",
        "median load s",
        "sum load s",
        "all text found",
        "highest RSS after a page, MB",
    ]
    return markdown_table(header, rows)


if __name__ == "__main__":
    print(probe_table(), end="\n\n")
    print(live_summary(), end="\n\n")
    print(live_table())
