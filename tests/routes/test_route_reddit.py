"""The Reddit route: the recorded thread replayed, Arctic Shift retries, RSS listings."""

import asyncio
import json
import re

import pytest
from routefakes import Replay, context

from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.envelope.types import Links
from frankenweb.routes import reddit

ARCTIC = "https://arctic.test"


def answer(status: int, body: object, ctype: str = "application/json") -> EngineReply:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return EngineReply("ok" if status < 400 else "failed", status, "", ctype, raw=raw)


class Script:
    """A Get that answers from (url regex, reply or list of replies) pairs, in order."""

    def __init__(self, *pairs: tuple[str, EngineReply | list[EngineReply]]) -> None:
        self.pairs = [(re.compile(p), r if isinstance(r, list) else [r]) for p, r in pairs]
        self.urls: list[str] = []

    async def __call__(self, url: str) -> EngineReply:
        self.urls.append(url)
        for pattern, replies in self.pairs:
            if pattern.search(url):
                return replies.pop(0) if len(replies) > 1 else replies[0]
        raise AssertionError(f"unexpected request {url}")


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, s: float) -> None:
        self.calls.append(s)


@pytest.mark.parametrize(
    ("ref", "pid"),
    [
        ("https://www.reddit.com/r/selfhosted/comments/lvvp44/my_dashboard/", "lvvp44"),
        ("https://old.reddit.com/comments/LVVP44", "lvvp44"),
        ("t3_abc123", "abc123"),
        ("abc123", "abc123"),
    ],
)
def test_post_id(ref, pid):
    assert reddit.post_id(ref) == pid


def test_post_id_refuses_other_text():
    with pytest.raises(ValueError, match="not a Reddit post"):
        reddit.post_id("https://example.com/x y")


@pytest.mark.parametrize(
    ("url", "target"),
    [
        ("https://www.reddit.com/comments/lvvp44/", "https://www.reddit.com/comments/lvvp44/"),
        (
            "https://old.reddit.com/r/x/comments/AB12cd/t/",
            "https://www.reddit.com/comments/ab12cd/",
        ),
        ("https://www.reddit.com/r/selfhosted/", "https://www.reddit.com/r/selfhosted/hot/"),
        ("https://www.reddit.com/r/selfhosted/top", "https://www.reddit.com/r/selfhosted/top/"),
        ("https://www.reddit.com/user/someone/", None),
        ("https://notreddit.com/r/selfhosted/", None),
        ("https://example.com/comments/abc123/", None),
    ],
)
def test_target(url, target):
    assert reddit.RedditRoute().target(url) == target


# ---------------------------------------------------------------- the corpus thread


def test_recorded_thread_through_the_route():
    http = Replay("reddit-thread-old")
    route = reddit.RedditRoute(env={})
    url = route.target("https://www.reddit.com/comments/lvvp44/")
    assert url is not None
    res = asyncio.run(route.run(context(url, fetcher=http, fetcher_id=http.id)))
    assert http.unknown == [], http.unknown
    assert res.status == "ok" and res.engine_id == "http-replay"
    assert "My self hosted dashboard" in res.title
    assert "Homer dashboard" in res.markdown and len(res.markdown) >= 2000
    depth = max(
        (len(line) - len(line.lstrip(" "))) // 2
        for line in res.markdown.splitlines()
        if line.lstrip().startswith("- **u/")
    )
    assert depth >= 4
    assert "r/selfhosted" in res.markdown and "68 comments" in res.markdown
    (links,) = res.blocks
    assert isinstance(links, Links) and links.items[0].href == url


def test_arctic_base_from_env():
    assert reddit.arctic_base({}) == reddit.DEFAULT_ARCTIC
    assert (
        reddit.arctic_base({"ARCTIC_SHIFT_URL": " https://mirror.test/ "}) == "https://mirror.test"
    )


# ---------------------------------------------------------------- Arctic Shift answers


