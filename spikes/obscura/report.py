"""Build the tables in RESULTS.md from the committed result files.

    uv run spikes/obscura/report.py           # print every table
    uv run spikes/obscura/report.py --write   # replace the tables in RESULTS.md

Every status, number and fingerprint value in those tables comes from
results/*.json. Only the "evidence" column of the capability table is
written by hand (NOTES): it names the CDP method behind a status.
tests/spikes/ checks that RESULTS.md holds exactly what this prints.
"""

import argparse
import json
import re
import statistics
from collections.abc import Callable
from pathlib import Path
from typing import Any

from metrics import markdown_table

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
RESULTS_MD = HERE / "RESULTS.md"
ENGINES = ["chromium", "obscura-stealth", "obscura-plain"]

# Evidence per probe check, from the DEBUG=pw:protocol logs. "(by hand)" marks
# what the probe itself does not record.
NOTES = {
    "CDP token required (401 without it)": "`GET /json/version`: 401 without the bearer token, "
    "200 with it. (by hand) The WebSocket upgrade checks the same header (`server.rs` at the tag)",
    "default context": "A browser launched by Playwright has none; not a gap",
    "goto, wait for networkidle": "`Page.lifecycleEvent` `networkIdle` comes in the same "
    "millisecond as `load`, before the page's 300 ms XHR",
    "wait_for_function / selector": "The working replacement for `networkidle`",
    "page.content() HTML": "Live DOM, read after a wait on the DOM",
    "storage_state restore with localStorage": "`Network.setBypassServiceWorker` replies -32601 "
    '"Unknown Network method"; Playwright aborts the restore',
    "storage_state restore, cookies only": "`Storage.setCookies`. localStorage can be put back "
    "with `add_init_script` instead",
    "extra request headers": "Stealth: `Network.setExtraHTTPHeaders` replies `{}` and no header "
    "is sent. Plain: sent on navigation, not on `fetch()`. Workaround: "
    "`route.continue_(headers=)`",
    "user agent override": "Stealth: `Emulation.setUserAgentOverride` replies `{}`; the profile "
    "UA stays",
    "request headers in network events": '`Network.requestWillBeSent` carries `"headers": {}`. '
    "The server still gets the full set",
    "screenshot (viewport, full, element)": "`Page.captureScreenshot`; the PNG is decoded and "
    "has real pixels",
    "route: fulfill XHR": "`Fetch.enable`, `Fetch.fulfillRequest`",
    "route: abort": "`Fetch.failRequest`; `requestfailed` fires for the image",
    "route: continue with headers": "`Fetch.continueRequest`. The way to add headers on the "
    "stealth build",
    "response events and body": "`Network.getResponseBody`. The Thingiverse route needs it",
    "click a link beside an <img> (same parent)": "The link gets a zero box "
    "(`getBoundingClientRect()` all 0), so `click` waits for visible until the timeout. "
    '(by hand) `force=True` fails with "Element is outside of the viewport" and '
    '`dispatch_event("click")` does not follow the link. Use `goto(href)`',
    "click a link beside an <input> (same parent)": "As beside an `<img>`",
    "click a link beside a <button> (same parent)": "As beside an `<img>`",
    "click a link after an <img> in its own block": "With the `<img>` in its own block, the "
    "link has a box again",
    "fill, press, keyboard.type": "`Input.insertText`, `Input.dispatchKeyEvent`",
    "add_init_script": "`Page.addScriptToEvaluateOnNewDocument`",
    "viewport size": "`Emulation.setDeviceMetricsOverride`",
    "console events": "`Runtime.consoleAPICalled`",
}


def _load(name: str) -> Any:
    return json.loads((RESULTS / name).read_text())


def probe_table() -> str:
    runs = {name: _load(f"probe-{name}.json")["checks"] for name in ENGINES}
    rows = []
    for i, check in enumerate(runs["chromium"]):
        statuses = [runs[e][i]["status"] for e in ENGINES]
        assert all(runs[e][i]["check"] == check["check"] for e in ENGINES), check["check"]
        rows.append([f"`{check['check']}`", *statuses, NOTES.get(check["check"], "")])
    return markdown_table(["check", *ENGINES, "evidence"], rows)


