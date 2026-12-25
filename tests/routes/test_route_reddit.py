"""The Reddit route: live thread pages, the recorded archive thread, Arctic Shift retries."""

import asyncio
import json
import re
from pathlib import Path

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


def test_recorded_archive_thread_when_the_live_page_fails():
    """The recording's live page answers 403, so the archive answers, whole: ok."""
    http = Replay("reddit-thread-old")
    route = reddit.RedditRoute(env={})
    url = route.target("https://www.reddit.com/comments/lvvp44/")
    assert url is not None
    res = asyncio.run(route.run(context(url, fetcher=http, fetcher_id=http.id)))
    assert http.unknown == [], http.unknown
    assert res.status == "ok" and res.engine_id == "http-replay"
    assert res.warnings == [
        "live thread page failed (Reddit thread page HTTP 403); read from the archive"
    ]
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
        reddit.archive_thread(get, "abc123", base=ARCTIC, sleep=kw.pop("sleep", Sleeps()), **kw)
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
    shallow = run_thread(get, max_depth=1).markdown
    assert "  - _[4 more replies not loaded: deeper than max_depth, raise max_depth" in shallow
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
    assert "Archive note: post is under 36 h old" in md and "_No comments._" in md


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
        (answer(500, {}), r"Arctic Shift archive unavailable \(HTTP 500\)"),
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


def test_hidden_title_comes_from_the_slug():
    hidden = {
        **POST,
        "title": "[ Removed by moderator ]",
        "url": "https://www.reddit.com/r/t/comments/abc123/the_real_words/",
    }
    get = Script(
        (r"/api/posts/ids", answer(200, {"data": [hidden]})),
        (r"/comments/tree", answer(200, {"data": []})),
    )
    assert run_thread(get).title == "The real words ... (title hidden in archive; from URL)"


# ---------------------------------------------------------------- listings


def test_listing_comes_from_the_archive_newest_first():
    get = Script((r"/api/posts/search\?", answer(200, {"data": [POST]})))
    lst = asyncio.run(reddit.posts(get, "test", sort="top", base=ARCTIC, sleep=Sleeps()))
    assert lst.title == "r/test: newest posts"
    assert lst.warnings == ["Reddit has no live top ranking; newest first"]
    assert "score 5 · 3 comments" in lst.markdown
    assert not any(".rss" in url for url in get.urls)
    new = asyncio.run(reddit.posts(get, "test", sort="new", base=ARCTIC, sleep=Sleeps()))
    assert new.warnings == []


def test_listing_failure_says_a_session_is_needed():
    get = Script((r"/api/posts/search\?", answer(301, b"", "text/html")))
    with pytest.raises(reddit.RedditError) as err:
        asyncio.run(reddit.posts(get, "test", query="codec", base=ARCTIC, sleep=Sleeps()))
    assert str(err.value) == (
        "Arctic Shift archive unavailable (HTTP 301); " + reddit.NEEDS_SESSION
    )


@pytest.mark.parametrize(
    ("communities", "accepted"),
    [(["other"], False), (["test", "other"], False), ([None], False), (["TeSt"], True)],
)
def test_archive_fallback_checks_every_community(
    communities: list[str | None], accepted: bool
) -> None:
    posts = [dict(POST, id=f"abc{i}", subreddit=sub) for i, sub in enumerate(communities)]

    def reply(url: str) -> EngineReply:
        result = answer(200, {"data": posts})
        result.final_url = url
        return result

    http = FakeFetcher("http", reply=reply)
    route = reddit.RedditRoute(sleep=Sleeps(), env={"ARCTIC_SHIFT_URL": ARCTIC})
    ctx = context("https://www.reddit.com/r/test/new/", fetcher=http, fetcher_id=http.id)
    res = asyncio.run(route.run(ctx))
    assert len(http.calls) == 1 and "subreddit=test" in http.calls[0]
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

    good = Fetch(answer(200, {"data": [POST]}))
    route = reddit.RedditRoute(sleep=Sleeps(), env={"ARCTIC_SHIFT_URL": ARCTIC})
    url = "https://www.reddit.com/r/test/new/"
    res = asyncio.run(route.run(context(url, fetcher=good, fetcher_id="h")))
    assert res.status == "ok" and res.title == "r/test: newest posts"
    assert len(good.urls) == 1 and good.urls[0].startswith(f"{ARCTIC}/api/posts/search?")
    bad = Fetch(answer(500, {}))
    res = asyncio.run(
        route.run(context("https://www.reddit.com/comments/abc123/", fetcher=bad, fetcher_id="h"))
    )
    assert res.status == "failed" and res.reason == (
        "Reddit thread page HTTP 500; Arctic Shift archive unavailable (HTTP 500)"
    )
    assert bad.urls[0] == "https://www.reddit.com/comments/abc123/"
    assert bad.urls[1].startswith(ARCTIC)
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
            if url.startswith("https://www.reddit.com/"):
                return answer(403, b"", "text/html")
            return answer(200, {"data": [post] if "posts/ids" in url else []})

    res = asyncio.run(
        reddit.RedditRoute().run(
            context("https://www.reddit.com/comments/abc123/", fetcher=Fetch())
        )
    )
    assert res.status == "partial"
    assert (
        res.warnings[0]
        == "live thread page failed (Reddit thread page HTTP 403); read from the archive"
    )
    assert ("post removed" if removed else "no comments") in res.warnings[1]


