"""Reddit without the official API: comment threads and subreddit listings.

Reddit's own JSON endpoints answer 403 to logged-out clients, old.reddit asks for a
login, logged-out search answers 403 and RSS was shut off on 2026-11-13. This reads:

- The logged-out thread page (www.reddit.com/comments/<id>/). Its server render
  carries the post and the first comments of the tree, streamed after </html> in
  <template> chunks: <shreddit-post> and <shreddit-comment> attributes plus each
  body in #<thing id>-post-rtjson-content.
- Arctic Shift (https://arctic-shift.photon-reddit.com), a public archive that
  captures posts and comments as they are written: comment trees when the live page
  fails, and every listing and search. Scores settle about 36 h after posting.

Listings and search have no live source without a Reddit session. With one (saved
by /web:login reddit), reddit_posts reads Reddit signed in and falls back to the
archive when that fails. The archive cannot search without a subreddit or an author.

Signed in, Reddit's edge still answers 403 "network security" by path (seen
2026-12-27): hot.json, new.json, rising.json, search.json, api/info.json and by_id.
Other headers or old.reddit.com did not change that for hot.json. With the same
cookies the plain /r/<sub>.json (the hot order), top.json, controversial.json and a
user's submitted.json answer. So new, rising and search are read from the
old.reddit.com page a signed-in visitor sees.

Every request goes through the http step's Fetcher. thread() and posts() serve the
reddit_thread and reddit_posts tools; RedditRoute serves crawl on reddit.com URLs.

Environment: ARCTIC_SHIFT_URL, the archive base URL.
"""

import asyncio
import json
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode, urlparse

from lxml import html as lxml_html
from lxml.etree import ParserError

from ..engines.base import EngineReply
from ..envelope.types import LinkItem, Links
from ..extraction import ReplyRef, RouteFacts, entries, facts
from ._html import to_markdown
from .base import Need, RouteContext, RouteResult

NAME = "reddit-json"
DEFAULT_ARCTIC = "https://arctic-shift.photon-reddit.com"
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
# Reddit shut off RSS and answers logged-out search with 403: listings and search
# need a session once the archive is down.
LIVE_FAILED = "live thread page failed"
LIVE_LISTING_FAILED = "signed-in Reddit listing failed"
NEEDS_SESSION = (
    "Reddit listings and search need a Reddit session while the archive is down: "
    "run /web:login reddit"
)
# The same words as the session store's dead-login notice.
LOGIN_EXPIRED = "Reddit login expired: run /web:login reddit to sign in again"
NEEDS_SCOPE = "give a subreddit, an author or a query"
SEARCH_NEEDS_SESSION = "Search over all of Reddit needs a Reddit session: run /web:login reddit"
ARCHIVE_NEEDS_SCOPE = "The archive can search only with a subreddit or an author"
# Reddit answers an empty listing for these, also for someone who posted a minute ago.
AUTHOR_EMPTY = "Reddit listed no posts by this user; users can hide posts from their profile"
WWW = "https://www.reddit.com"
OLD = "https://old.reddit.com"
SEARCH_SORTS = ("relevance", "hot", "top", "new")
_USER_RE = re.compile(r"^[A-Za-z0-9_-]{2,30}$")
# A subreddit, or u_<name> for a profile.
# Reject reddit.com on purpose. Reddit returns an empty list and only the archive has its posts.
_NAME_RE = re.compile(r"[A-Za-z0-9_-]{2,32}")
_REASON_RE = re.compile(r"^[a-z_]{1,40}$")
_BLOCKED = b"blocked by network security"

# url -> reply: one GET through the http step's fetcher.
type Get = Callable[[str], Awaitable[EngineReply]]
type Sleep = Callable[[float], Awaitable[None]]


class RedditError(Exception):
    """A Reddit source could not answer. The message holds codes only, never a URL."""


class LoginRejected(RedditError):
    """Reddit turned the saved session away: the login is dead."""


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


def _body(reply: EngineReply) -> str:
    if reply.raw is not None:
        return reply.raw.decode("utf-8", "replace")
    return reply.html or reply.markdown