def _live_row(r: dict[str, Any]) -> list[Any]:
    if "skipped" in r:
        return [r["id"], r["engine"], "skipped: " + r["skipped"]] + [""] * 5
    if "error" in r:
        return [r["id"], r["engine"], r["error"]] + [""] * 5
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
    if "wait_text_found" in r:
        extra.append(f"wait text found={r['wait_text_found']}")
    if r.get("pageerrors"):
        extra.append(f"page errors={r['pageerrors']}")
    if r.get("xhr_hosts"):
        extra.append("xhr=" + ",".join(f"{h}:{n}" for h, n in r["xhr_hosts"].items()))
    missing = ", ".join(r["missing"]) if r["missing"] else "-"
    return [
        r["id"],
        r["engine"],
        r["status"],
        r["text_chars"],
        r["load_s"],
        r["total_s"],
        missing,
        "; ".join(extra) or "-",
    ]


LIVE_HEADER = ["case", "engine", "HTTP", "body text chars", "load s", "total s", "missing", "notes"]


def live_table() -> str:
    return markdown_table(LIVE_HEADER, [_live_row(r) for r in _load("live.json")])


def followup_table() -> str:
    return markdown_table(LIVE_HEADER, [_live_row(r) for r in _load("thingiverse-stealth.json")])


def live_summary() -> str:
    data = [r for r in _load("live.json") if "load_s" in r]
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


def fingerprint_table() -> str:
    fp = _load("fingerprint.json")

    def js(key: str) -> list[Any]:
        return [json.dumps(fp[e]["js"].get(key)) for e in ENGINES]

    def hdr(key: str) -> list[Any]:
        return [fp[e]["request_headers"].get(key, "-") for e in ENGINES]

    def tls(key: str) -> list[Any]:
        return [fp[e]["tls"].get(key) or "-" for e in ENGINES]

    rows = [
        ["User-Agent header", *hdr("user-agent")],
        ["sec-ch-ua", *hdr("sec-ch-ua")],
        ["sec-ch-ua-platform", *hdr("sec-ch-ua-platform")],
        ["accept-language", *hdr("accept-language")],
        *[
            [f"navigator {k}", *js(k)]
            for k in (
                "webdriver",
                "platform",
                "windowChrome",
                "plugins",
                "hardwareConcurrency",
                "deviceMemory",
                "languages",
                "timezone",
                "webgl",
            )
        ],
        ["HTTP version to the TLS echo", *tls("http_version")],
        ["JA4", *tls("ja4")],
        ["JA3 hash", *tls("ja3_hash")],
        ["HTTP/2 Akamai hash", *tls("akamai_fingerprint_hash")],
    ]
    return markdown_table(["signal", *ENGINES], rows)


SECTIONS: dict[str, Callable[[], str]] = {
    "probe": probe_table,
    "summary": live_summary,
    "live": live_table,
    "followup": followup_table,
    "fingerprint": fingerprint_table,
}


def fill(md: str) -> str:
    """md with the text between each <!-- report:NAME --> marker pair replaced."""
    for name, build in SECTIONS.items():
        pattern = re.compile(
            rf"(<!-- report:{name} -->\n)(?:.*?\n)?(<!-- /report:{name} -->)", re.S
        )
        m = pattern.search(md)
        if not m:
            raise ValueError(f"RESULTS.md has no report:{name} markers")
        md = md[: m.end(1)] + build() + "\n" + md[m.start(2) :]
    return md


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="replace the tables in RESULTS.md")
    args = ap.parse_args()
    if args.write:
        RESULTS_MD.write_text(fill(RESULTS_MD.read_text()))
        return
    for name, build in SECTIONS.items():
        print(f"<!-- {name} -->\n{build()}\n")


if __name__ == "__main__":
    main()