def test_html_archive_responses_are_errors() -> None:
    get = Script(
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


# ---------------------------------------------------------------- live thread pages

PAGE = (Path(__file__).parent / "fixtures/reddit/thread-logged-out.html").read_text()
LIVE = "https://www.reddit.com/comments/w06edn/"
CANONICAL = "https://www.reddit.com/r/AndroidAuto/comments/w06edn/android_auto_wired/"


def page(html: str = PAGE, status: int = 200, final: str = CANONICAL) -> EngineReply:
    ok = "ok" if status == 200 else "blocked" if status == 403 else "failed"
    return EngineReply(ok, status, final, "text/html", html=html)


def test_live_thread_from_the_logged_out_page() -> None:
    """A recorded logged-out page (scrubbed): comments streamed after </html>."""
    get = Script((r"^https://www\.reddit\.com/comments/w06edn/$", page()))
    t = asyncio.run(reddit.thread(get, "https://www.reddit.com/r/AndroidAuto/comments/w06edn/"))
    assert get.urls == [LIVE]
    assert t.title.startswith("Android Auto Wired / Wireless audio CODEC & Bitrate?")
    md = t.markdown
    assert md.startswith(
        f"# {t.title}\nr/AndroidAuto · u/user1 · 2022-07-16 02:59 UTC · score 33 · 23 comments"
    )
    assert "Link: https://i.redd.it/x77cqzxwntb91.jpg" in md
    assert "source: live thread page" in md and "Archive note" not in md
    comments = [line for line in md.splitlines() if line.lstrip().startswith("- **u/")]
    assert len(comments) == 15
    assert comments[0] == (
        "- **u/user2** [5] (2022-07-16) That's a neat little dual screen set-up, can you "
        "explain how it is set up and works?"
    )
    assert comments[1].startswith("  - **u/user1** (OP) [2] (2022-07-22) The bottom screen")
    assert "\n    - **u/user4** [1] (2023-05-29) Oh nvm" in md  # depth 2
    assert "[spec that I found online](https://milek7.pl/" in md
    assert "[u/user12](https://www.reddit.com/user/user12/)" in md
    # 15 on the page, 2 + 4 behind "more replies", 2 not on the page at all: 23.
    assert md.count("more replies not loaded") == 2
    assert md.endswith("- _[2 more comments not on the logged-out page]_")
    assert t.warnings == []
    assert [(i.text, i.href) for i in t.links] == [
        ("Thread", LIVE),
        ("Link", "https://i.redd.it/x77cqzxwntb91.jpg"),
    ]


def test_live_thread_limits() -> None:
    get = Script((r"reddit\.com/comments/", page()))
    t = asyncio.run(reddit.thread(get, "w06edn", comment_limit=3, max_depth=1))
    comments = [line for line in t.markdown.splitlines() if "- **u/" in line]
    assert len(comments) == 3 and all(line.startswith("- **u/") for line in comments)
    # Every one of the 23 comments is shown or counted once, under the nearest shown
    # comment or at the top: cut by the limits, or not on the page at all.
    md = t.markdown
    # max_depth=1 cuts every reply: the line says so and how to read them.
    raise_depth = "deeper than max_depth, raise max_depth to read"
    assert f"  - _[1 more reply not loaded: {raise_depth} it]_" in md
    assert f"  - _[4 more replies not loaded: {raise_depth} them]_" in md
    assert f"  - _[7 more replies not loaded: {raise_depth} them]_" in md
    assert "- _[6 more comments not loaded; raise comment_limit]_" in md
    assert md.endswith("- _[2 more comments not on the logged-out page]_")
    deep = asyncio.run(reddit.thread(get, "w06edn", comment_limit=3))
    assert "- _[14 more comments not loaded; raise comment_limit]_" in deep.markdown
    # Reddit's own "more replies" buttons above max_depth carry no depth hint.
    full = asyncio.run(reddit.thread(get, "w06edn")).markdown
    assert "      - _[2 more replies not loaded]_" in full
    long = asyncio.run(reddit.thread(get, "w06edn", max_comment_chars=40))
    assert "dual screen set-up, [...]" in long.markdown


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (page(status=403), "Reddit thread page HTTP 403"),
        (page(html="<html><body>Log in to Reddit</body></html>"), "had no post"),
        (page(PAGE.replace('id="t3_w06edn"', 'id="t3_other1"')), "had no post"),
        (page(final="https://www.reddit.com/login/"), "unexpected thread page destination"),
        (page(final="https://evil.test/comments/w06edn/"), "unexpected thread page destination"),
    ],
)
def test_live_failures_fall_back_to_the_archive(reply: EngineReply, reason: str) -> None:
    get = Script(
        (r"^https://www\.reddit\.com/", reply),
        (r"/api/posts/ids", answer(200, {"data": [{**POST, "id": "w06edn"}]})),
        (r"/comments/tree", answer(200, {"data": TREE})),
    )
    t = asyncio.run(reddit.thread(get, "w06edn", base=ARCTIC, sleep=Sleeps()))
    assert "source: Arctic Shift archive" in t.markdown
    assert reason in t.warnings[0] and t.warnings[0].endswith("read from the archive")
    down = Script((r"^https://www\.reddit\.com/", reply), (r"/api/", answer(301, b"", "text/html")))
    with pytest.raises(reddit.RedditError) as err:
        asyncio.run(reddit.thread(get=down, ref="w06edn", base=ARCTIC, sleep=Sleeps()))
    assert reason in str(err.value)
    assert str(err.value).endswith("; Arctic Shift archive unavailable (HTTP 301)")


