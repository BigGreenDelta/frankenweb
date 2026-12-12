"""Reddit without the official API: comment threads and subreddit listings.

Reddit's own JSON endpoints answer 403 to logged-out clients and old.reddit asks
for a login, so this reads:

- Arctic Shift (https://arctic-shift.photon-reddit.com), a public archive that
  captures posts and comments as they are written: comment trees, post lookup and
  search. Scores and comment counts settle about 36 h after posting.
- Reddit RSS (/r/<sub>/<sort>/.rss) for live hot/new/top listings, which the
  archive cannot rank.

Every request goes through the http step's Fetcher. thread() and posts() serve the
reddit_thread and reddit_posts tools; RedditRoute serves crawl on reddit.com URLs.

Environment: ARCTIC_SHIFT_URL, the archive base URL.
"""

import asyncio
import json
import os
import re
import xml.etree.ElementTree as ET  # noqa: S405 - feeds from reddit.com, parsed without DTDs
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlparse

from ..engines.base import EngineReply
from ..envelope.types import LinkItem, Links
from ._html import to_markdown
from .base import Need, RouteContext, RouteResult

NAME = "reddit-json"
DEFAULT_ARCTIC = "https://arctic-shift.photon-reddit.com"
_ATOM = "{http://www.w3.org/2005/Atom}"
_ID_RE = re.compile(r"/comments/([a-z0-9]+)", re.IGNORECASE)
_BARE_ID_RE = re.compile(r"^(?:t3_)?([a-z0-9]{4,12})$", re.IGNORECASE)
_SUB_RE = re.compile(r"^/r/([A-Za-z0-9_]{2,21})(?:/(hot|new|top|rising|controversial))?/?$")
_HOST = re.compile(r"(^|\.)reddit\.com$", re.IGNORECASE)
_POST_FIELDS = (
    "id,title,author,score,num_comments,created_utc,selftext,url,subreddit,link_flair_text"
)
SORTS = ("hot", "new", "top", "rising", "controversial")
TIMES = ("hour", "day", "week", "month", "year", "all")
RETRY_DELAYS = (2.0, 5.0)

# url -> reply: one GET through the http step's fetcher.
type Get = Callable[[str], Awaitable[EngineReply]]
type Sleep = Callable[[float], Awaitable[None]]


class RedditError(Exception):
    """A Reddit source could not answer. The message holds codes only, never a URL."""


def arctic_base(env: dict[str, str] | None = None) -> str:
    env = dict(os.environ) if env is None else env
    return (env.get("ARCTIC_SHIFT_URL", "").strip() or DEFAULT_ARCTIC).rstrip("/")


def post_id(ref: str) -> str:
    """Post ID from a Reddit URL, a t3_ fullname or a bare ID."""
    ref = ref.strip()
    m = _ID_RE.search(ref)
    if m:
        return m.group(1).lower()
    m = _BARE_ID_RE.match(ref)
    if m:
        return m.group(1).lower()
    raise ValueError("not a Reddit post URL or ID")