CREATED = 1_600_000_000
POST = {
    "id": "abc123",
    "title": "Hello",
    "subreddit": "test",
    "author": "op",
    "created_utc": CREATED,
    "score": 5,
    "num_comments": 3,
    "selftext": "post body",
    "url": "https://example.com/linked",
}
TREE = [
    {
        "kind": "t1",
        "data": {
            "author": "low",
            "score": 1,
            "body": "low reply",
            "replies": {
                "data": {
                    "children": [
                        {
                            "kind": "t1",
                            "data": {
                                "author": "op",
                                "score": 2,
                                "body": "deep",
                                "is_submitter": True,
                            },
                        },
                        {"kind": "more", "data": {"count": 4}},
                    ]
                }
            },
        },
    },
    {"kind": "t1", "data": {"author": "high", "score": 50, "body": "high reply"}},
    {
        "kind": "t1",
        "data": {"author": "mod", "score": 0, "body": "rules", "distinguished": "moderator"},
    },
    {"kind": "more", "data": {"children": ["a", "b"]}},
]


def run_thread(get, **kw):
    kw.setdefault("now", CREATED + 100 * 3600)
    return asyncio.run(
        reddit.thread(get, "abc123", base=ARCTIC, sleep=kw.pop("sleep", Sleeps()), **kw)
    )


def test_thread_markdown_orders_and_nests_comments():
    get = Script(
        (r"/api/posts/ids", answer(200, {"data": [POST]})),
        (r"/comments/tree", answer(200, {"data": TREE})),
    )
    t = run_thread(get)
    md = t.markdown
    assert md.startswith("# Hello\nr/test · u/op · 2020-09-13 12:26 UTC · score 5 · 3 comments")
    assert "Link: https://example.com/linked" in md and "post body" in md
    order = [md.index(x) for x in ("**u/mod** (mod)", "**u/high**", "**u/low**")]
    assert order == sorted(order)
    assert "\n  - **u/op** (OP) [2] deep" in md
    assert "  - _[4 more replies not loaded]_" in md
    assert "- _[2 more comments not loaded; raise comment_limit]_" in md
    assert "Archive note" not in md
    assert [(i.text, i.href) for i in t.links] == [
        ("Thread", "https://www.reddit.com/comments/abc123/"),
        ("Link", "https://example.com/linked"),
    ]
    assert get.urls[1] == (
        f"{ARCTIC}/api/comments/tree?link_id=t3_abc123&limit=200&start_depth=6&start_breadth=200"
    )


def test_young_post_gets_the_archive_note():
    get = Script(
        (r"/api/posts/ids", answer(200, {"data": [POST]})),
        (r"/comments/tree", answer(200, {"data": []})),
    )
    md = run_thread(get, now=CREATED + 3600).markdown
    assert "Archive note: post is under 36 h old" in md and "_No comments archived._" in md


def test_query_timeouts_are_retried_then_given_up():
    sleeps = Sleeps()
    get = Script(
        (
            r"/api/posts/ids",
            [answer(422, {}), answer(200, {"error": "Timeout"}), answer(200, {"data": [POST]})],
        ),
        (r"/comments/tree", answer(200, {"data": []})),
    )
    run_thread(get, sleep=sleeps)
    assert sleeps.calls == list(reddit.RETRY_DELAYS)
    always = Script((r"/api/posts/ids", answer(422, {})))
    with pytest.raises(reddit.RedditError, match="query timed out"):
        run_thread(always)


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (answer(429, {}), "rate limit"),
        (answer(500, {}), "Arctic Shift HTTP 500"),
        (answer(200, {"error": "bad id"}), "answered an error"),
        (answer(200, {"data": []}), "not in the Arctic Shift archive"),
        (answer(200, b"not json"), "invalid data"),
        (answer(200, {}), "invalid data"),
        (answer(200, {"data": [{"junk": True}]}), "invalid post data"),
        (answer(200, {"data": [{**POST, "id": "xyz123"}]}), "different post"),
    ],
)
def test_arctic_failures_name_codes_only(reply, message):
    get = Script((r"/api/posts/ids", reply))
    with pytest.raises(reddit.RedditError, match=message) as err:
        run_thread(get)
    assert "http" not in str(err.value).replace("HTTP", "")


