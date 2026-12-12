"""Run one pipeline over corpus pages in its own process; print JSON results.

    python worker.py <pipeline> [--repeat N] [--pages id,id,...]

bench.py starts one worker per pipeline, so the libraries never share a
process, import time stays out of the timings, and the GPL candidate
(html2text) never loads into the process that scores.
Output: {"<page id>": {"out": markdown, "seconds": [N timings], "error": ""}}
"""

import argparse
import json
import sys
import time

from fixtures import load_pages
from pipelines import PIPELINES, PageResult, run_js_pipeline


def run(name: str, page_ids: tuple[str, ...] | None, repeat: int) -> dict[str, PageResult]:
    pages = load_pages(page_ids)
    _, fn = PIPELINES[name]
    if fn is None:
        return run_js_pipeline(name, [(p.id, p.url, p.html) for p in pages], repeat)
    results: dict[str, PageResult] = {}
    for page in pages:
        res: PageResult = {"out": "", "seconds": [], "error": ""}
        try:
            res["out"] = fn(page.html, page.url)  # warm-up, untimed
            for _ in range(repeat):
                t0 = time.perf_counter()
                res["out"] = fn(page.html, page.url)
                res["seconds"].append(time.perf_counter() - t0)
        except Exception as exc:  # a candidate failing is a result
            res["error"] = f"{type(exc).__name__}: {exc}"[:300]
        results[page.id] = res
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("pipeline", choices=sorted(PIPELINES))
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--pages", default="", help="comma-separated case ids (default: all)")
    args = ap.parse_args(argv)
    ids = tuple(args.pages.split(",")) if args.pages else None
    json.dump(run(args.pipeline, ids, args.repeat), sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
