import subprocess
import sys
from pathlib import Path

import pytest

from frankenweb import judge
from frankenweb.engines.base import EngineReply

T = judge.Thresholds()
ARTICLE = "\n\n".join(f"Paragraph {i}: " + "word " * 40 for i in range(6))


def page(html: str = "", status: int = 200, ctype: str = "text/html", **kw) -> EngineReply:
    st = "not_found" if status in (404, 410) else "ok" if status < 400 else "failed"
    return EngineReply(st, status, "https://x.test/p", ctype, html=html, **kw)


def test_real_article_is_ok():
    html = f"<html><body><article>{ARTICLE}</article></body></html>"
    assert judge.judge(page(html), ARTICLE, html, "http", T) == judge.Verdict("ok")


def test_short_page_is_thin_not_blocked():
    v = judge.judge(page("<body>hi</body>"), "hi there", "<body>hi</body>", "http", T)
    assert v.kind == "thin" and v.outcome == "thin" and "8 chars" in v.reason


@pytest.mark.parametrize(
    "text",
    ["Just a moment...", "Please verify you are human", "Log in to continue", "Access Denied"],
)
def test_challenge_markers_on_short_pages(text):
    v = judge.judge(page(f"<body>{text}</body>"), text, f"<body>{text}</body>", "http", T)
    assert v.kind == "challenge" and v.outcome == "blocked"


def test_logged_out_reddit_thread_is_a_login_wall() -> None:
    """A logged-out Reddit thread streams its comments after </html>; the main-content
    step keeps the timestamp and sign-up banner, which must not pass as the page."""
    from frankenweb import chains
    from frankenweb.engines.base import EngineContext
    from frankenweb.engines.html_to_markdown import Converter
    from frankenweb.engines.trafilatura import MainContent

    fixture = Path(__file__).parent / "routes/fixtures/reddit/thread-logged-out.html"
    html = fixture.read_text()
    url = "https://www.reddit.com/r/AndroidAuto/comments/w06edn/"
    reply = EngineReply("ok", 200, url, "text/html", html=html)
    main = MainContent(EngineContext("trafilatura", "x"))
    _, md, _ = chains.convert(reply, main, Converter(EngineContext("html-to-markdown", "x")))
    assert md.index("5y ago") < md.index("Join the most real place on the internet")
    v = judge.judge(reply, md, html, "http", T)
    assert (v.kind, v.outcome, v.reason) == ("challenge", "blocked", "Reddit login wall")


def test_challenge_marker_in_a_long_article_is_not_a_challenge():
    md = ARTICLE * 5 + "\n\nCloudflare shows Just a moment... pages to bots."
    html = f"<body>{md}</body>"
    assert len(md) > judge.CHALLENGE_SCAN
    assert judge.judge(page(html), md, html, "http", T).kind == "ok"


def test_challenge_in_the_html_head_of_a_short_page():
    html = "<html><head><title>Just a moment...</title></head><body>x</body></html>"
    assert judge.judge(page(html), "x", html, "http", T).kind == "challenge"


def test_engine_blocked_and_failed():
    blocked = EngineReply("blocked", 403, "https://x.test/", "text/html")
    assert judge.judge(blocked, "", "", "http", T) == judge.Verdict("challenge", "HTTP 403")
    failed = EngineReply("failed", 500, "https://x.test/", "text/html")
    assert judge.judge(failed, "", "", "http", T) == judge.Verdict("failed", "HTTP 500")


@pytest.mark.parametrize("status", [404, 410])
def test_404_and_410_are_final(status):
    v = judge.judge(page("<body>gone</body>", status), ARTICLE, "", "http", T)
    assert v.kind == "not_found" and v.outcome == "not_found"