RSS = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><id>t3_abc123</id><title>Live title</title><author><name>/u/op</name></author>
<published>2026-12-01T10:00:00+00:00</published>
<link href="https://www.reddit.com/r/test/comments/abc123/live/"/>
<content type="html">&lt;p&gt;Body &lt;b&gt;text&lt;/b&gt;&lt;/p&gt; [link] [comments]
</content></entry>
</feed>"""


def test_hidden_title_comes_from_the_live_feed_or_the_slug():
    hidden = {
        **POST,
        "title": "[ Removed by moderator ]",
        "url": "https://www.reddit.com/r/t/comments/abc123/the_real_words/",
    }
    get = Script(
        (r"/api/posts/ids", answer(200, {"data": [hidden]})),
        (r"/comments/tree", answer(200, {"data": []})),
        (r"\.rss$", answer(200, RSS, "application/atom+xml")),
    )
    assert run_thread(get).title == "Live title"
    get = Script(
        (r"/api/posts/ids", answer(200, {"data": [hidden]})),
        (r"/comments/tree", answer(200, {"data": []})),
        (r"\.rss$", answer(403, b"")),
    )
    assert run_thread(get).title == "The real words ... (title hidden in archive; from URL)"


# ---------------------------------------------------------------- listings


def test_listing_from_rss():
    get = Script((r"/r/test/top/\.rss\?limit=25&t=week$", answer(200, RSS, "application/atom+xml")))
    lst = asyncio.run(reddit.posts(get, "r/test", sort="top", base=ARCTIC))
    assert lst.title == "r/test: top (week)" and lst.warnings == []
    assert "1. **Live title** (id `abc123`)" in lst.markdown and "Body **text**" in lst.markdown
    assert "[comments]" not in lst.markdown
    assert lst.links[0].href == "https://www.reddit.com/r/test/comments/abc123/live/"


def test_listing_falls_back_to_the_archive():
    get = Script(
        (r"\.rss", answer(403, b"")),
        (r"/api/posts/search\?", answer(200, {"data": [POST]})),
    )
    lst = asyncio.run(reddit.posts(get, "test", base=ARCTIC, sleep=Sleeps()))
    assert lst.title == "r/test: newest posts"
    assert lst.warnings == ["Reddit RSS failed: Reddit RSS HTTP 403"]
    assert "score 5 · 3 comments" in lst.markdown


@pytest.mark.parametrize(
    ("communities", "accepted"),
    [(["other"], False), (["test", "other"], False), ([None], False), (["TeSt"], True)],
)
def test_archive_fallback_checks_every_community(
    communities: list[str | None], accepted: bool
) -> None:
    posts = [dict(POST, id=f"abc{i}", subreddit=sub) for i, sub in enumerate(communities)]

    def reply(url: str) -> EngineReply:
        result = answer(403, b"") if ".rss" in url else answer(200, {"data": posts})
        result.final_url = url
        return result

    http = FakeFetcher("http", reply=reply)
    route = reddit.RedditRoute(sleep=Sleeps(), env={"ARCTIC_SHIFT_URL": ARCTIC})
    ctx = context("https://www.reddit.com/r/test/new/", fetcher=http, fetcher_id=http.id)
    res = asyncio.run(route.run(ctx))
    assert len(http.calls) == 2 and "subreddit=test" in http.calls[1]
    if accepted:
        assert res.status == "ok" and "Hello" in res.markdown and res.blocks
    else:
        assert res.status == "failed" and "subreddit" in res.reason
        assert not res.markdown and not res.blocks


def test_listing_needs_a_subreddit_or_author():
    with pytest.raises(ValueError, match="subreddit or an author"):
        asyncio.run(reddit.posts(Script(), None, base=ARCTIC))


def test_route_reads_a_listing_and_fails_softly():
    class Fetch:
        id = "h"

        def __init__(self, reply: EngineReply) -> None:
            self.reply = reply
            self.urls: list[str] = []

        async def fetch(self, url, opts):
            self.urls.append(url)
            return self.reply

    good = Fetch(answer(200, RSS, "application/atom+xml"))
    route = reddit.RedditRoute(sleep=Sleeps(), env={"ARCTIC_SHIFT_URL": ARCTIC})
    url = "https://www.reddit.com/r/test/new/"
    res = asyncio.run(route.run(context(url, fetcher=good, fetcher_id="h")))
    assert res.status == "ok" and res.title == "r/test: new"
    assert good.urls == ["https://www.reddit.com/r/test/new/.rss?limit=25"]
    bad = Fetch(answer(500, {}))
    res = asyncio.run(
        route.run(context("https://www.reddit.com/comments/abc123/", fetcher=bad, fetcher_id="h"))
    )
    assert res.status == "failed" and res.reason == "Arctic Shift HTTP 500"
    assert bad.urls[0].startswith(ARCTIC)
    res = asyncio.run(
        route.run(context("https://www.reddit.com/user/x/", fetcher=bad, fetcher_id="h"))
    )
    assert res.status == "failed" and res.reason == "not a thread or a subreddit"


@pytest.mark.parametrize("removed", [True, False])
def test_incomplete_threads_are_partial(removed: bool) -> None:
    post = {
        **POST,
        "selftext": "[removed]" if removed else "body",
        "num_comments": 0 if removed else 42,
    }

    class Fetch:
        async def fetch(self, url: str, opts: object) -> EngineReply:
            return answer(200, {"data": [post] if "posts/ids" in url else []})

    res = asyncio.run(
        reddit.RedditRoute().run(
            context("https://www.reddit.com/comments/abc123/", fetcher=Fetch())
        )
    )
    assert res.status == "partial"
    assert ("post removed" if removed else "no comments") in res.warnings[0]


def test_html_archive_responses_are_errors() -> None:
    get = Script(
        (r"\.rss", answer(429, {})),
        (r"posts/ids", answer(200, {"data": [POST]})),
        (r"api/", answer(200, b"<html/>")),
    )
    with pytest.raises(reddit.RedditError, match="invalid data"):
        run_thread(get)
    with pytest.raises(reddit.RedditError, match="invalid data"):
        asyncio.run(reddit.posts(get, "test", base=ARCTIC))


def test_unrelated_json_is_not_a_listing_or_comment_tree() -> None:
    get = Script(
        (r"posts/ids", answer(200, {"data": [POST]})),
        (r"api/", answer(200, {"data": [{"unrelated": True}]})),
    )
    with pytest.raises(reddit.RedditError, match="invalid comment"):
        run_thread(get)
    with pytest.raises(reddit.RedditError, match="invalid post"):
        asyncio.run(reddit.posts(get, "test", query="query", base=ARCTIC))


@pytest.mark.parametrize(
    "feed",
    [
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry/></feed>',
        RSS.replace(b"Live title", b" "),
        RSS.replace(b"t3_abc123", b"t3_xyz123"),
        RSS.replace(b"www.reddit.com", b"wrong.test"),
        RSS.replace(b"/r/test/", b"/r/other/"),
    ],
)
def test_invalid_feed_falls_back_to_verified_posts(feed: bytes) -> None:
    get = Script((r"\.rss", answer(200, feed)), (r"posts/search", answer(200, {"data": [POST]})))
    listing = asyncio.run(reddit.posts(get, "test", base=ARCTIC))
    assert listing.warnings and "Hello" in listing.markdown


@pytest.mark.parametrize("nested", [False, True])
def test_comment_must_belong_to_the_requested_thread(nested: bool) -> None:
    comment = {"kind": "t1", "data": {"body": "unrelated", "link_id": "t3_xyz123"}}
    parent = {"body": "text", "link_id": "t3_abc123", "replies": {"data": {"children": [comment]}}}
    tree = [{"kind": "t1", "data": parent} if nested else comment]
    get = Script(
        (r"posts/ids", answer(200, {"data": [POST]})),
        (r"comments/tree", answer(200, {"data": tree})),
    )
    with pytest.raises(reddit.RedditError, match="another thread"):
        run_thread(get)