def test_empty_bodies_are_deleted_only_when_reddit_says_so() -> None:
    body = 'id="t1_igex6cl-post-rtjson-content"'
    assert body in PAGE
    blank = PAGE.replace(body, 'id="t1_unused-post-rtjson-content"')
    get = Script((r"reddit\.com/comments/", page(blank)))
    md = asyncio.run(reddit.thread(get, "w06edn")).markdown
    assert "- **u/user2** [5] (2022-07-16) (no text)" in md
    gone = blank.replace('author="user2" thingid="t1_igex6cl"', 'thingid="t1_igex6cl"')
    get = Script((r"reddit\.com/comments/", page(gone)))
    md = asyncio.run(reddit.thread(get, "w06edn")).markdown
    assert "- **u/[deleted]** [5] (2022-07-16) [deleted]" in md


def test_a_live_deleted_comment_reads_as_deleted() -> None:
    """A real logged-out page (2026-12-25, scrubbed, one branch kept): Reddit marks the
    comment author="[deleted]" and sends no body or score for it."""
    deleted = (Path(__file__).parent / "fixtures/reddit/thread-deleted-comment.html").read_text()
    assert 'thingid="t1_c60npsu"' in deleted and 'author="[deleted]"' in deleted
    final = "https://www.reddit.com/r/IAmA/comments/z1c9z/i_am_barack_obama/"
    get = Script((r"reddit\.com/comments/z1c9z/", page(deleted, final=final)))
    md = asyncio.run(reddit.thread(get, "z1c9z")).markdown
    comments = [line for line in md.splitlines() if "- **u/" in line]
    assert len(comments) == 3
    assert comments[1].startswith("  - **u/user1** (OP) [2951] (2012-08-29) It's hard")
    assert comments[2] == "    - **u/[deleted]** [?] (2012-08-29) [deleted]"
    assert "      - _[33 more replies not loaded]_" in md


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (EngineReply("failed", None, "", error="connect"), "no HTTP response, fetch failed"),
        (EngineReply("blocked", 200, CANONICAL), "HTTP 200, fetch blocked"),
    ],
)
def test_failures_without_a_code_say_what_happened(reply: EngineReply, reason: str) -> None:
    get = Script((r"^https://www\.reddit\.com/", reply), (r"/api/", reply))
    with pytest.raises(reddit.RedditError) as err:
        asyncio.run(reddit.thread(get=get, ref="w06edn", base=ARCTIC, sleep=Sleeps()))
    assert str(err.value) == (
        f"Reddit thread page {reason}; Arctic Shift archive unavailable ({reason})"
    )
    assert "None" not in str(err.value)


def test_crawl_route_reads_the_live_thread() -> None:
    http = FakeFetcher("http", reply=lambda url: page() if url == LIVE else answer(599, b""))
    route = reddit.RedditRoute(env={"ARCTIC_SHIFT_URL": ARCTIC})
    url = route.target("https://www.reddit.com/r/AndroidAuto/comments/w06edn/slug/")
    assert url == LIVE
    res = asyncio.run(route.run(context(url, fetcher=http, fetcher_id=http.id)))
    assert http.calls == [LIVE]
    assert res.status == "ok" and "source: live thread page" in res.markdown
    assert res.markdown.count("- **u/") == 15
