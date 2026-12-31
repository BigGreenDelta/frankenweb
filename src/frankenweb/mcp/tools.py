"""One invocation owns its statistics, guard callbacks and session scopes."""

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from urllib.parse import urlsplit

from .. import cache, chains, logs, payloads, plates, stats
from ..core import Core, payload_selection, request_opts
from ..engines.base import EngineReply, Fetcher, Searcher, SearchQuery
from ..engines.searxng import UnresponsiveEngines
from ..envelope import budget, cursor, normalise
from ..envelope.render import (
    OPTION_KEYS,
    InputError,
    RenderOpts,
    block_markdown,
    parse_options,
    render,
    to_json,
)
from ..envelope.tokens import LINK
from ..envelope.types import EngineRef, Envelope, Images, LinkItem, Links, Table
from ..envelope.urls import resolve
from ..hosts import url_host
from ..routes import amazon, reddit
from ..routes import plates as plate_routes
from ..routes.base import RouteContext
from ..sessions import SessionError
from .catalog import Object

type Page = tuple[Envelope, str | None]
type Progress = Callable[[int, int], Awaitable[None]]


def valid(url: str) -> bool:
    return bool(
        url.startswith(("https://", "http://"))
        and resolve("", url) == url
        and "\\" not in url
        and not any(c.isspace() for c in url)
        and urlsplit(url).username is None
        and url_host(url)
    )


def history(core: Core, name: str, days: int) -> Object:
    db = core.paths.stats_db
    if not db.is_file():
        return {}
    scope = (
        "route='aliexpress-item' OR domain LIKE '%.aliexpress.com' OR domain='aliexpress.com'"
        if name == "aliexpress_fetch_log"
        else """EXISTS (SELECT 1 FROM json_each(engines_tried)
        WHERE json_extract(value,'$.engine')='firecrawl-local')"""
    )
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        # The recorder creates the file before the schema, on its own thread. The
        # table only ever appears, so once it is seen the query below sees it too.
        if not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='calls'"
        ).fetchone():
            return {}
        return dict(
            conn.execute(
                "SELECT status,count(*) FROM calls WHERE ts>=? AND (" + scope + ") GROUP BY status",  # noqa: S608
                (time.time() - days * 86400,),
            )
        )


def view(page: Page, args: Object, options: RenderOpts) -> list[str]:
    env, ref = page
    blocks = env.blocks
    warnings = env.warnings
    text = env.markdown
    if args.get("dedup_mode") == "exact":
        text = normalise.deduplicate(text)
    # Offsets refer to the chosen body, even when two views share a cache entry.
    variant = "raw:" if args.get("dedup_mode") == "off" else ""
    if args.get("remove_links"):
        variant += "plain:"
        text = LINK.sub(lambda m: "" if m[0].startswith("!") else m[1], text)
        blocks = [b for b in blocks if not isinstance(b, Links)]
    if args.get("images") is False:
        blocks = [b for b in blocks if not isinstance(b, Images)]
    elif (
        env.status in {"ok", "partial"}
        and amazon.uk_product(env.final_url or env.url)
        and sum(len(b.items) for b in blocks if isinstance(b, Images)) == 1
    ):
        warnings = [*warnings, "Amazon gallery not found; returned the main image only"]
    return render(
        replace(env, markdown=text, blocks=blocks, warnings=warnings),
        replace(options, cursor_variant=variant),
        entry=ref,
    ).texts


def combine(pages: list[Page], args: Object, options: RenderOpts) -> list[str]:
    # The extra pages of an include_content search continue via a default crawl.
    rows = [
        view(p, {"dedup_mode": "exact"} if i and args.get("include_content") else args, options)
        for i, p in enumerate(pages)
    ]
    if len(rows) == 1:
        return rows[0]
    return [
        "\n\n".join(row[i] for row in rows)
        if fmt == "markdown"
        else '{"results":[' + ",".join(row[i] for row in rows) + "]}"
        for i, fmt in enumerate(options.formats)
    ]