def test_script_shell():
    html = "<html><body>" + "<script>x()</script>" * 6000 + "<p>tiny text</p></body></html>"
    md = "word " * 100  # 500 chars of text in about 130 KB of HTML
    assert len(html) > judge.SHELL_MIN_HTML
    v = judge.judge(page(html), md, html, "http", T)
    assert v.kind == "shell" and v.reason.startswith("script shell")
    # Off when the ratio knob is 0; a rendered page is judged by its own, stricter rule.
    assert judge.script_shell(md, html, ratio=0) is None


def test_partial_text_on_a_page_that_shows_much_more_text():
    shown = "<li>" + "item text " * 5 + "</li>"
    html = f"<html><body><p>{ARTICLE}</p><ul>{shown * 200}</ul></body></html>"
    v = judge.judge(page(html), ARTICLE, html, "http", T)
    assert v.kind == "shell" and v.reason.startswith("partial text")
    off = judge.Thresholds(min_coverage=0)
    assert judge.judge(page(html), ARTICLE, html, "http", off).kind == "ok"


def test_empty_app_root_with_text_only_from_metadata():
    html = (
        '<html><head><meta name="description" content="x"></head>'
        '<body><div id="app"></div></body></html>'
    )
    v = judge.judge(page(html), ARTICLE, html, "http", T)
    assert v.kind == "shell" and v.reason.startswith("empty app root")


def test_loading_placeholders_and_templates():
    md = "Loading...\n\nPlease wait\n\nOrder status"
    assert (why := judge.loading_shell(md)) and why.startswith("loading placeholders")
    tmpl = "Parcel {{ item.id }} from {{ item.from }} to {{ item.to }}"
    assert (why := judge.loading_shell(tmpl)) and why.startswith("unrendered templates")
    # Code that shows template syntax is documentation, not a shell.
    assert judge.loading_shell(f"```\n{tmpl}\n```") is None
    # A short skeleton is a shell, not a thin page: a browser gets a go.
    v = judge.judge(page("<body>x</body>"), md, "<body>x</body>", "http", T)
    assert v.kind == "shell"


def test_rendered_shell_only_for_rendered_steps():
    html = "<html><body>" + "<div></div>" * 20000 + "<p>x</p></body></html>"
    md = "word " * 100
    assert judge.judge(page(html), md, html, "rendered", T).kind == "shell"
    assert judge.judge(page(html), md, html, "final", T).kind == "ok"


def test_documents_have_no_minimum_but_need_text():
    reply = EngineReply("ok", 200, "https://x.test/a.pdf", "text/markdown", markdown="Form A")
    assert judge.judge(reply, "Form A", "", "document", T).kind == "ok"
    assert judge.judge(reply, "  ", "", "document", T).kind == "thin"


# ---------------------------------------------------------------- B1


@pytest.mark.parametrize(
    ("ctype", "head", "url", "kind"),
    [
        ("application/pdf", b"%PDF-1.7", "https://x.test/a", "pdf"),
        ("application/octet-stream", b"%PDF-1.4", "https://x.test/a", "pdf"),
        ("", b"  %PDF-1.4", "https://x.test/a", "pdf"),
        (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            b"PK\x03\x04",
            "https://x.test/a",
            "office",
        ),
        ("application/zip", b"PK\x03\x04", "https://x.test/form.docx", "office"),
        ("application/zip", b"PK\x03\x04", "https://x.test/a.zip", "binary"),
        ("image/png", b"\x89PNG", "https://x.test/a.png", "binary"),
        # A docx sent as text is still not text.
        ("text/plain", b"PK\x03\x04\x00\x00\x08\x00", "https://x.test/a", "binary"),
        ("binary/octet-stream", b"plain words", "https://x.test/a.txt", None),
        ("text/html", b"<html>", "https://x.test/", None),
        ("application/json", b'{"a": 1}', "https://x.test/", None),
    ],
)
def test_body_kind(ctype, head, url, kind):
    assert judge.body_kind(ctype, head, url) == kind


