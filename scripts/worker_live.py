"""Live check of a worker engine from a synced store: start it, then search or fetch.

Run from the repository root after `fw engines sync --locked` (FW_STORE and friends
in the environment, as for fw):

    uv run python scripts/worker_live.py python           # print the group venv's python
    uv run python scripts/worker_live.py fetch [URL]      # default https://example.com/
    uv run python scripts/worker_live.py search QUERY     # needs SEARXNG_URL

fetch needs Playwright's headless Chromium for the group's playwright version under
PLAYWRIGHT_BROWSERS_PATH. Exit 0 when the call succeeded, 1 otherwise. It prints
URLs and titles of results, never the SearXNG address.
"""

import asyncio
import sys
import time

from frankenweb import config, store
from frankenweb.engines.base import EngineContext, FetchOpts, SearchQuery
from frankenweb.engines.searxncrawl import MODULE, Engine
from frankenweb.paths import resolve
from frankenweb.workers.client import WorkerSpec, spec_for

ENGINE = "searxncrawl"


def _spec() -> tuple[WorkerSpec, dict]:
    paths = resolve()
    doc = store.resolved(paths)
    allow = config.load(paths, use_local=False).spec(ENGINE).get("env_allow", ())
    return spec_for(paths.store, paths.data, doc, ENGINE, MODULE, allow), doc


async def _run(what: str, arg: str) -> bool:
    spec, doc = _spec()
    e = Engine(EngineContext(ENGINE, doc["engines"][ENGINE]["resolved"], {}), spec)
    t0 = time.monotonic()
    await e.start()
    while e.worker.state not in ("up", "down"):
        await asyncio.sleep(0.2)
    print(f"worker {e.worker.state} after {time.monotonic() - t0:.1f} s", e.worker.status())
    try:
        if e.worker.state != "up":
            return False
        print("health:", await e.health())
        print("info:", await e.worker.call("engine_info", {}))
        if what == "search":
            hits = await e.search(SearchQuery(arg, limit=5))
            for h in hits:
                print(f"  {h.rank} {h.url} | {h.title[:70]} | {h.engine}")
            return bool(hits)
        r = await e.fetch(arg, FetchOpts(timeout_s=60))
        print(
            f"fetch: {r.status} {r.http_status} {r.final_url} {r.content_type!r}"
            f" {r.wall_s:.1f} s html={len(r.html)} markdown={len(r.markdown)} error={r.error!r}"
        )
        print("markdown:", r.markdown[:300].replace("\n", " / "))
        return r.status == "ok" and bool(r.markdown.strip())
    finally:
        await e.stop()
        print("stopped:", e.worker.state)


def main(argv: list[str]) -> int:
    what = argv[0] if argv else ""
    if what == "python":
        print(_spec()[0].python)
        return 0
    if what == "fetch":
        return (
            0
            if asyncio.run(_run("fetch", argv[1] if len(argv) > 1 else "https://example.com/"))
            else 1
        )
    if what == "search" and len(argv) > 1:
        return 0 if asyncio.run(_run("search", " ".join(argv[1:]))) else 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