def _when(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
    except TypeError, ValueError, OverflowError, OSError:
        return str(ts or "")


def html_to_text(fragment: str) -> str:
    """Readable text from the HTML inside an RSS entry."""
    if not fragment or not fragment.strip():
        return ""
    text = to_markdown(fragment)
    # bounded: an unbounded [^)]* rescans the rest of the text from every "[[link]]("
    text = re.sub(r"\[\[link\]\]\([^)\n]{0,2048}\)\s*\[\[comments\]\]\([^)\n]{0,2048}\)", "", text)
    text = re.sub(r"\[link\]\s*\[comments\]", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()


def _body(reply: EngineReply) -> str:
    if reply.raw is not None:
        return reply.raw.decode("utf-8", "replace")
    return reply.html or reply.markdown


async def _get_json(get: Get, base: str, path: str, params: dict, sleep: Sleep) -> Any:
    """GET an Arctic Shift endpoint. Query timeouts (HTTP 422, "Timeout") are retried:
    the archive's database is slow on a cold query and fine on the next."""
    url = f"{base}{path}?{urlencode(params)}"
    for attempt in range(len(RETRY_DELAYS) + 1):
        reply = await get(url)
        code = reply.http_status
        if code == 429:
            raise RedditError("Arctic Shift rate limit (HTTP 429)")
        try:
            body = json.loads(_body(reply) or "{}")
        except ValueError, RecursionError:
            body = {}
        body = body if isinstance(body, dict) else {}
        error = str(body.get("error") or "")
        timed_out = code == 422 or "timeout" in error.lower() or "timed out" in error.lower()
        if timed_out:
            if attempt == len(RETRY_DELAYS):
                break
            await sleep(RETRY_DELAYS[attempt])
            continue
        if code != 200 or reply.status != "ok":
            raise RedditError(f"Arctic Shift HTTP {code}")
        if reply.final_url and reply.final_url != url:
            raise RedditError("unexpected archive destination")
        if error:
            raise RedditError("Arctic Shift answered an error")
        data = body.get("data")
        if not isinstance(data, list) or not all(isinstance(row, dict) and row for row in data):
            raise RedditError("Arctic Shift returned invalid data")
        if path.startswith("/api/posts/"):
            for post in data:
                pid, title = post.get("id"), post.get("title")
                if (
                    not isinstance(pid, str)
                    or not _BARE_ID_RE.fullmatch(pid)
                    or not isinstance(title, str)
                    or not title.strip()
                    or not isinstance(post.get("selftext") or "", str)
                ):
                    raise RedditError("Arctic Shift returned invalid post data")
        return data
    raise RedditError("Arctic Shift: query timed out")


_SLUG_RE = re.compile(r"/comments/[a-z0-9]+/([^/?#]+)", re.IGNORECASE)


def _title_hidden(post: dict) -> bool:
    return str(post.get("title") or "").startswith("[ Removed")


def _title(post: dict) -> str:
    """Archived title. When the archive caught the post while a moderator bot had it
    hidden ("[ Removed by moderator ]"), fall back to the URL slug if it still carries
    the original words, else to the opening of the post text."""
    title = post.get("title") or ""
    if not _title_hidden(post):
        return title
    m = _SLUG_RE.search(str(post.get("url") or ""))
    if m and "removed" not in m.group(1).lower():
        slug = m.group(1).replace("_", " ").strip()
        return f"{slug[:1].upper()}{slug[1:]} ... (title hidden in archive; from URL)"
    text = " ".join((post.get("selftext") or "").split())
    if text:
        return f'"{text[:80]}{"..." if len(text) > 80 else ""}" (title hidden in archive)'
    return title


async def _rss_title(get: Get, pid: str) -> str | None:
    """The live title from the thread's RSS feed, or None."""
    try:
        reply = await get(f"https://www.reddit.com/comments/{pid}/.rss")
        if reply.http_status != 200 or reply.status != "ok":
            return None
        entries = await asyncio.to_thread(_parse_feed, _body(reply))
        return next((e["title"] for e in entries if e["id"] == pid), None)
    except Exception:  # noqa: BLE001 - the archived title stands
        return None


# ---------------------------------------------------------------- threads


@dataclass
class Comment:
    author: str
    score: Any
    body: str
    created: Any
    depth: int
    distinguished: str | None = None
    is_submitter: bool = False
    replies: list[Comment] = field(default_factory=list)
    more: int = 0  # collapsed replies not loaded


def parse_tree(nodes: list, pid: str, depth: int = 0) -> tuple[list[Comment], int]:
    comments: list[Comment] = []
    more = 0
    for node in nodes or []:
        if not isinstance(node, dict) or not isinstance(node.get("data"), dict):
            raise RedditError("Arctic Shift returned invalid comment data")
        kind = node.get("kind")
        data = node.get("data") or {}
        if "link_id" in data and data["link_id"] not in (pid, f"t3_{pid}"):
            raise RedditError("comment belongs to another thread")
        if kind == "more":
            more += int(data.get("count") or len(data.get("children") or []) or 0)
            continue
        if kind != "t1" or not isinstance(data.get("body"), str):
            raise RedditError("Arctic Shift returned invalid comment data")
        replies_raw = data.get("replies")
        children = (
            (replies_raw.get("data") or {}).get("children", [])
            if isinstance(replies_raw, dict)
            else []
        )
        kids, kid_more = parse_tree(children, pid, depth + 1)
        comments.append(
            Comment(
                author=data.get("author") or "[deleted]",
                score=data.get("score"),
                body=(data.get("body") or "").strip(),
                created=data.get("created_utc"),
                depth=depth,
                distinguished=data.get("distinguished"),
                is_submitter=bool(data.get("is_submitter")),
                replies=kids,
                more=kid_more,
            )
        )

    def rank(c: Comment) -> tuple[int, float]:
        score = c.score if isinstance(c.score, int | float) else 0
        return (0 if c.distinguished == "moderator" else 1, -score)

    comments.sort(key=rank)
    return comments, more


def format_comments(comments: list[Comment], max_chars: int) -> list[str]:
    lines: list[str] = []
    for c in comments:
        pad = "  " * c.depth
        tag = " (OP)" if c.is_submitter else (" (mod)" if c.distinguished == "moderator" else "")
        body = c.body if len(c.body) <= max_chars else c.body[:max_chars].rstrip() + " [...]"
        body = body.replace("\n", f"\n{pad}  ")
        lines.append(f"{pad}- **u/{c.author}**{tag} [{c.score}] {body}")
        lines.extend(format_comments(c.replies, max_chars))
        if c.more:
            lines.append(f"{pad}  - _[{c.more} more replies not loaded]_")
    return lines


@dataclass
class Thread:
    title: str
    markdown: str
    links: list[LinkItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


async def thread(
    get: Get,
    ref: str,
    *,
    comment_limit: int = 200,
    max_depth: int = 6,
    max_comment_chars: int = 1500,
    base: str | None = None,
    sleep: Sleep = asyncio.sleep,
    now: float | None = None,
) -> Thread:
    """A post and its comment tree as Markdown."""
    pid = post_id(ref)
    base = base or arctic_base()
    posts = await _get_json(get, base, "/api/posts/ids", {"ids": pid}, sleep)
    if not posts or not isinstance(posts, list) or not isinstance(posts[0], dict):
        raise RedditError("post not in the Arctic Shift archive")
    post = posts[0]
    if post_id(post["id"]) != pid:
        raise RedditError("Arctic Shift returned a different post")
    tree = await _get_json(
        get,
        base,
        "/api/comments/tree",
        {
            "link_id": f"t3_{pid}",
            "limit": max(1, min(comment_limit, 25000)),
            "start_depth": max(1, max_depth),
            "start_breadth": max(1, comment_limit),
        },
        sleep,
    )
    removed = _title_hidden(post) or any(
        str(post.get(field, "")).strip().lower() in ("[removed]", "[deleted]")
        for field in ("title", "selftext")
    )
    if _title_hidden(post):
        live = await _rss_title(get, pid)
        if live:
            post = {**post, "title": live}

    comments, top_more = parse_tree(tree, pid)
    age_h = 0.0
    try:
        stamp = datetime.now(UTC).timestamp() if now is None else now
        age_h = (stamp - float(post.get("created_utc") or "")) / 3600
    except TypeError, ValueError:
        pass
    title = _title(post)
    page = f"https://www.reddit.com/comments/{pid}/"
    out = [
        f"# {title}",
        f"r/{post.get('subreddit')} · u/{post.get('author')} · {_when(post.get('created_utc'))} · "
        f"score {post.get('score')} · {post.get('num_comments')} comments"
        + (f" · flair: {post['link_flair_text']}" if post.get("link_flair_text") else ""),
        page,
    ]
    links = [LinkItem("Thread", page)]
    if post.get("url") and "reddit.com" not in str(post.get("url")):
        out.append(f"Link: {post['url']}")
        links.append(LinkItem("Link", str(post["url"])))
    if age_h and age_h < 36:
        out.append(
            "_Archive note: post is under 36 h old, so scores and counts are not final "
            "and the newest comments may be missing._"
        )
    selftext = (post.get("selftext") or "").strip()
    if selftext:
        out += ["", selftext]
    out += ["", "## Comments (best first, source: Arctic Shift archive)", ""]
    out += format_comments(comments, max_comment_chars) or ["_No comments archived._"]
    if top_more:
        out.append(f"- _[{top_more} more comments not loaded; raise comment_limit]_")
    warnings = []
    if removed:
        warnings.append("post removed or deleted")
    if not comments and post.get("num_comments") not in (0, None, "0"):
        warnings.append("the archive returned no comments despite a positive comment count")
    return Thread(title, "\n".join(out), links, warnings)


# ---------------------------------------------------------------- listings


async def rss_entries(get: Get, subreddit: str, sort: str, time: str, limit: int) -> list[dict]:
    query = f"?limit={limit}" + (f"&t={time}" if sort in ("top", "controversial") else "")
    url = f"https://www.reddit.com/r/{subreddit}/{sort}/.rss{query}"
    reply = await get(url)
    if reply.http_status != 200 or reply.status != "ok":
        raise RedditError(f"Reddit RSS HTTP {reply.http_status}")
    if reply.final_url and reply.final_url != url:
        raise RedditError("unexpected feed destination")
    return await asyncio.to_thread(_parse_feed, _body(reply), subreddit)


def _parse_feed(body: str, subreddit: str = "") -> list[dict]:
    try:
        root = ET.fromstring(body.encode())  # noqa: S314
    except ET.ParseError as exc:
        raise RedditError("Reddit RSS was not a feed") from exc
    if root.tag != f"{_ATOM}feed":
        raise RedditError("Reddit RSS was not a feed")
    entries = []
    for e in root.findall(f"{_ATOM}entry"):
        link = e.find(f"{_ATOM}link")
        pid = (e.findtext(f"{_ATOM}id") or "").removeprefix("t3_")
        title = (e.findtext(f"{_ATOM}title") or "").strip()
        href = link.get("href", "") if link is not None else ""
        try:
            parts = urlparse(href)
        except ValueError:
            continue
        match = re.fullmatch(r"/(?:r/([\w]+)/)?comments/([a-z0-9]+)(?:/.*)?", parts.path, re.I)
        if (
            not title
            or not _BARE_ID_RE.fullmatch(pid)
            or parts.scheme != "https"
            or not _HOST.search(parts.hostname or "")
            or not match
            or match[2] != pid
            or (subreddit and (match[1] or "").lower() != subreddit.lower())
        ):
            continue
        author = e.find(f"{_ATOM}author/{_ATOM}name")
        content = e.find(f"{_ATOM}content")
        entries.append(
            {
                "id": pid,
                "title": title,
                "author": (author.text if author is not None else "") or "",
                "created": e.findtext(f"{_ATOM}published") or "",
                "url": href,
                "text": html_to_text(content.text or "" if content is not None else ""),
            }
        )
    if not entries:
        raise RedditError("Reddit RSS contained no usable entries")
    return entries


async def arctic_posts(
    get: Get,
    base: str,
    subreddit: str | None,
    query: str | None,
    limit: int,
    author: str | None = None,
    sleep: Sleep = asyncio.sleep,
) -> list[dict]:
    params: dict[str, Any] = {"limit": limit, "sort": "desc", "fields": _POST_FIELDS}
    if subreddit:
        params["subreddit"] = subreddit
    if author:
        params["author"] = author
    if query:
        params["query"] = query
    data = await _get_json(get, base, "/api/posts/search", params, sleep)
    if subreddit:
        for post in data:
            community = post.get("subreddit")
            if not isinstance(community, str) or community.casefold() != subreddit.casefold():
                raise RedditError("archive listing does not match the requested subreddit")
    return [
        {
            "id": p.get("id"),
            "title": _title(p),
            "author": f"/u/{p.get('author')}",
            "created": _when(p.get("created_utc")),
            "url": f"https://www.reddit.com/comments/{p.get('id')}/",
            "text": (p.get("selftext") or "").strip(),
            "score": p.get("score"),
            "num_comments": p.get("num_comments"),
        }
        for p in data
    ]


def format_listing(header: str, items: list[dict], note: str, max_chars: int) -> str:
    out = [header, note, ""]
    for i, it in enumerate(items, 1):
        stats = ""
        if it.get("score") is not None:
            stats = f" · score {it['score']} · {it.get('num_comments')} comments"
        out.append(f"{i}. **{it['title']}** (id `{it['id']}`)")
        out.append(f"   {it['author']} · {it['created']}{stats} · {it['url']}")
        text = it.get("text") or ""
        if text:
            short = text if len(text) <= max_chars else text[:max_chars].rstrip() + " [...]"
            out.append("   " + short.replace("\n", "\n   "))
    if not items:
        out.append("_No posts found._")
    return "\n".join(out)


@dataclass
class Listing:
    title: str
    markdown: str
    links: list[LinkItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


async def posts(
    get: Get,
    subreddit: str | None = None,
    *,
    sort: str = "hot",
    time: str = "week",
    limit: int = 25,
    query: str | None = None,
    author: str | None = None,
    max_text_chars: int = 400,
    base: str | None = None,
    sleep: Sleep = asyncio.sleep,
) -> Listing:
    """Subreddit listing (live via RSS) or a keyword or author search (archive)."""
    subreddit = (subreddit or "").strip().removeprefix("/r/").removeprefix("r/") or None
    sort = sort if sort in SORTS else "hot"
    time = time if time in TIMES else "week"
    limit = max(1, min(limit, 100))
    if not subreddit and not author:
        raise ValueError("give a subreddit or an author")
    base = base or arctic_base()

    def done(title: str, items: list[dict], note: str, warnings: list[str]) -> Listing:
        md = format_listing(f"# {title}", items, note, max_text_chars)
        links = [LinkItem(str(i["title"]), str(i["url"])) for i in items if i.get("url")]
        return Listing(title, md, links, warnings)

    if query or author or not subreddit:
        items = await arctic_posts(get, base, subreddit, query, limit, author, sleep)
        what = f'"{query}"' if query else "newest posts"
        scope = f"r/{subreddit}" if subreddit else f"u/{author}"
        note = "_Source: Arctic Shift archive, newest first. Scores settle ~36 h after posting._"
        return done(f"{scope}: {what}", items, note, [])
    try:
        items = await rss_entries(get, subreddit, sort, time, limit)
        label = sort + (f" ({time})" if sort in ("top", "controversial") else "")
        note = "_Source: Reddit RSS (live ranking, no scores). Open a thread with reddit_thread._"
        return done(f"r/{subreddit}: {label}", items, note, [])
    except RedditError as exc:
        items = await arctic_posts(get, base, subreddit, None, limit, None, sleep)
        note = (
            f"_Reddit RSS failed ({exc}); source: Arctic Shift archive, newest first, "
            f"not ranked by {sort}._"
        )
        return done(f"r/{subreddit}: newest posts", items, note, [f"Reddit RSS failed: {exc}"])


# ---------------------------------------------------------------- the crawl route


def classify(url: str) -> tuple[str, str] | None:
    """("thread", post id) or ("listing", "<sub>/<sort>") for a reddit.com URL, or None."""
    parts = urlparse(url)
    if not _HOST.search(parts.hostname or ""):
        return None
    m = _ID_RE.search(parts.path or "")
    if m:
        return "thread", m.group(1).lower()
    m = _SUB_RE.match(parts.path or "")
    if m:
        return "listing", f"{m.group(1)}/{m.group(2) or 'hot'}"
    return None


class RedditRoute:
    name = NAME
    needs: frozenset[Need] = frozenset({"fetcher"})

    def __init__(
        self,
        sleep: Sleep = asyncio.sleep,
        env: dict[str, str] | None = None,
        *,
        comment_limit: int = 200,
        max_depth: int = 6,
        limit: int = 25,
    ) -> None:
        self.sleep = sleep
        self.env = env
        self.comment_limit = comment_limit
        self.max_depth = max_depth
        self.limit = limit

    def target(self, url: str) -> str | None:
        found = classify(url)
        if found is None:
            return None
        kind, ref = found
        if kind == "thread":
            return f"https://www.reddit.com/comments/{ref}/"
        sub, sort = ref.split("/")
        return f"https://www.reddit.com/r/{sub}/{sort}/"

    async def run(self, ctx: RouteContext) -> RouteResult:
        found = classify(ctx.url)
        if found is None:
            return RouteResult("failed", ctx.fetcher_id, reason="not a thread or a subreddit")

        async def get(url: str) -> EngineReply:
            return await ctx.get(url)

        kind, ref = found
        base = arctic_base(self.env)
        try:
            if kind == "thread":
                t = await thread(
                    get,
                    ref,
                    base=base,
                    sleep=self.sleep,
                    comment_limit=self.comment_limit,
                    max_depth=self.max_depth,
                )
                title, md, links, warnings = t.title, t.markdown, t.links, t.warnings
            else:
                sub, sort = ref.split("/")
                lst = await posts(
                    get, sub, sort=sort, base=base, sleep=self.sleep, limit=self.limit
                )
                title, md, links, warnings = lst.title, lst.markdown, lst.links, lst.warnings
        except RedditError as exc:
            return RouteResult("failed", ctx.fetcher_id, reason=str(exc))
        return RouteResult(
            "partial" if kind == "thread" and warnings else "ok",
            ctx.fetcher_id,
            title=title,
            markdown=md,
            blocks=[Links(links)] if links else [],
            warnings=warnings,
            final_url=ctx.url,
        )