def test_document_reply_is_never_judged_as_text():
    raw = b"%PDF-1.7\n" + b"x" * 5000
    reply = EngineReply("ok", 200, "https://x.test/r", "application/pdf", raw=raw)
    v = judge.judge(reply, "x" * 5000, "", "http", T)
    assert v.kind == "document" and v.document == "pdf"
    garbage = EngineReply("ok", 200, "https://x.test/r", "text/html", html="\x00PK" * 900)
    # Binary bytes under a text type: that answer failed, the chain goes on.
    v = judge.judge(garbage, "PK" * 900, "", "http", T)
    assert v == judge.Verdict("failed", "binary bytes under a text content type")


def test_document_url_and_hash_route():
    assert judge.document_url("https://x.test/a/B.PDF?x=1") == "pdf"
    assert judge.document_url("https://x.test/t.xlsx") == "office"
    assert judge.document_url("https://x.test/pdf/123") is None
    assert judge.hash_route("https://x.test/track#/results/1")
    assert judge.hash_route("https://x.test/app#!/x")
    assert not judge.hash_route("https://x.test/doc#section")


def test_thresholds_from_env_are_strict():
    t = judge.Thresholds.from_env({"FETCH_SHELL_RATIO": "0", "FETCH_MIN_COVERAGE": "0.5"})
    assert (t.shell_ratio, t.min_coverage, t.min_chars) == (0.0, 0.5, judge.DEFAULT_MIN_CHARS)
    assert judge.Thresholds.from_env({}) == judge.Thresholds()
    for bad in ("x", "-1", "2"):
        with pytest.raises(judge.JudgeError, match="FETCH_SHELL_RATIO"):
            judge.Thresholds.from_env({"FETCH_SHELL_RATIO": bad})


def test_visible_text_skips_scripts_and_counts_the_body():
    html = (
        "<html><head><title>T</title><script>var a = 'hidden';</script></head>"
        "<body><p>ab  cd</p><style>x{}</style></body></html>"
    )
    assert judge.visible_text(html) == (len("Tab cd"), len("ab cd"))  # lxml joins nodes
    assert judge.visible_text("plain")[1] is None


def test_not_found_by_code_or_by_engine_status():
    # A browser engine may report a 410 as a plain failure: the code still ends the chain.
    failed_410 = EngineReply("failed", 410, "https://x.test/", "text/html")
    assert judge.judge(failed_410, "", "", "rendered", T).kind == "not_found"
    no_code = EngineReply("not_found", None, "https://x.test/", "text/html")
    assert judge.judge(no_code, "", "", "http", T) == judge.Verdict("not_found", "HTTP 404")


def test_misdecoded_text_is_text_n1():
    """N1: a cp1251 page decoded as UTF-8 is full of U+FFFD but stays a page."""
    cyr = ("Привет мир, это страница на русском языке. " * 60).encode("cp1251")
    head = cyr.decode("utf-8", errors="replace").encode("utf-8")[: judge.SNIFF_BYTES]
    assert judge.body_kind("text/html", head, "https://x.test/") is None
    assert judge.body_kind("", head, "https://x.test/") == "binary"  # untyped: sniffed


def test_error_replies_are_errors_whatever_the_body_n2():
    png = EngineReply("failed", 500, "https://x.test/", "image/png", raw=b"\x89PNG\r\n")
    assert judge.judge(png, "", "", "http", T) == judge.Verdict("failed", "HTTP 500")
    pdf = EngineReply("failed", 503, "https://x.test/", "application/pdf", raw=b"%PDF-1.7")
    assert judge.judge(pdf, "", "", "http", T).kind == "failed"


# ---------------------------------------------------------------- short script apps

REPO = Path(__file__).resolve().parents[1]
EXAMPLE_HTML = (REPO / "corpus" / "fixtures" / "example-domain" / "00.html").read_text()
APP_SHELL_HTML = (REPO / "tests" / "fixtures" / "app-shell.html").read_text()


