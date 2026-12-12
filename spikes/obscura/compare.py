"""Live comparison: Obscura against Chromium on public corpus URLs.

    OBSCURA_BIN=... OBSCURA_PLAIN_BIN=... uv run spikes/obscura/compare.py --out live.json

One pass per engine per URL, spaced out by the corpus pace. No sessions, no
AliExpress, no retries. An Amazon soft block stops every later Amazon fetch.
Only numbers go into the output: no page content, no cookies.
"""

import argparse
import asyncio
import json
import sys
import time
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Browser, Response, async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import metrics  # noqa: E402
from launch import Obscura, env_binary  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]

# Corpus cases this spike fetches live. Public pages only, no logged-in sessions.
CASES = [
    "example-domain",
    "wikipedia-article",
    "python-docs-asyncio-task",
    "hn-front",
    "books-product",
    "quotes-js",
    "quotes-js-delayed",
    "thingiverse-benchy",
    "pmc-article-page",
    "amazon-variants-1d",
    "amazon-variants-2d",
]
ENGINES = ("chromium", "obscura-stealth", "obscura-plain")
# Engines skipped for a case: keep Amazon traffic to the stealth build and Chromium.
SKIP = {"obscura-plain": {"amazon-variants-1d", "amazon-variants-2d"}}
# A selector that marks a script shell as filled, per case.
READY = {"quotes-js": ".quote", "quotes-js-delayed": ".quote"}
GOTO_TIMEOUT_MS = 45000
IDLE_TIMEOUT_MS = 15000
READY_TIMEOUT_MS = 20000
SETTLE_MS = 1500


def load_cases() -> list[dict[str, Any]]:
    data = tomllib.loads((ROOT / "corpus" / "corpus.toml").read_text())
    by_id = {c["id"]: c for c in data["case"]}
    return [by_id[i] for i in CASES]


def pace_for(url: str) -> float:
    data = tomllib.loads((ROOT / "corpus" / "corpus.toml").read_text())
    pace = data["run"]["pace_s"]
    host = urlsplit(url).hostname or ""
    for domain, seconds in pace.items():
        if domain != "default" and (host == domain or host.endswith("." + domain)):
            return float(seconds)
    return float(pace["default"])