def _outcome(reply: EngineReply) -> str:
    """What came back, for an error: the HTTP code, or the fetch status when there
    was no HTTP answer. Never the engine's error text, which may hold a URL."""
    if reply.http_status is None:
        return f"no HTTP response, fetch {reply.status}"
    if reply.status != "ok" and 200 <= reply.http_status < 300:
        return f"HTTP {reply.http_status}, fetch {reply.status}"
    return f"HTTP {reply.http_status}"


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
            raise RedditError(f"Arctic Shift archive unavailable ({_outcome(reply)})")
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


def _thread_facts(post: dict, comments: list[Comment]) -> RouteFacts:
    """The post and the comments shown. No comments is a fact only when Reddit counts none."""
    root = f"t3_{post['id']}"
    score = post.get("score")

    def replies(under: list[Comment], parent: str) -> list[ReplyRef]:
        return [
            ref
            for c in under
            for ref in ([ReplyRef(c.id, parent)] if c.id else []) + replies(c.replies, c.id)
        ]

    shown = tuple(replies(comments, root))
    return facts(
        identity=None if _title_hidden(post) else post.get("title"),
        root_post=root,
        replies=shown if shown or post.get("num_comments") == 0 else None,
        votes=score if type(score) is int else None,
    )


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
    deep: int = 0  # of those, replies below max_depth
    id: str = ""  # Reddit's full name, "t1_..."


def parse_tree(
    nodes: list, pid: str, depth: int = 0, max_depth: int | None = None
) -> tuple[list[Comment], int, int]:
    """(comments, replies not loaded, of those the ones below max_depth). The archive
    stops at max_depth with a "more" node in place of the deeper replies."""
    comments: list[Comment] = []
    more = deep = 0
    for node in nodes or []:
        if not isinstance(node, dict) or not isinstance(node.get("data"), dict):
            raise RedditError("Arctic Shift returned invalid comment data")
        kind = node.get("kind")
        data = node.get("data") or {}
        if "link_id" in data and data["link_id"] not in (pid, f"t3_{pid}"):
            raise RedditError("comment belongs to another thread")
        if kind == "more":
            count = int(data.get("count") or len(data.get("children") or []) or 0)
            more += count
            if max_depth is not None and depth >= max_depth:
                deep += count
            continue
        if kind != "t1" or not isinstance(data.get("body"), str):
            raise RedditError("Arctic Shift returned invalid comment data")
        replies_raw = data.get("replies")
        children = (
            (replies_raw.get("data") or {}).get("children", [])
            if isinstance(replies_raw, dict)
            else []
        )
        kids, kid_more, kid_deep = parse_tree(children, pid, depth + 1, max_depth)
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
                deep=kid_deep,
                id=f"t1_{data['id']}" if isinstance(data.get("id"), str) else "",
            )
        )

    def rank(c: Comment) -> tuple[int, float]:
        score = c.score if isinstance(c.score, int | float) else 0
        return (0 if c.distinguished == "moderator" else 1, -score)

    comments.sort(key=rank)
    return comments, more, deep


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def format_comments(comments: list[Comment], max_chars: int) -> list[str]:
    lines: list[str] = []
    for c in comments:
        pad = "  " * c.depth
        tag = " (OP)" if c.is_submitter else (" (mod)" if c.distinguished == "moderator" else "")
        body = c.body or "(no text)"
        body = body if len(body) <= max_chars else body[:max_chars].rstrip() + " [...]"
        body = body.replace("\n", f"\n{pad}  ")
        when = _when(c.created)[:10] if c.created not in (None, "") else ""
        stamp = f" ({when})" if when[:4].isdigit() else ""
        lines.append(f"{pad}- **u/{c.author}**{tag} [{c.score}]{stamp} {body}")
        lines.extend(format_comments(c.replies, max_chars))
        if c.more:
            noun = _plural(c.more, "reply", "replies")
            if c.deep >= c.more:
                it = _plural(c.more, "it", "them")
                why = f": deeper than max_depth, raise max_depth to read {it}"
            elif c.deep:
                why = f"; {c.deep} of them deeper than max_depth, raise max_depth to read them"
            else:
                why = ""
            lines.append(f"{pad}  - _[{c.more} more {noun} not loaded{why}]_")
    return lines