def test_example_com_is_a_short_page_not_a_shell():
    """example.com: 156 chars in <body> and one external script, no inline code."""
    md = "# Example Domain\n\nThis domain is for use in documentation examples."
    assert judge.visible_text(EXAMPLE_HTML)[1] == 156 and "<script src" in EXAMPLE_HTML
    assert judge.script_app(EXAMPLE_HTML) is None
    v = judge.judge(page(EXAMPLE_HTML), md, EXAMPLE_HTML, "http", T)
    assert v.kind == "thin" and v.reason.startswith("thin page")


def test_short_app_shell_is_a_shell_on_the_http_step():
    """An empty #root, an empty body and a state script: a browser gets a go."""
    md = "# Shop\n\nA small shop built as a single-page app."
    v = judge.judge(page(APP_SHELL_HTML), md, APP_SHELL_HTML, "http", T)
    assert v.kind == "shell" and v.reason == "script app (0 chars shown in <body>, 2 scripts)"
    # A browser already ran its scripts: there the short page is only thin.
    assert judge.judge(page(APP_SHELL_HTML), md, APP_SHELL_HTML, "rendered", T).kind == "thin"
    # Long enough markdown is judged by the long-page rules, not this one.
    assert judge.judge(page(APP_SHELL_HTML), ARTICLE, APP_SHELL_HTML, "http", T).kind == "shell"


def app(body: str = "", head: str = "") -> str:
    return f"<html><head><title>T</title>{head}</head><body>{body}</body></html>"


CODE = "<script>" + "x" * 1000 + "</script>"  # the floor, APP_MIN_INLINE_CODE
SHORT_CODE = "<script>" + "x" * 999 + "</script>"
JS = '<script src="/app.js"></script>'
TEXT = "w" * 60  # above the bare-body floor, so the other two rules decide'


@pytest.mark.parametrize(
    ("html", "shell"),
    [
        (app('<div id="root"></div>' + JS), True),
        (app("<div id=app>\n<!-- filled by JS --> </div>" + JS), True),
        (app("<app-root></app-root>", head='<script type="module" src="/m.js"></script>'), True),
        (app('<div id="root"></div>'), False),  # no script can fill it
        (app(f'<div id="root"><p>{TEXT}</p></div>' + JS), False),  # not empty
        (app(f'<div id="rooted"></div><p>{TEXT}</p>' + JS), False),  # not a mount id
        (app(f'<div id="root"></div><p>{TEXT}</p>' + JS), True),  # empty mount
        # An empty mount is a shell whatever the text around it (N1); the body cap
        # applies to the inline-code rule only.
        (app('<div id="root"></div>' + "<p>" + "w" * 200 + "</p>" + JS), True),
        (app("<p>" + "w" * 199 + "</p><script>" + "x" * 1990 + "</script>"), True),
        (app("<p>" + "w" * 200 + "</p><script>" + "x" * 2000 + "</script>"), False),
        (app('<div id="root"></div><script type="application/ld+json">{}</script>'), False),
        # A body that shows next to nothing, whatever holds it: a spinner, an unknown id.
        (app('<div id="rooted"></div>' + JS), True),
        (app('<div id="root"><div class="loader"></div></div>' + JS), True),
        (app("<p>" + "w" * 49 + "</p>" + JS), True),
        (app("<p>" + "w" * 50 + "</p>" + JS), False),
        (app("<p>" + "w" * 100 + "</p>" + CODE), True),  # code = 10 times the text
        (app("<p>" + "w" * 101 + "</p>" + CODE), False),  # under 10 times
        (app(f"<p>{TEXT}</p>" + SHORT_CODE), False),  # under the inline code floor
        (app(f"<p>{TEXT}</p>" + CODE), True),
        (app("<p>hi</p>" + CODE.replace("<script>", '<script type="application/json">')), False),
        (app("<p>hi</p>" + CODE.replace("<script>", '<script type="text/x-template">')), False),
    ],
)
def test_script_app_rules(html, shell):
    assert (judge.script_app(html) is not None) is shell, html[:120]
    v = judge.judge(page(html), "short text", html, "http", T)
    assert v.kind == ("shell" if shell else "thin")