async def fetch(
    browser: Browser,
    case: dict[str, Any],
    wait_text: str | None = None,
    keep_html: Path | None = None,
    engine: str = "",
) -> dict[str, Any]:
    """One fetch of a case. wait_text: also wait up to READY_TIMEOUT_MS for that text
    in the body (the Thingiverse follow-up). keep_html: save the page there, outside
    the repo, so the numbers can be recounted without a refetch."""
    url = case["url"]
    ctx = await browser.new_context()
    page = await ctx.new_page()
    hosts: dict[str, int] = {}

    def on_response(resp: Response) -> None:
        if resp.request.resource_type in ("xhr", "fetch"):
            host = urlsplit(resp.url).hostname or "?"
            hosts[host] = hosts.get(host, 0) + 1

    page.on("response", on_response)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    out: dict[str, Any] = {"id": case["id"]}
    t0 = time.monotonic()
    try:
        resp = await page.goto(url, wait_until="load", timeout=GOTO_TIMEOUT_MS)
        out["status"] = resp.status if resp else None
        out["load_s"] = round(time.monotonic() - t0, 2)
        try:
            await page.wait_for_load_state("networkidle", timeout=IDLE_TIMEOUT_MS)
        except Exception:
            out["idle_timeout"] = True
        if sel := READY.get(case["id"]):
            try:
                await page.wait_for_selector(sel, timeout=READY_TIMEOUT_MS)
            except Exception:
                out["ready_timeout"] = True
        if wait_text:
            try:
                await page.wait_for_function(
                    "(t) => document.body && document.body.innerText.includes(t)",
                    arg=wait_text,
                    timeout=READY_TIMEOUT_MS,
                )
                out["wait_text_found"] = True
            except Exception:
                out["wait_text_found"] = False
        await page.wait_for_timeout(SETTLE_MS)
        html = await page.content()
        out["total_s"] = round(time.monotonic() - t0, 2)
        if keep_html:
            keep_html.mkdir(parents=True, exist_ok=True)
            (keep_html / f"{case['id']}.{engine}.html").write_text(html)
        text = metrics.html_text(html)
        expect = case.get("expect", {})
        out |= {
            "final_host": urlsplit(page.url).hostname,
            "html_chars": len(html),
            "text_chars": len(text),
            "missing": metrics.missing(text, expect.get("must_contain", [])),
            "min_chars": expect.get("min_chars"),
            "title_chars": len(metrics.page_title(html)),
            "block": metrics.soft_block(html),
            "xhr_hosts": hosts,
            "pageerrors": len(errors),
        }
        if case["id"].startswith("quotes"):
            out["quotes"] = metrics.quote_count(html)
        if case["id"].startswith("amazon"):
            out["variant_rows"] = metrics.amazon_variant_rows(html)
    except Exception as e:
        msg = [line.strip() for line in str(e).splitlines() if line.strip()]
        out["error"] = f"{type(e).__name__}: {' | '.join(msg[:2])}"[:200]
        out["total_s"] = round(time.monotonic() - t0, 2)
    finally:
        await ctx.close()
    return out


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument(
        "--workdir", type=Path, required=True, help="throwaway dir for the obscura child"
    )
    ap.add_argument("--only", nargs="*", help="case ids to run (default: all)")
    ap.add_argument("--engines", nargs="*", default=list(ENGINES), choices=ENGINES)
    ap.add_argument("--wait-text", help="also wait for this text in the body (20 s cap)")
    ap.add_argument("--keep-html", type=Path, help="save each page here (never in the repo)")
    args = ap.parse_args()
    cases = [c for c in load_cases() if not args.only or c["id"] in args.only]
    servers: dict[str, Obscura] = {}
    if "obscura-stealth" in args.engines:
        servers["obscura-stealth"] = Obscura(env_binary("OBSCURA_BIN"), args.workdir / "stealth")
    if "obscura-plain" in args.engines:
        servers["obscura-plain"] = Obscura(
            env_binary("OBSCURA_PLAIN_BIN"), args.workdir / "plain", stealth=False
        )
    results: list[dict[str, Any]] = []
    amazon_blocked = False
    async with async_playwright() as p:
        browsers: dict[str, Browser] = {}
        if "chromium" in args.engines:
            browsers["chromium"] = await p.chromium.launch(headless=True)
        for name, server in servers.items():
            server.start()
            browsers[name] = await p.chromium.connect_over_cdp(
                server.http_url, headers=server.headers
            )
        try:
            for case in cases:
                is_amazon = "amazon." in case["url"]
                for engine, browser in browsers.items():
                    if case["id"] in SKIP.get(engine, set()):
                        continue
                    if is_amazon and amazon_blocked:
                        skipped = {"id": case["id"], "engine": engine, "skipped": "soft block"}
                        results.append(skipped)
                        continue
                    got = await fetch(browser, case, args.wait_text, args.keep_html, engine)
                    row = {"engine": engine, **got}
                    if engine in servers:
                        row["rss_mb"] = round(servers[engine].rss_mb(), 1)
                    results.append(row)
                    print(json.dumps(row), file=sys.stderr, flush=True)
                    if is_amazon and str(row.get("block") or "").startswith("amazon"):
                        amazon_blocked = True
                    await asyncio.sleep(pace_for(case["url"]))
        finally:
            for b in browsers.values():
                try:
                    await b.close()
                except Exception as e:
                    print(f"close: {e}", file=sys.stderr)
            for server in servers.values():
                server.stop()
    args.out.write_text(json.dumps(results, indent=1) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