@dataclass
class Thread:
    title: str
    markdown: str
    links: list[LinkItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    evidence: RouteFacts = field(default_factory=dict)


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
    """A post and its comment tree as Markdown: the live page, else the archive."""
    pid = post_id(ref)
    try:
        return await live_thread(
            get,
            pid,
            comment_limit=comment_limit,
            max_depth=max_depth,
            max_comment_chars=max_comment_chars,
        )
    except RedditError as live:
        try:
            t = await archive_thread(
                get,
                pid,
                comment_limit=comment_limit,
                max_depth=max_depth,
                max_comment_chars=max_comment_chars,
                base=base,
                sleep=sleep,
                now=now,
            )
        except RedditError as archive:
            raise RedditError(f"{live}; {archive}") from archive
        t.warnings.insert(0, f"{LIVE_FAILED} ({live}); read from the archive")
        return t


_PAGE_HOST = re.compile(r"^(www\.)?reddit\.com$", re.IGNORECASE)
_THING_RE = re.compile(r"^t1_[a-z0-9]{1,12}$", re.IGNORECASE)
_BODY_SUFFIX = "-post-rtjson-content"


def _score(value: str | None) -> int | str:
    try:
        return int(value or "")
    except ValueError:
        return value or "?"


def _iso_ts(value: str | None) -> float | str:
    try:
        return datetime.fromisoformat(value or "").timestamp()
    except ValueError:
        return value or ""


def _fragment(el: Any) -> str:
    if el is None:
        return ""
    md = to_markdown(lxml_html.tostring(el, encoding="unicode"), "https://www.reddit.com/")
    return re.sub(r"(?m)^ (?=\S)", "", md)  # the page's indent before each paragraph


def parse_thread_page(
    page: str, pid: str, *, comment_limit: int, max_depth: int
) -> tuple[dict, list[Comment], int, int]:
    """(post fields, top-level comments, top-level comments cut by the limits, comments
    on Reddit not on the page) from a logged-out thread page. A comment cut by the
    limits counts, with its replies, under its nearest shown ancestor. Raises
    RedditError when the page holds no such post."""
    try:
        root = lxml_html.fromstring(page)
    except ParserError, ValueError:
        raise RedditError("Reddit thread page was not HTML") from None
    # xpath, not iter(): lxml hangs the <template> chunks after </html> where only a
    # document-wide query reaches them.
    posts = root.xpath("//shreddit-post[@id=$id]", id=f"t3_{pid}")
    if not posts:
        raise RedditError("Reddit thread page had no post (login wall or removed)")
    p = posts[0]
    bodies = {
        el.get("id", "")[: -len(_BODY_SUFFIX)]: el
        for el in root.xpath("//*[contains(@id, $suffix)]", suffix=_BODY_SUFFIX)
        if el.get("id", "").endswith(_BODY_SUFFIX)
    }
    author = p.get("author") or "[deleted]"
    post = {
        "id": pid,
        "title": p.get("post-title") or "",
        "author": author,
        "subreddit": (p.get("subreddit-prefixed-name") or "").removeprefix("r/"),
        "created_utc": _iso_ts(p.get("created-timestamp")),
        "score": _score(p.get("score")),
        "num_comments": _score(p.get("comment-count")),
        "url": p.get("content-href") or "",
        "selftext": _fragment(bodies.get(f"t3_{pid}")),
    }
    by_id: dict[str, Comment] = {}
    # A cut comment's thing id to its nearest shown ancestor (None: top level), and
    # whether it was cut for being deeper than max_depth.
    cut_under: dict[str, tuple[Comment | None, bool]] = {}
    top: list[Comment] = []
    shown = hidden = top_cut = 0

    def count_under(anc: Comment | None, n: int, deep: bool) -> None:
        nonlocal top_cut
        if anc is not None:
            anc.more += n
            anc.deep += n if deep else 0
        else:
            top_cut += n

    for c in root.xpath("//shreddit-comment"):
        thing = c.get("thingid") or ""
        if not _THING_RE.match(thing) or (c.get("postid") or f"t3_{pid}") != f"t3_{pid}":
            continue
        depth = int(c.get("depth") or 0) if (c.get("depth") or "0").isdigit() else 0
        parent_id = c.get("parentid") or ""
        parent = by_id.get(parent_id)
        if parent is None and parent_id in cut_under:
            cut_under[thing] = (anc, deep) = cut_under[parent_id]
            count_under(anc, 1, deep)
            hidden += 1
            continue
        if depth >= max_depth or shown >= comment_limit:
            cut_under[thing] = (parent, depth >= max_depth)
            count_under(parent, 1, depth >= max_depth)
            hidden += 1
            continue
        who = c.get("author") or "[deleted]"
        # Reddit drops the author of a deleted or removed comment; an empty body
        # with an author (an image, say) is just empty.
        comment = Comment(
            author=who,
            score=_score(c.get("score")),
            body=_fragment(bodies.get(thing)) or ("[deleted]" if who == "[deleted]" else ""),
            created=_iso_ts(c.get("created")),
            depth=depth,
            is_submitter=who == author and who != "[deleted]",
            id=thing,
        )
        by_id[thing] = comment
        (parent.replies if parent is not None else top).append(comment)
        shown += 1
    # "N more replies" buttons sit in an element slotted into the parent comment.
    for form in root.xpath('//*[@slot="children"]'):
        owner = next(form.iterancestors("shreddit-comment"), None)
        owner_id = (owner.get("thingid") or "") if owner is not None else ""
        if owner_id in by_id:
            anc: Comment | None = by_id[owner_id]
            # Replies of a shown comment at the last shown depth are below max_depth.
            deep = by_id[owner_id].depth + 1 >= max_depth
        elif owner_id in cut_under:
            anc, deep = cut_under[owner_id]
        else:
            continue
        # The button shows twice: once live, once in its loading state.
        for n in form.xpath(".//faceplate-number")[:1]:
            count = _score(n.get("number"))
            if isinstance(count, int):
                count_under(anc, count, deep)
                hidden += count
    total = post["num_comments"] if isinstance(post["num_comments"], int) else 0
    return post, top, top_cut, max(0, total - shown - hidden)


async def live_thread(
    get: Get,
    pid: str,
    *,
    comment_limit: int = 200,
    max_depth: int = 6,
    max_comment_chars: int = 1500,
) -> Thread:
    """A post and the comments on its logged-out Reddit page."""
    reply = await get(f"https://www.reddit.com/comments/{pid}/")
    if reply.http_status != 200 or reply.status != "ok":
        raise RedditError(f"Reddit thread page {_outcome(reply)}")
    final = urlparse(reply.final_url) if reply.final_url else None
    if final and (
        not _PAGE_HOST.match(final.hostname or "") or _ID_RE.search(final.path or "") is None
    ):
        raise RedditError("unexpected thread page destination")
    post, comments, cut, missing = await asyncio.to_thread(
        parse_thread_page,
        _body(reply),
        pid,
        comment_limit=max(1, comment_limit),
        max_depth=max(1, max_depth),
    )
    heading = "## Comments (Reddit's best order, source: live thread page)"
    t = render_thread(post, comments, cut, max_comment_chars, heading)
    if missing:
        t.markdown += f"\n- _[{missing} more {_plural(missing, 'comment', 'comments')} "
        t.markdown += "not on the logged-out page]_"
    return t


async def archive_thread(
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
    """A post and its comment tree from the Arctic Shift archive."""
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

    comments, top_more, _ = parse_tree(tree, pid, max_depth=max(1, max_depth))
    t = render_thread(
        post,
        comments,
        top_more,
        max_comment_chars,
        "## Comments (best first, source: Arctic Shift archive)",
        now=datetime.now(UTC).timestamp() if now is None else now,
    )
    if removed:
        t.warnings.append("post removed or deleted")
    if not comments and post.get("num_comments") not in (0, None, "0"):
        t.warnings.append("the archive returned no comments despite a positive comment count")
    return t


def render_thread(
    post: dict,
    comments: list[Comment],
    top_more: int,
    max_comment_chars: int,
    heading: str,
    *,
    now: float | None = None,
    more_note: str = "raise comment_limit",
) -> Thread:
    """The thread Markdown. now: archive reads, for the young-post note."""
    pid = post["id"]
    age_h = 0.0
    try:
        if now is not None:
            age_h = (now - float(post.get("created_utc") or "")) / 3600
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
    out += ["", heading, ""]
    out += format_comments(comments, max_comment_chars) or ["_No comments._"]
    if top_more:
        noun = _plural(top_more, "comment", "comments")
        out.append(f"- _[{top_more} more {noun} not loaded; {more_note}]_")
    return Thread(title, "\n".join(out), links, [], _thread_facts(post, comments))


# ---------------------------------------------------------------- listings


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


def _live_order(sort: str, *, search: bool, author: str | None) -> str:
    """The order Reddit is asked for: search and a user's posts know fewer sorts."""
    if search:
        return sort if sort in SEARCH_SORTS else "relevance"
    if author:
        return sort if sort in ("hot", "new", "top") else "new"
    return sort


def live_url(
    subreddit: str | None,
    *,
    sort: str,
    time: str,
    limit: int,
    query: str | None,
    author: str | None,
) -> str:
    """The signed-in source of a subreddit feed, a search or a user's posts: listing
    JSON where Reddit serves it, else the old.reddit.com page (see the module notes)."""
    if author and not _USER_RE.fullmatch(author):
        raise RedditError("not a Reddit user name")
    # A name with a slash or dots would send the session to another path.
    if subreddit and not _NAME_RE.fullmatch(subreddit):
        raise RedditError("not a subreddit name")
    search = bool(query or (author and subreddit))
    order = _live_order(sort, search=search, author=author)
    if search:
        words = " ".join(w for w in (query, f"author:{author}" if author else "") if w)
        find = {"q": words, "sort": order, "t": time, "type": "link", "limit": limit}
        if subreddit:
            find["restrict_sr"] = "on"
            return f"{OLD}/r/{quote(subreddit)}/search/?{urlencode(find)}"
        return f"{OLD}/search/?{urlencode(find)}"
    if order in ("new", "rising") and not author:
        return f"{OLD}/r/{quote(subreddit or '')}/{order}/?{urlencode({'limit': limit})}"
    params: dict[str, Any] = {"limit": limit, "raw_json": 1}
    if author:
        params |= {"sort": order, "t": time}
        return f"{WWW}/user/{quote(author)}/submitted.json?{urlencode(params)}"
    if order == "hot":
        return f"{WWW}/r/{quote(subreddit or '')}.json?{urlencode(params)}"
    params["t"] = time
    return f"{WWW}/r/{quote(subreddit or '')}/{order}.json?{urlencode(params)}"


def _has_class(name: str) -> str:
    return f"contains(concat(' ', normalize-space(@class), ' '), ' {name} ')"


def _count(text: str) -> int | None:
    """The number in "1,204 points"."""
    m = re.search(r"-?\d[\d,]*", text)
    return int(m.group().replace(",", "")) if m else None


def _md(el: Any) -> str:
    """Markdown of the post text (div.md) inside el."""
    return "\n\n".join(_fragment(md) for md in el.xpath(f".//div[{_has_class('md')}]")).strip()


def _is_sign_in(root: Any) -> bool:
    """Whether a page is Reddit's sign-in page (auth-flow-manager, seen 2026-12-27) or
    carries a login form."""
    return bool(
        root.xpath(
            "//auth-flow-manager[@step-name='login'] | //input[@type='password']"
            " | //form[contains(@action, '/login')]"
        )
    )


def parse_listing_page(page: str) -> tuple[list[dict], bool]:
    """Posts of a signed-in old.reddit.com feed or search page, with the field names of
    Reddit's listing JSON, and whether a next page exists. text_missing: the page says the
    post has a text and does not carry it (a feed loads the text of text posts on a
    click)."""
    try:
        root = lxml_html.fromstring(page)
    except ParserError, ValueError:
        raise RedditError("Reddit listing page was not HTML") from None
    feed = root.xpath("//*[@id='siteTable']")
    found = root.xpath(f"//div[{_has_class('search-result-listing')}]")
    signed_out = not root.xpath(f"//body[{_has_class('loggedin')}]")
    # Only a listing or the sign-in page tells: a check page must not cost the login.
    if signed_out and (feed or found or _is_sign_in(root)):
        raise LoginRejected("Reddit answered a signed-out page")
    if not feed and not found:
        raise RedditError("Reddit listing page had no post list")
    out = []
    for box in found:
        for el in box.xpath(f".//div[{_has_class('search-result-link')}]"):
            sub = el.xpath(f"string(.//a[{_has_class('search-subreddit-link')}])")
            out.append(
                {
                    "id": (el.get("data-fullname") or "").removeprefix("t3_"),
                    "title": el.xpath(f"string(.//a[{_has_class('search-title')}])").strip(),
                    "author": el.xpath(f"string(.//a[{_has_class('author')}])") or "[deleted]",
                    "subreddit": sub.strip().removeprefix("r/"),
                    "created_utc": _iso_ts(el.xpath("string(.//time/@datetime)")),
                    "score": _count(el.xpath(f"string(.//*[{_has_class('search-score')}])")),
                    "num_comments": _count(
                        el.xpath(f"string(.//a[{_has_class('search-comments')}])")
                    )
                    or 0,
                    "selftext": _md(el),
                }
            )
    for el in feed[0].xpath(f"./div[{_has_class('thing')}]") if feed and not found else []:
        if el.get("data-promoted") == "true":
            continue
        text = ""
        for cached in el.xpath(".//div/@data-cachedhtml"):
            if cached.strip():
                text = text or _md(lxml_html.fragment_fromstring(cached, create_parent="div"))
        button = f"{_has_class('expando-button')} and {_has_class('selftext')}"
        stamp = _count(el.get("data-timestamp") or "")
        out.append(
            {
                "id": (el.get("data-fullname") or "").removeprefix("t3_"),
                "title": el.xpath(f"string(.//a[{_has_class('title')}])").strip(),
                "author": el.get("data-author") or "[deleted]",
                "subreddit": el.get("data-subreddit"),
                "created_utc": None if stamp is None else stamp / 1000,
                "score": _count(el.get("data-score") or ""),
                "num_comments": _count(el.get("data-comments-count") or "") or 0,
                "selftext": text,
                "text_missing": not text and bool(el.xpath(f".//div[{button}]")),
            }
        )
    # No post and no notice means markup this parser does not know, not an empty list.
    notice = f".//*[@id='noresults'] | .//footer/p[{_has_class('info')}]"
    lists = found or feed
    if not out and not any(box.xpath(notice) for box in lists):
        raise RedditError("Reddit listing page had no posts and no empty notice")
    following = ".//a[contains(concat(' ', normalize-space(@rel), ' '), ' next ')]"
    return out, any(box.xpath(following) for box in lists)


def _listing_json(body: bytes) -> tuple[list[Any], bool]:
    """The posts of Reddit's listing JSON (None for a child that is not a post), and
    whether a next page exists."""
    try:
        doc = json.loads(body)
    except ValueError, RecursionError:
        try:
            sign_in = _is_sign_in(lxml_html.fromstring(body.decode("utf-8", "replace")))
        except ParserError, ValueError:
            sign_in = False
        if sign_in:
            raise LoginRejected("Reddit answered its sign-in page") from None
        raise RedditError("Reddit answered a page, not the listing") from None
    data = doc.get("data") if isinstance(doc, dict) and doc.get("kind") == "Listing" else None
    if not isinstance(data, dict) or not isinstance(children := data.get("children"), list):
        raise RedditError("Reddit listing returned invalid data")
    posts = [
        c.get("data") if isinstance(c, dict) and c.get("kind") == "t3" else None for c in children
    ]
    return posts, bool(data.get("after"))


def _refused(reply: EngineReply, body: bytes) -> RedditError:
    """Why a signed-in listing request failed. A 401 or a bounce to the login page
    means Reddit no longer takes the session. A 403 network-security page (or an
    empty 403) is an IP, user-agent or fingerprint block, not a dead login, so the
    session stays. A 403 that names a reason (private, quarantined) is about the
    subreddit."""
    code = reply.http_status
    if code in (301, 302, 303, 307, 308):
        if "/login" in reply.redirect_to or "/account/" in reply.redirect_to:
            return LoginRejected(f"Reddit sent the saved session to sign in (HTTP {code})")
        return RedditError(f"Reddit listing redirected (HTTP {code})")
    if code == 429:
        return RedditError("Reddit rate limit (HTTP 429)")
    if code == 403:
        try:
            doc = json.loads(body or b"{}")
        except ValueError, RecursionError:
            doc = {}
        reason = str(doc.get("reason") or "") if isinstance(doc, dict) else ""
        if _REASON_RE.match(reason):
            return RedditError(f"Reddit refused the listing ({reason})")
        if reply.cloudflare_challenge:
            return RedditError("Reddit bot check (HTTP 403)")
        if _BLOCKED in body.lower() or not body.strip():
            return RedditError("Reddit blocked the signed-in request (HTTP 403 network security)")
    if code == 401:
        return LoginRejected("Reddit refused the saved session (HTTP 401)")
    return RedditError(f"Reddit listing {_outcome(reply)}")


async def live_posts(
    get: Get,
    subreddit: str | None,
    *,
    sort: str,
    time: str,
    limit: int,
    query: str | None,
    author: str | None,
) -> tuple[list[dict], bool]:
    """At most limit posts from Reddit itself, through a Get that sends the session,
    and whether Reddit has more after its page."""
    url = live_url(subreddit, sort=sort, time=time, limit=limit, query=query, author=author)
    reply = await get(url)
    body = reply.raw if reply.raw is not None else (reply.html or reply.markdown).encode()
    if reply.http_status != 200 or reply.status != "ok":
        raise _refused(reply, body)
    if url.startswith(OLD):
        found, more = await asyncio.to_thread(parse_listing_page, body.decode("utf-8", "replace"))
    else:
        found, more = _listing_json(body)
    out = []
    for p in found[:limit]:
        if (
            not isinstance(p, dict)
            or not isinstance(p.get("id"), str)
            or not _BARE_ID_RE.fullmatch(p["id"])
            or not isinstance(p.get("title"), str)
            or not p["title"]
            or not isinstance(p.get("selftext") or "", str)
        ):
            raise RedditError("Reddit listing returned invalid post data")
        community = p.get("subreddit")
        if subreddit and (
            not isinstance(community, str) or community.casefold() != subreddit.casefold()
        ):
            raise RedditError("Reddit listing does not match the requested subreddit")
        out.append(
            {
                "id": p["id"],
                "title": p["title"],
                "author": f"/u/{p.get('author')}",
                "created": _when(p.get("created_utc")),
                "url": f"{WWW}/comments/{p['id']}/",
                "text": (p.get("selftext") or "").strip(),
                "score": p.get("score"),
                "num_comments": p.get("num_comments"),
                "text_missing": bool(p.get("text_missing")),
                # Said per post only where the title does not name it.
                "subreddit": "" if subreddit else community,
            }
        )
    return out, more


def format_listing(header: str, items: list[dict], note: str, max_chars: int) -> str:
    out = [header, note, ""]
    for i, it in enumerate(items, 1):
        stats = ""
        if it.get("score") is not None:
            stats = f" · score {it['score']} · {it.get('num_comments')} comments"
        out.append(f"{i}. **{it['title']}** (id `{it['id']}`)")
        where = f" · r/{it['subreddit']}" if it.get("subreddit") else ""
        out.append(f"   {it['author']}{where} · {it['created']}{stats} · {it['url']}")
        text = it.get("text") or ""
        if text:
            short = text if len(text) <= max_chars else text[:max_chars].rstrip() + " [...]"
            out.append("   " + short.replace("\n", "\n   "))
        elif it.get("text_missing"):
            out.append("   [text not in this listing]")
    if not items:
        out.append("_No posts found._")
    return "\n".join(out)


@dataclass
class Listing:
    title: str
    markdown: str
    links: list[LinkItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # The live listing failed or was skipped: a later call may answer live.
    stale: bool = False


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
    signed_in: Get | None = None,
    on_accepted: Callable[[], None] | None = None,
    on_rejected: Callable[[], None] | None = None,
    expired: bool = False,
) -> Listing:
    """Subreddit listing, keyword or author search. A query alone searches all of
    Reddit, which only the signed-in site can do.

    signed_in: a Get that sends the Reddit session. Reddit's own listing comes first
    then, in the asked order; the archive answers when it fails. on_accepted runs once
    that listing was read, on_rejected when Reddit turns the session away. expired: the
    saved login is known dead. Without a live answer the archive's listing is newest first
    whatever the sort."""
    subreddit = (subreddit or "").strip().removeprefix("/r/").removeprefix("r/") or None
    sort = sort if sort in SORTS else "hot"
    time = time if time in TIMES else "week"
    limit = max(1, min(limit, 100))
    query = (query or "").strip() or None
    if not (subreddit or author or query):
        raise RedditError(NEEDS_SCOPE)
    base = base or arctic_base()

    def done(
        title: str, items: list[dict], note: str, warnings: list[str], stale: bool = False
    ) -> Listing:
        md = format_listing(f"# {title}", items, note, max_text_chars)
        links = [LinkItem(str(i["title"]), str(i["url"])) for i in items if i.get("url")]
        return Listing(title, md, links, warnings, stale)

    scope = f"r/{subreddit}" if subreddit else f"u/{author}" if author else "All of Reddit"
    live = ""
    if signed_in is not None:
        try:
            items, more = await live_posts(
                signed_in, subreddit, sort=sort, time=time, limit=limit, query=query, author=author
            )
        except LoginRejected as exc:
            if on_rejected is not None:
                on_rejected()
            expired, live = True, str(exc)
        except RedditError as exc:
            live = str(exc)
        else:
            if on_accepted is not None:
                on_accepted()
            search = bool(query or (author and subreddit))
            order = _live_order(sort, search=search, author=author)
            # Search keeps to the time range in every order.
            when = f", {time}" if search or order in ("top", "controversial") else ""
            title = f'{scope}: "{query}"' if query else f"{scope}: {order} posts"
            note = f"_Source: Reddit, signed in, {order} order{when}._"
            hidden = sum(i["text_missing"] for i in items)
            left_out = f"Reddit's {order} page leaves out the text of {hidden} "
            left_out += f"{_plural(hidden, 'post', 'posts')}: read one with reddit_thread"
            notes = [left_out] if hidden else []
            if more and len(items) < limit:
                notes.append(f"Reddit's page held {len(items)} of the {limit} asked; more exist")
            if author and not query and not items:
                notes.append(AUTHOR_EMPTY)
            return done(title, items, note, notes)
    if not (subreddit or author):
        if expired:
            raise RedditError(f"{LOGIN_EXPIRED}. {ARCHIVE_NEEDS_SCOPE}")
        why = f"{LIVE_LISTING_FAILED} ({live})" if live else SEARCH_NEEDS_SESSION
        raise RedditError(f"{why}. {ARCHIVE_NEEDS_SCOPE}")
    pre = [LOGIN_EXPIRED] if expired else []
    if live:
        pre.append(f"{LIVE_LISTING_FAILED} ({live}); read from the archive")
    try:
        items = await arctic_posts(get, base, subreddit, query, limit, author, sleep)
    except RedditError as exc:
        why = LOGIN_EXPIRED if expired else (f"{LIVE_LISTING_FAILED} ({live})" if live else "")
        raise RedditError(f"{exc}; {why or NEEDS_SESSION}") from exc
    note = "_Source: Arctic Shift archive, newest first. Scores settle ~36 h after posting._"
    if query or author or not subreddit:
        title = f'{scope}: "{query}"' if query else f"{scope}: newest posts"
        return done(title, items, note, pre, bool(pre))
    warnings = [] if sort == "new" else [f"Reddit has no live {sort} ranking; newest first"]
    return done(f"{scope}: newest posts", items, note, pre + warnings, bool(pre))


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
                evidence = t.evidence
            else:
                sub, sort = ref.split("/")
                lst = await posts(
                    get, sub, sort=sort, base=base, sleep=self.sleep, limit=self.limit
                )
                title, md, links, warnings = lst.title, lst.markdown, lst.links, lst.warnings
                evidence = facts(entries=entries((link.text, link.href) for link in links))
        except RedditError as exc:
            return RouteResult("failed", ctx.fetcher_id, reason=str(exc))
        # A live-page failure note alone: the archive tree is still a whole answer.
        incomplete = [w for w in warnings if not w.startswith(LIVE_FAILED)]
        return RouteResult(
            "partial" if kind == "thread" and incomplete else "ok",
            ctx.fetcher_id,
            title=title,
            markdown=md,
            blocks=[Links(links)] if links else [],
            warnings=warnings,
            final_url=ctx.url,
            evidence=evidence,
        )