SCRIPT_APP_PAGES = REPO / "tests" / "fixtures" / "script-app"


def script_app_page(key: str) -> str:
    return (SCRIPT_APP_PAGES / f"{key}.html").read_text()


@pytest.mark.parametrize("key", ["j5", "j6", "j7", "j11", "j12"])
def test_ssr_roots_that_hold_content_are_not_shells(key):
    """Next, Nuxt 3, React 18, Gatsby and Vue 2 SSR: the root holds the page. Nuxt 3 and
    React 18 wrap it in comment markers, which must not read as one empty comment."""
    html = script_app_page(key)
    assert judge.script_app(html) is None
    assert judge.judge(page(html), "short text", html, "http", T).kind == "thin"


TIMED = """
import sys, time
from frankenweb import judge
html = sys.stdin.read()
started = time.perf_counter()
verdict = judge.script_app(html)
print(f"{time.perf_counter() - started:.3f} {verdict!r}")
"""


def timed_script_app(html: str) -> tuple[float, str]:
    """script_app's own time and verdict, in a subprocess that a timeout can stop."""
    try:
        out = subprocess.run(
            [sys.executable, "-c", TIMED],
            input=html,
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("script_app ran for more than 20 s")
    took, verdict = out.stdout.split(maxsplit=1)
    return float(took), verdict.strip()


@pytest.mark.parametrize(
    "inner",
    [
        "<x-a>" * 40_000,  # nested custom elements, never closed
        "<div id=app>" * 40_000,
        "<x-a>" * 40_000 + "<b>t</b>" * 40_000,  # and text under all of them
        "<div id=app>" * 40_000 + "<b>t</b>" * 40_000,
    ],
    ids=["custom", "strong", "custom-with-text", "strong-with-text"],
)
def test_deeply_nested_mounts_stay_linear(inner: str) -> None:
    """Every open mount used to be walked on every tag and text node: 80 s on 507 KB."""
    took, verdict = timed_script_app(app(f"<p>{TEXT}</p>{inner}" + JS))
    assert took < 5.0, (took, verdict)  # 0.24 s here; the quadratic pass took 20 to 80 s


@pytest.mark.parametrize("sep", ["", "\n"])
def test_many_comments_in_a_mount_do_not_backtrack(sep):
    """The judge runs on the event loop: 30 comments must not take minutes (2^29 splits).
    A subprocess, because a regex holds the GIL: a thread could not time it out."""
    comments = sep.join(["<!---->"] * 30)
    html = app(f'<div id="app">{comments}<p>{"w" * 60}</p></div>' + JS)
    took, verdict = timed_script_app(html)
    assert verdict == "None" and took < 0.5, (took, verdict)


@pytest.mark.parametrize("key", ["n1", "n2", "n3", "n4", "n5", "n7", "n8"])
def test_empty_mounts_are_shells_whatever_the_chrome_around_them(key):
    """An island root between a server-rendered header and footer, a spinner in #root,
    Quasar's #q-app, #react-root, an Angular selector, an upper-case id."""
    html = script_app_page(key)
    assert (why := judge.script_app(html)) and why.startswith("script app (empty mount "), why
    assert judge.judge(page(html), "short text", html, "http", T).kind == "shell"


def test_a_meta_refresh_stub_with_no_script_is_not_a_script_app():
    assert judge.script_app(script_app_page("n6")) is None


@pytest.mark.parametrize("shape", ["http", "rendered", "final"])
@pytest.mark.parametrize("text", [TEXT, ARTICLE])
def test_immediate_refresh_ignores_text_length(shape: judge.StepShape, text: str) -> None:
    meta = '<meta http-equiv="REFRESH" content="0; URL=/new">'
    html = app(text, head=meta)
    assert judge.judge(page(html), text, html, shape, T).kind == "shell"
    inert = app(f"<template>{meta}</template>{text}")
    assert judge.judge(page(inert), text, inert, shape, T).kind != "shell"


@pytest.mark.parametrize("content", ["0", "60;url=/new", "0;url=", "0;bogus"])
def test_only_immediate_redirects_are_shells(content: str) -> None:
    html = script_app_page("n6").replace("0;url=/new", content)
    assert judge.judge(page(html), "Redirecting...", html, "http", T).kind == "thin"


@pytest.mark.parametrize(
    ("html", "label"),
    [
        (
            app(
                f'<p>{TEXT}</p><section id="app"><div class="spinner"><i></i></div></section>' + JS
            ),
            "#app",
        ),
        (app(f"<p>{TEXT}</p><app-root><!-- a --></app-root>" + JS), "<app-root>"),
        (app(f'<p>{TEXT}</p><div id="__next"></div>' + JS), "#__next"),
        (app(f'<p>{TEXT}</p><main id="root">' + JS), "#root"),  # never closed
        # Script text inside a mount is not text it shows.
        (app(f'<p>{TEXT}</p><div id="root"><script>var a = "{TEXT}";</script></div>'), "#root"),
    ],
)
def test_mount_labels(html, label):
    assert judge.script_app(html) == f"script app (empty mount {label}, 60 chars shown in <body>)"


@pytest.mark.parametrize(
    "html",
    [
        app(f'<p>{TEXT}</p><div id="approve"></div>' + JS),  # not a token
        app(f'<p>{TEXT}</p><span id="root"></span>' + JS),  # not a container tag
        app(f'<p>{TEXT}</p><img id="app-logo" src="/l.png">' + JS),  # void, never closes
        app(f'<div id="root"><div><div></div><p>{TEXT}</p></div></div>' + JS),  # nested text
        app(f'<div id="root"><script>var a = 1;</script><p>{TEXT}</p></div>' + JS),
    ],
)
def test_not_empty_mounts(html):
    assert judge.script_app(html) is None


@pytest.mark.parametrize(
    ("kind", "runs"),
    [
        ("", True),
        ("module", True),
        (" Module ", True),
        ("text/javascript", True),
        ("TEXT/JavaScript; charset=utf-8", True),
        ("application/ecmascript", True),
        ("text/html", False),  # knockout templates (J13)
        ("text/x-template", False),
        ("text/babel", False),
        ("application/json", False),
        ("Application/JSON", False),
        ("application/ld+json", False),
        ("importmap", False),
        ("speculationrules", False),
    ],
)
def test_only_scripts_a_browser_runs_count(kind, runs):
    attr = f' type="{kind}"' if kind else ""
    html = app(f"<p>{TEXT}</p><script{attr}>" + "x" * 1000 + "</script>")
    assert (judge.script_app(html) is not None) is runs


def test_a_text_html_template_is_not_code_j13():
    assert judge.script_app(script_app_page("j13")) is None


@pytest.mark.parametrize(
    "body",
    [
        f"<p>{TEXT}</p><template><div id=root></div></template>{JS}",
        f"<p>{TEXT}</p><div id=root></div><template>{JS}</template>",
        f"<p>{TEXT}</p><template><template>{CODE}</template>{CODE}</template>",
        f"<div id=root><template><div></div></template>{TEXT}</div>{JS}",
    ],
)
def test_inert_templates_neither_create_nor_close_mounts(body: str) -> None:
    assert judge.script_app(app(body)) is None


def test_template_content_does_not_fill_an_active_mount() -> None:
    html = app(f"<p>{TEXT}</p><div id=root><template><div>{TEXT}</div></template></div>{JS}")
    assert judge.script_app(html) == "script app (empty mount #root, 60 chars shown in <body>)"


def test_a_data_script_after_a_runnable_one_is_not_code_m18():
    html = app(
        f'<script src="/a.js"></script><p>{TEXT}</p>'
        '<script type="application/json">' + "x" * 1000 + "</script>"
    )
    assert judge.script_app(html) is None


SCRIPT_APP_TABLE = {
    "j1": None,
    "j2": "script app (12 chars shown in <body>, 2 scripts)",
    "j3": None,
    "j4": "script app (0 chars shown in <body>, 1 scripts)",
    "j5": None,
    "j6": None,
    "j7": None,
    "j8": None,
    "j9": "script app (22 chars shown in <body>, 1 scripts)",
    "j10": "script app (3100 chars of inline script, 136 chars shown in <body>)",
    "j11": None,
    "j12": None,
    "j13": None,
    "n1": "script app (empty mount #root, 311 chars shown in <body>)",
    "n2": "script app (empty mount #q-app, 123 chars shown in <body>)",
    "n3": "script app (empty mount #react-root, 123 chars shown in <body>)",
    "n4": "script app (empty mount <my-app>, 123 chars shown in <body>)",
    "n5": "script app (empty mount #root, 123 chars shown in <body>)",
    "n6": None,
    "n7": "script app (empty mount #root, 60 chars shown in <body>)",
    "n8": "script app (empty mount #ROOT, 60 chars shown in <body>)",
    # Complete short pages with empty elements that are not app mounts (R2).
    "f1": None,
    "f2": None,
    "g1": None,
    "g2": None,
    "g3": None,
    "g4": "script app (empty mount #root, 809 chars shown in <body>)",
}


def test_every_script_app_fixture_has_a_verdict():
    assert {f.stem for f in SCRIPT_APP_PAGES.glob("*.html")} == set(SCRIPT_APP_TABLE)


@pytest.mark.parametrize("key", sorted(SCRIPT_APP_TABLE))
def test_script_app_fixture_table(key):
    assert judge.script_app(script_app_page(key)) == SCRIPT_APP_TABLE[key]


PROSE = "Visitors can collect a printed map at the front desk on weekdays."


@pytest.mark.parametrize("key", ["j3", "j8"])
def test_readable_page_with_large_inline_script(key: str) -> None:
    html = script_app_page(key)
    verdict = judge.judge(page(html), "short text", html, "http", T)
    assert verdict.kind == "thin" and verdict.inline_only
    assert judge.judge(page(html), "", html, "http", T).kind == "shell"
    assert judge.judge(page(html), "Loading...\nPlease wait", html, "http", T).kind == "shell"


@pytest.mark.parametrize(
    "widget",
    [
        "<ion-icon></ion-icon>",
        "<lite-youtube></lite-youtube>",
        "<cart-notification></cart-notification>",
        "<div id=app-banner></div>",
        "<section id=download-app><a href=/x><img src=/icon></a></section>",
        "<turbo-frame></turbo-frame>",
    ],
)
def test_empty_widget_beside_readable_paragraph(widget: str) -> None:
    html = app(f"<p>{PROSE}</p>{widget}" + JS)
    assert judge.script_app(html) is None
    assert judge.judge(page(html), PROSE, html, "http", T).kind == "thin"


@pytest.mark.parametrize(
    ("body", "shell"),
    [
        (f"<article><p>{PROSE.replace('printed', '<em>printed</em>')}</p></article>", False),
        (f"<div id=root><p>{PROSE}</p></div>", False),
        (f"<p>{PROSE}</p><div id=root></div>", True),
        (f"<footer><p>{PROSE}</p></footer><shop-app></shop-app>", True),
        (f"<nav><p>{PROSE}</p></nav>", True),
        (f"<p hidden>{PROSE}</p>", True),
        (f"<p>{PROSE}</p><button>Continue</button>", True),
        (f"<template><p>{PROSE}</p></template><div>{PROSE}</div>", True),
    ],
)
def test_only_readable_paragraphs_outweigh_inline_code(body: str, shell: bool) -> None:
    html = app(body, head=CODE)
    assert (judge.script_app(html) is not None) is shell
    assert judge.judge(page(html), PROSE, html, "http", T).kind == ("shell" if shell else "thin")


@pytest.mark.parametrize(
    ("html", "shell"),
    [
        # Weak mounts count only as direct children of <body>.
        (app(f"<p>{TEXT}</p><my-app></my-app>" + JS), True),
        (app(f"<main><p>{TEXT}</p><my-app></my-app></main>" + JS), False),
        (app(f'<p>{TEXT}</p><div id="q-app"></div>' + JS), True),
        (app(f'<p>{TEXT}</p><div id="Q-APP"></div>' + JS), True),
        (app(f'<div id="q-app">{TEXT}</div><div id="root"></div>' + JS), True),
        (app(f'<div id="q-app"><div id="root"></div>{TEXT}</div>' + JS), True),
        (app(f'<div id="root">{TEXT}</div><site-footer></site-footer>' + JS), False),
        (app(f'<main><p>{TEXT}</p><div id="q-app"></div></main>' + JS), False),
        # Void elements do not open a level: the mount after them is still a body child.
        (app(f'<p>{TEXT}</p><br><img src="/a.png"><hr/><my-app></my-app>' + JS), True),
        # Strong mounts count anywhere.
        (app(f'<main><p>{TEXT}</p><div id="root"></div></main>' + JS), True),
        (app(f"<main><p>{TEXT}</p><app-root></app-root></main>" + JS), True),
        # Portals are never mounts, strong-looking or weak.
        (app(f'<p>{TEXT}</p><div id="modal-root"></div>' + JS), False),
        (app(f'<p>{TEXT}</p><div id="app-overlay"></div>' + JS), False),
        # A weak mount counts only under the body cap; a strong one above it too.
        (app(f"<p>{'w' * 200}</p><my-app></my-app>" + JS), False),
        (app(f"<p>{'w' * 199}</p><my-app></my-app>" + JS), True),
        (app(f'<p>{"w" * 200}</p><div id="app"></div>' + JS), True),
        # A mount that shows text means the app rendered: an empty one beside it is not
        # a shell.
        (app(f'<div id="__next"><p>{TEXT}</p></div><div id="root"></div>' + JS), False),
        (app(f"<my-app><p>{TEXT}</p></my-app><your-app></your-app>" + JS), False),
        # A self-closing <div/> mount is empty and closed.
        (app(f'<p>{TEXT}</p><div id="root"/>' + JS), True),
    ],
)
def test_strong_and_weak_mounts(html: str, shell: bool) -> None:
    assert (judge.script_app(html) is not None) is shell, judge.script_app(html)


def test_distinct_unclosed_widgets_are_bounded() -> None:
    parser = judge._AppPage()
    # Malformed markup repeatedly starts a new body before closing the last widget.
    parser.feed("".join(f"<body><x-{i}>" for i in range(2 * judge.MAX_OPEN_MOUNTS)))
    assert len(parser.weak_open) == judge.MAX_OPEN_MOUNTS


@pytest.mark.parametrize(
    ("html", "label"),
    [
        (app(f'<p>{TEXT}</p><div id="__NEXT"></div>' + JS), "#__NEXT"),  # any case
        (app(f'<p>{TEXT}</p><div id=" __nuxt "></div>' + JS), "#__nuxt"),  # stripped
        (app(f'<p>{TEXT}</p><article id="root"></article>' + JS), "#root"),
        (app(f'<p>{TEXT}</p><div id="svelte"></div>' + JS), "#svelte"),
        (app(f'<p>{TEXT}</p><div id="__nuxt"></div>' + JS), "#__nuxt"),
        (app(f'<p>{TEXT}</p><div id="___gatsby"></div>' + JS), "#___gatsby"),
        # Two empty mounts: the reason names the first.
        (app(f'<p>{TEXT}</p><div id="root"></div><div id="app"></div>' + JS), "#root"),
    ],
)
def test_every_strong_mount_id_r4(html: str, label: str) -> None:
    assert judge.script_app(html) == f"script app (empty mount {label}, 60 chars shown in <body>)"