@dataclass
class Invocation:
    core: Core
    call: stats.Call
    progress: Progress
    approver: chains.Approver | None = None
    scopes: set[tuple[str, str]] = field(default_factory=set)
    attempts: list[chains.Attempt] = field(default_factory=list)
    payload_owner: str = "mcp"
    download_origin: str = ""
    attachment_targets: set[str] = field(default_factory=set)

    def authorized(self) -> bool:
        store = self.core.sessions
        return all(store and store.current_scope(n, s) for n, s in self.scopes)

    def record(self) -> None:
        row = self.call
        row.wall_s = max(0, time.time() - row.ts)
        row.engines_tried = [a.stats() for a in self.attempts]
        row.cost_class, row.credits = chains.total_cost(self.attempts)
        if row.cost_class == "free" and any(a.cost_class == "free-remote" for a in self.attempts):
            row.cost_class = "free-remote"
        logs.fetch_line(
            logging.getLogger(__name__),
            tool=row.tool,
            domain=row.domain,
            status=row.status,
            engine=row.winner,
            cache=row.cache_hit,
            cache_age_s=row.cache_age_s,
            wall_s=row.wall_s,
            cost_class=row.cost_class,
            credits=row.credits,
        )
        if self.core.recorder:
            self.core.recorder.record(row)

    async def read(self, args: Object) -> list[str]:
        name = self.call.tool
        if name == "site_sessions":
            store = self.core.sessions
            result: Object = {}
            if args["refresh"] and store:
                refresh = await store.refresh()
                result["refresh"] = refresh
                if refresh["status"] == "refreshed" and (site := args["site"]):
                    result["sessions"] = await store.verify(site)
                    return [json.dumps(result)]
            elif args["refresh"]:
                result["refresh"] = {"status": "disabled"}
            result["sessions"] = store.status() if store else []
            return [json.dumps(result)]
        if name == "plate_ideas":
            found = await asyncio.to_thread(
                plates.plate_ideas,
                args["seeds"],
                args["first_registered"],
                args["initials"],
                args["limit"],
            )
            return [json.dumps({"candidates": [c.to_json() for c in found]})]
        if name.endswith("_log"):
            return [json.dumps(await asyncio.to_thread(history, self.core, name, args["days"]))]
        opts = parse_options(args)
        self.call.format = "+".join(opts.formats)
        if name in ("crawl", "crawl_site"):
            pages = await self.crawl(args)
        elif name == "read_payload":
            result, item = payload_selection(args)
            env = await self.core.read_payload(
                result,
                item,
                owner=self.payload_owner,
                attempts=self.attempts,
                approver=self.approver,
                download_origin=self.download_origin,
            )
            pages = [(env, None)]
        else:
            page = await self.lookup(args)
            pages = [page]
            if args.get("include_content") and not opts.cursor:
                urls = [
                    i.href
                    for b in page[0].blocks
                    if isinstance(b, Links)
                    for i in b.items
                    if valid(i.href)
                ]
                if urls:
                    pages += await self.batch(
                        urls,
                        chains.RequestOpts(
                            ocr=True,
                            fresh=args["fresh"],
                            approver=self.approver,
                            keep_duplicates=True,
                        ),
                        15,
                        3,
                    )
        if not self.authorized():
            raise cache.EntryGone
        first = pages[0][0]
        if first.engine:
            self.call.winner, self.call.winner_version = first.engine.id, first.engine.version
            if first.engine.step.startswith("route:"):
                self.call.route = first.engine.step[6:]
        self.call.cache_hit = all(env.from_cache for env, _ in pages)
        self.call.status = (
            first.status if all(e.status == first.status for e, _ in pages) else "partial"
        )
        return await asyncio.to_thread(combine, pages, args, opts)

    async def fetch(self, url: str, opts: chains.RequestOpts, timeout: int) -> Page:
        attempts: list[chains.Attempt] = []
        try:
            env, res = await self.core.fetch_envelope(
                url, timeout, attempts, opts, scopes=self.scopes, payload_owner=self.payload_owner
            )
            if res.cache_age_s is not None:
                self.call.cache_age_s = max(self.call.cache_age_s or 0, res.cache_age_s)
            if self.call.tool == "crawl_site":
                self.attachment_targets.update(map(cache.normalize_url, res.discovered.targets))
            return env, res.cache_ref
        finally:
            self.attempts.extend(attempts)

    async def batch(
        self, urls: list[str], opts: chains.RequestOpts, timeout: int, limit: int
    ) -> list[Page]:
        gate = asyncio.Semaphore(limit)
        count = 0
        # One version per URL keeps repeated entries' cursors valid, even with fresh.
        multiplicity = Counter(urls)

        async def one(url: str) -> Page:
            nonlocal count
            async with gate:
                page = await self.fetch(url, opts, timeout)
                count += multiplicity[url]
                await self.progress(count, len(urls))
                return page

        async with asyncio.TaskGroup() as group:
            tasks = {url: group.create_task(one(url)) for url in multiplicity}
        return [tasks[url].result() for url in urls]

    async def crawl(self, args: Object) -> list[Page]:
        site = self.call.tool == "crawl_site"
        urls = [args["url"]] if site else args["urls"]
        if not all(valid(url) for url in urls):
            raise InputError("Expected HTTP(S) URLs without credentials")
        self.call.domain = url_host(urls[0])
        session = args["storage_state"] or ""
        opts = replace(
            request_opts(dict(args, session=session, ocr=args.get("ocr", True))),
            approver=self.approver,
            keep_duplicates=True,
        )
        if session:
            store = self.core.sessions
            if not store or not store.configured(session):
                raise InputError("storage_state must name a configured session")
        if opts.cursor:
            if len(urls) != 1:
                raise InputError("Continue a single result with its URL")
            return [await self.fetch(urls[0], opts, args["timeout"])]
        if not site:
            return await self.batch(urls, opts, args["timeout"], args["concurrency"])
        async with asyncio.timeout(args["timeout"]):
            return await self.site(args, opts)

    async def site(self, args: Object, opts: chains.RequestOpts) -> list[Page]:
        root = args["url"]
        host = url_host(root)
        limit = args["max_pages"]
        seen = {cache.normalize_url(root)}
        queue = deque([(root, 0)])
        pages = []
        while queue:
            url, depth = queue.popleft()
            page = await self.fetch(url, opts, args["timeout"])
            pages.append(page)
            await self.progress(len(pages), limit)
            if depth >= args["max_depth"] or len(seen) >= limit:
                continue
            env = page[0]
            targets = [i.href for b in env.blocks if isinstance(b, Links) for i in b.items]
            targets.extend(normalise.link_targets(env.markdown))
            for raw in targets:
                child = resolve(env.final_url, raw)
                if not valid(child):
                    continue
                key = cache.normalize_url(child)
                if key in self.attachment_targets or payloads.attachment_name(child):
                    continue
                domain = url_host(child)
                if domain != host and not (
                    args["include_subdomains"] and domain.endswith("." + host)
                ):
                    continue
                if key not in seen:
                    queue.append((child, depth + 1))
                    seen.add(key)
                    if len(seen) == limit:
                        break
        return pages

    async def lookup(self, args: Object) -> Page:
        """Query tools share the envelope cache, in a separate key namespace."""
        name = self.call.tool
        search = name == "search"
        url = {
            "search": "frankenweb://search/results",
            "plate_search": "frankenweb://plates/search",
        }.get(name, "https://www.reddit.com/")
        self.call.domain = "www.reddit.com" if url.startswith("https:") else ""
        options = {
            k: v for k, v in args.items() if k not in (*OPTION_KEYS, "fresh", "include_content")
        }
        keyed: list[object] = [name, options]
        sessions = self.core.sessions
        # One check for the cache key and for reddit(), so the two cannot drift.
        session_keyed = name == "reddit_posts" and bool(sessions and sessions.configured("reddit"))
        if session_keyed:
            keyed.append("reddit-session")  # a new login does not get the logged-out answer
        key = hashlib.sha256(json.dumps(keyed, sort_keys=True).encode()).hexdigest()
        store = self.core.cache
        hit = None
        if args.get("cursor"):
            ref = cursor.decode(args["cursor"])
            if not store or ref.entry.partition(".")[0] != key:
                raise cache.EntryGone
            hit = await asyncio.to_thread(store.entry, ref.entry, ref.cached_at)
        elif store and not args["fresh"]:
            hit = await asyncio.to_thread(store.get, key)
        if hit:
            self.call.cache_age_s = hit.age_s
            return self.core._from_cache(hit, [], time.monotonic(), "", url)[0], hit.ref
        env = Envelope(
            url, url, status="ok", content_type="text/markdown", fetched_at=cache.iso(time.time())
        )
        started = time.monotonic()
        no_cache = False
        try:
            async with asyncio.timeout(120):
                if search:
                    await self.search(env, options)
                elif name == "plate_search":
                    no_cache = await self.plates(env, options, fresh=args["fresh"])
                else:
                    no_cache = await self.reddit(env, options, session_keyed=session_keyed)
            budget.check_size(env.markdown)
        except InputError:
            raise
        except reddit.RedditError as exc:
            # Codes and source names only (RedditError never carries a URL).
            env = Envelope(url, url, fetched_at=env.fetched_at, warnings=[f"Reddit failed: {exc}"])
            # With a saved session the failure may name a login that /web:login fixes.
            no_cache = session_keyed
        except Exception:
            env = Envelope(
                url, url, fetched_at=env.fetched_at, warnings=["Provider unavailable or failed"]
            )
        env.chars = env.chars_total = len(env.markdown)
        env.cost.wall_s = round(time.monotonic() - started, 3)
        env.tiers_tried = [a.label() for a in self.attempts]
        if store and not no_cache:
            saved = await asyncio.to_thread(store.put, key, to_json(env))
            if saved:
                env.cached_at, env.expires_at = saved.cached_at, saved.expires_at
                return env, saved.ref
        return env, None

    async def search(self, env: Envelope, args: Object) -> None:
        if not args["query"].strip():
            raise InputError("Expected a non-empty query")
        q = SearchQuery(
            query=args["query"],
            limit=args["max_results"],
            language=args["language"],
            categories=tuple(args["categories"] or ()),
            time_range=args["time_range"] or "",
            engines=tuple(args["engines"] or ()),
            providers=tuple(args["providers"] or ()),
            safesearch=args["safesearch"],
            pageno=args["pageno"],
            max_retries=args["max_retries"],
        )
        for eid, slot in sorted(self.core.slots.items(), key=lambda pair: pair[0] != "searxng"):
            if q.providers == ("searxng",) and eid != "searxng":
                continue
            engine = slot.engine
            if slot.cost not in ("free", "free-remote") or not isinstance(engine, Searcher):
                continue
            if slot.cost == "free-remote":
                env.cost.cost_class = "free-remote"
            attempt = chains.Attempt("search", eid, "error", cost_class=env.cost.cost_class)
            self.attempts.append(attempt)
            start = time.monotonic()
            try:
                hits = await engine.search(q)
            except UnresponsiveEngines as exc:
                env.engine = EngineRef(eid, engine.version, self.core.generation, "search")
                env.status = "error"
                env.warnings.append(f"SearXNG reported failed search engines: {exc}")
                return
            finally:
                attempt.wall_s = time.monotonic() - start
            links = [LinkItem(h.title or h.url, h.url) for h in hits[: q.limit] if valid(h.url)]
            env.engine = EngineRef(eid, engine.version, self.core.generation, "search")
            env.title = "Search results"
            env.blocks = [Links(links)]
            env.markdown = (
                "\n\n".join(
                    f"## [{h.title or h.url}]({h.url})\n\n{h.snippet}"
                    for h in hits[: q.limit]
                    if valid(h.url)
                )
                or "No results"
            )
            attempt.outcome = "ok"
            return
        env.status = "error"
        env.warnings.append("No free search provider loaded")

    async def reddit(self, env: Envelope, args: Object, *, session_keyed: bool) -> bool:
        """Fill env; True when the signed-in listing failed or was skipped (do not cache).

        session_keyed: lookup() keyed the cache entry on the saved Reddit session."""
        runner = self.core.runner()
        for eid in runner.chains.steps["http"].engines:
            engine = runner._free(eid)
            if isinstance(engine, Fetcher):
                break
        else:
            raise reddit.RedditError("No free HTTP provider")
        ctx = RouteContext(env.url, 30, chains.RequestOpts(), fetcher=engine, pacer=self.core.pacer)
        # A saved session that is not sent live (unreadable, not loaded, logged out):
        # the archive answer is not cached, so a fresh /web:login is used at once.
        skipped = False
        if self.call.tool == "reddit_posts":
            args |= await self.reddit_session(ctx)
            skipped = session_keyed and "signed_in" not in args
        attempt = chains.Attempt("route:reddit-json", eid, "error")
        self.attempts.append(attempt)
        start = time.monotonic()
        try:
            if self.call.tool == "reddit_thread":
                try:
                    pid = reddit.post_id(args.pop("post"))
                except ValueError:
                    raise InputError("Expected a Reddit post id or URL") from None
                env.url = env.final_url = f"https://www.reddit.com/comments/{pid}/"
                result = await reddit.thread(ctx.get, pid, **args)
            else:
                result = await reddit.posts(ctx.get, **args)
        finally:
            attempt.wall_s = time.monotonic() - start
        env.engine = EngineRef(eid, engine.version, self.core.generation, attempt.step)
        env.title, env.markdown, env.warnings = result.title, result.markdown, result.warnings
        env.blocks = [Links(result.links)]
        attempt.outcome = "ok"
        return skipped or (isinstance(result, reddit.Listing) and result.stale)

    async def reddit_session(self, ctx: RouteContext) -> Object:
        """posts() arguments for the saved Reddit session: a Get that sends it when it
        is loaded, or the expired flag. Nothing when no session is saved."""
        store = self.core.sessions
        if store is None or not store.configured("reddit"):
            return {}
        try:
            session = await store.get("reddit")
        except SessionError:
            return {}
        if session is None:
            return {}
        cookies = store.cookies_for(session, reddit.WWW + "/")
        if session.state != "logged_in" or not cookies:
            return {"expired": bool(store.expired_warning("reddit"))}
        ctx.sessions, ctx.session, ctx.resolved = store, "reddit", session

        async def signed_in(url: str) -> EngineReply:
            try:
                return await ctx.get(url, raw=True, cookies=cookies, follow_redirects=False)
            except SessionError:
                raise reddit.RedditError("session changed during the request") from None
            except budget.LimitExceeded:
                raise reddit.RedditError("Reddit listing too large") from None

        # Accepted only once posts() has read the reply: a signed-out page is HTTP 200 too.
        return {
            "signed_in": signed_in,
            "on_accepted": lambda: store.accept(session),
            "on_rejected": ctx.reject_session,
        }

    def plate_sources(self, wanted: list[str] | None) -> tuple[list[str], list[str]]:
        """The sources to ask, and warnings for the ones left out. The DVLA joins
        when a loaded route serves its search URL (until then it is skipped)."""
        runner = self.core.runner()
        chosen, warnings = [], []
        for source in wanted or plate_routes.SOURCES:
            if source == plate_routes.DVLA:
                url = plate_routes.search_url(source, "LEX")
                site = runner.chains.site_for(url)
                route = runner.routes.get(site.route) if site and site.route else None
                if route is None or route.target(url) is None:
                    if wanted:
                        warnings.append("DVLA plate route not available yet")
                    continue
            chosen.append(source)
        return chosen, warnings

    async def plates(self, env: Envelope, args: Object, *, fresh: bool) -> bool:
        """Fill env with the merged table; True when a source failed (do not cache)."""
        term = args["term"]
        sources, warnings = self.plate_sources(args["sources"])
        asked = [(s, url) for s in sources for url in plate_routes.search_urls(s, term)]
        pages = await self.batch(
            [url for _, url in asked],
            chains.RequestOpts(fresh=fresh, approver=self.approver),
            30,
            4,
        )
        by_source: dict[str, list[Envelope]] = {s: [] for s in sources}
        for (source, _), (page, _) in zip(asked, pages, strict=True):
            by_source[source].append(page)
        found: list[tuple[str, plate_routes.Offer]] = []
        lines = []
        failed = False
        for source, got in by_source.items():
            failed |= any(page.status in ("blocked", "error") for page in got)
            name = plate_routes.label(source)
            offers: dict[str, tuple[str, plate_routes.Offer]] = {}
            for page in got:
                for table in (b for b in page.blocks if isinstance(b, Table)):
                    for reg, offer in plate_routes.offers(name, table):
                        offers.setdefault(plate_routes.compact(reg), (reg, offer))
                warnings.extend(f"{name}: {w}" for w in page.warnings)
            found.extend(offers.values())
            status = ", ".join(dict.fromkeys(page.status for page in got))
            if not offers:
                lines.append(f"- {name}: no plate table ({status})")
                continue
            # Plates from some pages and a failure on another: name the failed page.
            lost = [
                f"{plate_routes.page_name(source, i)} failed: {_failure(page)}"
                for i, page in enumerate(got)
                if page.status in ("blocked", "error")
            ]
            lines.append("; ".join([f"- {name}: {len(offers)} plates", *lost]))
        table, dropped = plate_routes.merge(term, found)
        if dropped:
            lines.append(f"- Left out {dropped} lookalike registrations that do not read {term}")
        if dropped and not table.rows:
            lines.append(
                f"- No listed plate reads {term} in full. plate_ideas shows which spellings fit "
                "a plate; search a shorter part of the word."
            )
        env.title = table.caption
        env.blocks = [table]
        env.warnings = warnings
        env.engine = EngineRef("plate-search", "", self.core.generation, "plate_search")
        if not found:
            env.status = "partial" if pages else "error"
        elif failed:
            env.status = "partial"
        note = (
            "Totals include VAT and the GBP 80 DVLA assignment fee. A price with another "
            "basis is marked and ranks after every total. Auction lots show the total at "
            "the starting price or current bid, a lower bound, and rank after those. "
            "Spread is the gap between the highest and lowest total. Match says how the "
            "plate reads as the term: exact, across the age digits (LE57 XUS for LEXUS) or "
            "platespeak (T4 KUM1 for TAKUMI); rows come in that order, each group cheapest "
            "first."
        )
        body = block_markdown(asdict(table)) if table.rows else "No plates found"
        env.markdown = "\n\n".join([f"# {table.caption}", note, "\n".join(lines), body])
        return failed


def _failure(page: Envelope) -> str:
    """The reason in brackets on the first step that has one, a skipped step included
    ("HTTP 502" from the route, not the fallback fetcher's later "HTTP 599"), else
    the page status."""
    for step in page.tiers_tried:
        if step.endswith(")") and "(" in step:
            return step[step.rindex("(") + 1 : -1]
    return page.status
