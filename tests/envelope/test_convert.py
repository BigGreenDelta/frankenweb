"""The core's HTML to Markdown glue: title, nested <pre>, base URL, link-loss fallback."""

import asyncio
from pathlib import Path

import pytest

from frankenweb.engines.base import Converter as ConverterRole
from frankenweb.engines.base import EngineContext, Health, roles_of
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope import convert

MAIN = MainContent(EngineContext("trafilatura", "2.4.0"))
CONV = Converter(EngineContext("html-to-markdown", "4.0.3"))
URL = "https://x.test/docs/page.html"
OVERVIEW_FIXTURES = Path(__file__).parents[1] / "fixtures" / "overview"


class Passthrough:
    """Main content that selects the whole page: the converter sees what the test wrote."""

    id, version = "pass", "1"

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> Health:
        return Health(True)

    def select(self, html: str, url: str) -> str:
        return html


class Recording:
    """A converter that records what it was handed."""

    id, version = "rec", "1"

    def __init__(self, page_md: str = "whole page") -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.page_md = page_md

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> Health:
        return Health(True)

    def convert(self, html: str, base_url: str) -> str:
        self.calls.append(("convert", html, base_url))
        return "converted [a](rel.html) [b](#frag)"

    def convert_page(self, html: str, base_url: str) -> str:
        self.calls.append(("page", html, base_url))
        return self.page_md


def test_the_engine_plays_the_converter_role_only():
    assert isinstance(CONV, ConverterRole) and roles_of(CONV) == ["converter"]
    assert asyncio.run(CONV.health()).ok
    asyncio.run(CONV.start())
    asyncio.run(CONV.stop())


def test_the_engine_converts_with_atx_headings_no_images_and_b2_links():
    md = CONV.convert(
        '<h2>T</h2><p><img src="i.png" alt="pic"><a href="#s">s</a> <a href="../up.html">u</a></p>',
        URL,
    )
    assert md.startswith("## T")
    assert "i.png" not in md
    assert "(https://x.test/docs/page.html#s)" in md
    assert "(https://x.test/up.html)" in md


def test_the_engine_page_pass_is_the_aggressive_preset():
    """convert_page drops asides and footers; convert (standard preset) keeps them."""
    html = (
        "<html><body><aside>Aside text here</aside><footer>Footer text here</footer>"
        "<main><p>Body text of the page.</p></main></body></html>"
    )
    assert CONV.convert_page(html, URL) == "Body text of the page.\n"
    md = CONV.convert(html, URL)
    assert "Aside text here" in md and "Footer text here" in md and "Body text" in md


@pytest.mark.parametrize(
    ("listing", "mileage", "warranty"),
    [("202611107798042", "71,000 miles", None), ("202612098598614", "97,500 miles", "3 months")],
)
def test_overview_keeps_button_values(listing: str, mileage: str, warranty: str | None) -> None:
    html = (OVERVIEW_FIXTURES / f"autotrader-{listing}.html").read_text()
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert f"Mileage\n\n{mileage}" in md
    assert "Emission class\n\nEuro 6" in md
    if warranty:
        assert f"Warranty\n\n{warranty}" in md
    assert "View all spec and features" in md


@pytest.mark.parametrize("label", ["Show more", "Copy link", "Accept all"])
def test_unmarked_buttons_after_prose_keep_their_labels(label: str) -> None:
    prose = "This model is covered by the standard manufacturer warranty."
    html = f"<main><p>{prose}</p><p><button>{label}</button></p></main>"
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert prose in md
    assert label in md


def test_long_article_keeps_text_rows_with_empty_icons() -> None:
    prose = "We tested each pair of shoes on the same trail in wet and dry weather. " * 12
    html = f"""
    <html><body><article>
      <nav><div><div>Menu</div><div>Shop</div><div></div></div></nav>
      <div role="banner"><div>Join now</div><div>Save today</div><div></div></div>
      <div><span hidden>Old result</span><span>Archived</span><div></div></div>
      <h1>Trail shoes</h1><p>{prose}</p>
      <div><div><span>8.6</span></div><div>Comfort</div><div><div></div></div></div>
      <div><span>Weight<div></div></span><span>855 g</span></div>
      <p>The soles gripped well.</p>
    </article></body></html>
    """
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert "8.6 Comfort Weight 855 g The soles gripped well." in " ".join(md.split())
    assert "Menu" not in md and "Join now" not in md and "Old result" not in md


_PROSE = "We test every shoe on the same trail and we buy all of them ourselves. "
_INTRO = f"<article><h1>Trail shoes</h1><p>{_PROSE * 13}</p>"


@pytest.mark.parametrize(
    "heading",
    [
        '<h2>Wet trails</h2><a href="#wet"><svg></svg></a>',
        '<a href="#wet"></a><h2>Wet trails</h2>',
        '<h2>Wet trails<a href="#wet"></a></h2>',
    ],
)
def test_empty_permalinks_do_not_hide_headings(heading: str) -> None:
    html = f"""{_INTRO}<div>{heading}</div>
    <p>Read the <a href="#dry">dry trail guide</a>.</p></article>"""
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert "## Wet trails\n\nRead the [dry trail guide](https://x.test/docs/page.html#dry)" in md
    assert "#wet" not in md


def test_linked_headings_survive_empty_permalinks() -> None:
    html = f"""<html><head><title>Trail shoes</title></head><body>{_INTRO}
    <div><h2><a href="https://e.com/x">Alpha</a></h2><a href="#a"><svg></svg></a></div>
    <p>Alpha text follows here for the reader.</p></article></body></html>"""
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert "## [Alpha](https://e.com/x)\n\nAlpha text follows here for the reader." in md


def test_inline_code_stays_in_sentences_and_preformatted_code_stays_fenced() -> None:
    html = f"""
    {_INTRO}
      <ul><li>Replace <code>one</code>, <code>two</code> and <code>three</code>.</li></ul>
      <p>Run <a href="/help"><code>help</code></a> to check <code>x &lt; y</code>.</p>
      <pre><code>one
two</code></pre>
    </article>
    """
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert "- Replace `one`, `two` and `three`." in md
    assert "Run [`help`](https://x.test/help) to check `x < y`." in md
    assert md.count("```") == 2
    assert md.split("```")[1].strip() == "one\ntwo"


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ("<code>line one\n  line two\nline three</code>", "line one\n  line two\nline three"),
        ("<ul><li>Do:<code>a = 1\nb = 2</code></li></ul>", "a = 1\n  b = 2"),
        ("<code>one<br>two<br>three</code>", "one\ntwo\nthree"),
        ("<code><pre>one\n  two\n</pre></code>", "one\n"),
    ],
)
def test_multiline_code_stays_fenced(markup: str, expected: str) -> None:
    md = convert.html_to_markdown(f"{_INTRO}{markup}</article>", URL, MAIN, CONV).markdown
    assert md.count("```") == 2
    assert expected in md.split("```")[1]


@pytest.mark.parametrize("wrapper", ["div", "h3"])
def test_list_items_keep_linked_paragraphs_with_their_dates(wrapper: str) -> None:
    items = "".join(
        f'<li><div><{wrapper}><a href="/path{i}"><span><p>Trail {i} reopens</p></span></a>'
        f"</{wrapper}></div>"
        f"<ul><li><div>Posted</div><div><span>{i} June</span></div></li></ul></li>"
        for i in range(1, 4)
    )
    html = f"""{_INTRO}<div hidden><ul>{items}</ul></div><ul>{items}</ul>
    <nav><ul>{items.replace("Trail", "Menu")}</ul></nav></article>"""
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    for i in range(1, 4):
        assert f"[Trail {i} reopens](https://x.test/path{i}) * Posted {i} June" in " ".join(
            md.split()
        )
    assert md.count("Posted") == 3
    assert "Menu" not in md


def test_link_density_cannot_cost_the_rest_of_a_list_item() -> None:
    html = f"""{_INTRO}<ul><li>
    <div><a href="/story"><p>A long headline about a trail in the hills</p></a></div>
    <time>4 June</time></li></ul></article>"""
    assert "4 June" in convert.html_to_markdown(html, URL, MAIN, CONV).markdown


def test_dates_do_not_replace_headlines() -> None:
    cards = "".join(
        f'<div><h3><a href="/s{i}">A fairly long headline about shoes and trails, story {i}</a>'
        "</h3><time>31 December 2026</time></div>"
        for i in range(12)
    )
    html = f"<html><body><div><h1>Trail shoes</h1>{cards}</div></body></html>"
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert md.count("headline") == md.count("31 December 2026") == 12


def test_captions_do_not_replace_the_article_body() -> None:
    body = "".join(
        f"<div>Body sentence {i} tells the reader a new fact about the trail and the shoes "
        f"we wore on it.</div><figure><img src='a{i}.jpg'><figcaption>A long caption about "
        f"the shoe on the wet trail in the early morning light number {i}.</figcaption></figure>"
        for i in range(60)
    )
    html = f"<html><body><article><h1>Trail shoes</h1>{body}</article></body></html>"
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert md.count("Body sentence") == 60


def test_rejecting_captions_keeps_spaces_in_specification_rows() -> None:
    rows = (
        '<div class="specs"><div><span>Weight</span><span>280 g</span></div>'
        "<div><span>Drop</span><span>8 mm</span></div>"
        "<div><span>Stack height</span><span>34 mm</span></div></div>"
    )
    body = "".join(
        f"<div>Body sentence {i} tells the reader a new fact about the trail and the shoes "
        f"we wore on it.</div><figure><img src='a{i}.jpg'><figcaption>A long caption about "
        f"the shoe on the wet trail in the early morning light number {i}.</figcaption></figure>"
        for i in range(5)
    )
    html = f"<html><body><article><h1>Trail shoes</h1>{rows}{body}</article></body></html>"
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert "Weight 280 g" in md
    assert "Drop 8 mm" in md
    assert "Stack height 34 mm" in md
    assert md.count("Body sentence") == 5


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ("<div><span>Updated</span><time>4 May 2026</time></div>", "Updated 4 May 2026"),
        ("<div>Last updated <time>4 May 2026</time></div>", "Last updated 4 May 2026"),
        (
            '<div class="card"><div><a href="/o">Other story</a></div>'
            "<div><time>1 Jan 2020</time></div></div>",
            "[Other story](https://x.test/o)\n\n1 Jan 2020",
        ),
        (
            "<ul><li>Bring shoes by <time>9:00</time>, please.</li></ul>",
            "Bring shoes by 9:00, please.",
        ),
    ],
)
def test_dates_stay_with_their_labels_and_sentences(markup: str, expected: str) -> None:
    html = f"<article><h1>Trail shoes</h1>{markup}<p>{_PROSE * 13}</p></article>"
    assert expected in convert.html_to_markdown(html, URL, MAIN, CONV).markdown


@pytest.mark.parametrize("tag", ["div", "span", "small", "cite", "li"])
def test_picture_credit_is_separate_from_the_caption(tag: str) -> None:
    caption = f"<{tag}>The trail at dawn</{tag}><{tag}>Getty Images</{tag}>"
    if tag == "li":
        caption = f"<ul>{caption}</ul>"
    html = f"{_INTRO}<figure><img><figcaption>{caption}</figcaption></figure></article>"
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert "The trail at dawn Getty Images" in " ".join(
        md.replace("*", "").replace("- ", "").split()
    )


def test_article_keeps_dates_and_picture_captions_in_order() -> None:
    html = f"""
    <article><h1>Trail shoes</h1>
      <figure><img src="trail.jpg">
        <figcaption><div><p>The trail at dawn.</p></div></figcaption>
      </figure>
      <ul><li><div>Published</div>
        <div><span><time datetime="2025-04-01">1 April 2025</time></span></div>
      </li></ul>
      <p>{_PROSE * 13}</p>
      <figure><img src="shoe.jpg"><figcaption>Wet shoes after the run.</figcaption></figure>
      <p>We returned on <time>Friday</time> for another run.</p>
      <figure hidden><figcaption>Hidden caption</figcaption></figure>
      <time aria-hidden="true">Hidden date</time>
    </article>
    """
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    parts = [
        "The trail at dawn.",
        "Published",
        "1 April 2025",
        _PROSE,
        "Wet shoes after the run.",
        "We returned on Friday for another run.",
    ]
    positions = [md.index(part) for part in parts]
    assert positions == sorted(positions)
    assert "Hidden" not in md


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "<article><h1>Trail shoes</h1>"
            + "<div><div>8.6</div><div>Comfort on long trail days</div><div></div></div>" * 9
            + f"</article><section><h2>Full test</h2><p>{_PROSE * 4}</p>"
            + f"<div>Sold in sizes 36 to 48</div><p>{_PROSE * 9}</p></section>",
            "Sold in sizes 36 to 48",
        ),
        (
            f"{_INTRO}<table><tr><th>Shoe</th><th>Score</th></tr><tr><td>Trail</td>"
            "<td><div><div>8.6</div><div>Comfort</div><i></i></div></td></tr></table></article>",
            "| Trail | 8.6 Comfort |",
        ),
        (
            f'{_INTRO}<ul><li><div><a href="/v15"></a><div>Dyson V15</div>'
            "<div>649.99</div><i></i></div></li><li>x</li></ul></article>",
            "- x",
        ),
        (
            f"{_INTRO}<div><span>Price</span><span><b>£209.00</b></span></div></article>",
            "Price **£209.00**",
        ),
        (f"{_INTRO}<div><div>Weight</div><div>855 g</div></div></article>", "Weight\n\n855 g"),
    ],
    ids=["split-article", "table", "list", "price", "spec"],
)
def test_text_rows_preserve_the_rest_of_the_page(body: str, expected: str) -> None:
    md = convert.html_to_markdown(f"<html><body>{body}</body></html>", URL, MAIN, CONV).markdown
    assert md.count(_PROSE.strip()) == 13
    assert expected in md


def test_definition_values_keep_button_text_and_anchor_targets() -> None:
    html = """
    <main><h2>Specifications</h2>
    <dl>
      <dt>Warranty</dt><dd><button type="button"><span>3 years</span></button></dd>
      <dt>Manual</dt><dd><a href="../manual">Download manual</a></dd>
      <dt>Private</dt><dd hidden><button>Hidden value</button></dd>
    </dl>
    <form><p>Account</p><p><button type="submit">Submit form</button></p></form>
    <p>This model is covered by the standard manufacturer warranty. The full rules
    and eligibility requirements are in the manual supplied with the product.</p>
    </main>
    """
    md = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert "3 years" in md
    assert "[Download manual](https://x.test/manual)" in md
    assert "Hidden value" not in md
    assert "Submit form" not in md


@pytest.mark.parametrize(
    ("html", "want"),
    [
        ("<title>A &amp; B</title>", "A & B"),
        ("<TITLE lang=en>\n  Two\n lines </TITLE>", "Two lines"),
        ("<html><body>none</body></html>", ""),
    ],
)
def test_page_title(html, want):
    assert convert.page_title(html) == want


def test_base_url_follows_base_href():
    assert convert.base_url("<p>x</p>", URL) == URL
    assert convert.base_url('<base href="/root/">', URL) == "https://x.test/root/"
    assert convert.base_url("<base href='https://cdn.test/a/'>", URL) == "https://cdn.test/a/"
    assert convert.base_url('<base href="/a?x=1&amp;y=2">', URL) == "https://x.test/a?x=1&y=2"


@pytest.mark.parametrize(
    ("html", "want"),
    [
        ("<pre><pre>a</pre></pre>", "<pre>a</pre>"),
        ('<pre class="x"><pre lang="py">a\nb</pre></pre>', '<pre class="x">a\nb</pre>'),
        ("<pre><pre><pre>a</pre></pre></pre>", "<pre>a</pre>"),
        ("<pre>a</pre><pre>b</pre>", "<pre>a</pre><pre>b</pre>"),
        ("<p>&lt;pre&gt;</p><PRE><Pre>a</pre></PRE>", "<p>&lt;pre&gt;</p><PRE>a</PRE>"),
        ("</pre><pre>a</pre>", "</pre><pre>a</pre>"),
        ("<preview>x</preview>", "<preview>x</preview>"),
    ],
)
def test_flatten_pre(html, want):
    assert convert.flatten_pre(html) == want


def test_nested_pre_is_fenced_once():
    md = convert.html_to_markdown("<pre><pre>x = 1</pre></pre>", URL, Passthrough(), CONV).markdown
    assert md.count("```") == 2 or md.count("    x = 1") == 1, md
    assert "```\n```" not in md


def _listing(n: int, kept_text: bool = True) -> str:
    items = "".join(
        f'<tr><td><a href="item?id={i}">Story number {i} with a long title</a></td></tr>'
        for i in range(n)
    )
    return f"<html><body><table>{items}</table></body></html>"


def test_links_lost_counts_text_kept_without_its_target():
    html = _listing(3)
    lost = "Story number 0 with a long title. Story number 1 with a long title."
    assert convert.links_lost(html, lost, URL) == (2, 2)
    kept = "[Story number 0 with a long title](https://x.test/docs/item?id=0)"
    assert convert.links_lost(html, kept, URL) == (0, 1)
    assert convert.links_lost(html, "nothing", URL) == (0, 0)


def test_links_lost_ignores_short_anchors_fragments_and_scripts():
    html = (
        '<a href="/a">short</a><a href="#x">A fragment link here</a>'
        '<a href="javascript:void(0)">A script link here too</a><a>No href at all here</a>'
        '<a href="/ok">Exactly twelve</a>'
    )
    md = "short A fragment link here A script link here too No href at all here Exactly twelve"
    assert convert.links_lost(html, md, URL) == (1, 1)
    assert len("Exactly twelve") >= convert.ANCHOR_MIN_CHARS > len("short")


@pytest.mark.parametrize(
    ("lost", "kept", "fallback"),
    [(20, 40, True), (19, 19, False), (20, 41, False), (84, 84, True), (43, 267, False)],
)
def test_lost_too_many_boundaries(lost, kept, fallback):
    assert convert.lost_too_many(lost, kept) is fallback


class TextOnly(Recording):
    """Keeps every story title and drops every link, as trafilatura does on hn-front."""

    def convert(self, html: str, base_url: str) -> str:
        self.calls.append(("convert", html, base_url))
        return " ".join(f"Story number {i} with a long title" for i in range(25))


def test_a_listing_page_that_lost_its_links_takes_the_whole_page_pass():
    html = _listing(25)
    text_only = TextOnly()
    got = convert.html_to_markdown(html, URL, Passthrough(), text_only)
    assert got.whole_page and got.markdown == "whole page"
    assert [c[0] for c in text_only.calls] == ["convert", "page"]
    assert text_only.calls[1] == ("page", html, URL)


def test_a_page_that_kept_its_links_keeps_the_selection():
    rec = Recording()
    got = convert.html_to_markdown(_listing(25), URL, Passthrough(), rec)
    assert not got.whole_page and [c[0] for c in rec.calls] == ["convert"]


def test_the_converter_gets_the_flattened_selection_and_the_base():
    rec = Recording()
    html = '<html><head><base href="/b/"><title>T</title></head><pre><pre>x</pre></pre></html>'
    got = convert.html_to_markdown(html, URL, Passthrough(), rec)
    kind, seen, base = rec.calls[0]
    assert kind == "convert" and "<pre><pre>" not in seen and base == "https://x.test/b/"
    assert got.title == "T"
    # B2 safety net: links the converter left relative are resolved against the base.
    assert got.markdown == "converted [a](https://x.test/b/rel.html) [b](https://x.test/b/#frag)"


def test_without_a_converter_the_selection_stays_html():
    got = convert.html_to_markdown("<title>T</title><p>x</p>", URL, Passthrough(), None)
    assert got.markdown == "<title>T</title><p>x</p>" and got.title == "T"
    assert not got.whole_page


def test_without_main_content_the_whole_page_pass_runs():
    rec = Recording("[r](rel)")
    got = convert.html_to_markdown("<p>x</p>", URL, None, rec)
    assert got.whole_page and got.markdown == "[r](https://x.test/docs/rel)"
    assert convert.html_to_markdown("<p>x</p>", URL, None, None).markdown == "<p>x</p>"


def test_real_engines_end_to_end():
    html = (
        "<html><head><title>Guide</title></head><body><nav>menu</nav><article>"
        + "".join(f"<h2>Part {i}</h2><p>{'word ' * 60}</p>" for i in range(5))
        + '<p>See <a href="#part-2">part two</a>.</p></article></body></html>'
    )
    got = convert.html_to_markdown(html, URL, MAIN, CONV)
    assert got.title == "Guide" and "## Part 3" in got.markdown and not got.whole_page
    assert f"({URL}#part-2)" in got.markdown


@pytest.mark.parametrize(
    ("prolog", "rail_class"),
    [('<?xml version="1.0" encoding="utf-8"?>', "sidebar"), ("", "block related")],
    ids=["xml-prolog", "related-products"],
)
def test_product_page_keeps_main_content(prolog: str, rail_class: str) -> None:
    product = (
        '<html><head><title>Desk lamp</title></head><body><main id="maincontent">'
        '<div class="product-info-main"><h1>Desk lamp</h1>'
        '<p class="price-box">£49.00</p>'
        "<p>A compact desk lamp with an adjustable arm.</p></div></main>"
    )
    rail = f"""
        <aside class="{rail_class}">
          <div class="block-title"><strong>Related Products</strong></div>
          <div class="block-content">
            <ol class="products list items product-items">
              <li class="item product product-item">
                <a class="product-item-link" href="/lamp-shade">Lamp shade</a>
                <div class="price-box">£12.00</div>
                <div class="stock">In stock</div>
              </li>
            </ol>
          </div>
        </aside>
    """
    end = "</body></html>"
    expected = convert.html_to_markdown(prolog + product + end, URL, MAIN, CONV)
    assert "£49.00" in expected.markdown
    assert convert.html_to_markdown(prolog + product + rail + end, URL, MAIN, CONV) == expected


@pytest.mark.parametrize(
    "rail",
    [
        """
        <product-recommendations>
          <h2>You may also like</h2>
          <ul id="product-grid"><li class="grid__item">
            <h3 class="card__heading"><a href="/products/lamp-shade">Lamp shade</a></h3>
            <div class="price">£12.00</div>
          </li></ul>
        </product-recommendations>
        """,
        *[
            f"""
            <section class="{rail_class} products">
              <h2>Related products</h2>
              <ul class="products"><li class="product">
                <a href="/product/lamp-shade/">
                  <h2 class="woocommerce-loop-product__title">Lamp shade</h2>
                  <span class="price">£12.00</span>
                  <span class="stock">In stock</span>
                </a>
              </li></ul>
            </section>
            """
            for rail_class in ("related", "upsells", "cross-sells")
        ],
    ],
    ids=["shopify-recommendations", "woo-related", "woo-upsells", "woo-cross-sells"],
)
def test_storefront_product_page_keeps_main_content(rail: str) -> None:
    product = (
        "<html><head><title>Desk lamp</title></head><body><main>"
        "<h1>Desk lamp</h1><p>£49.00</p>"
        "<p>A compact desk lamp with an adjustable arm.</p></main>"
    )
    end = "</body></html>"
    expected = convert.html_to_markdown(product + end, URL, MAIN, CONV)
    assert "£49.00" in expected.markdown
    assert convert.html_to_markdown(product + rail + end, URL, MAIN, CONV) == expected


def test_storefront_recovers_the_price_when_only_the_product_link_survives() -> None:
    class CollectionIntro(Passthrough):
        def select(self, html: str, url: str) -> str:
            return '<p>Try our <a href="/products/lamp">Desk lamp</a>.</p>'

    html = """
        <ul id="product-grid"><li class="grid__item">
          <h3 class="card__heading"><a href="/products/lamp">Desk lamp</a></h3>
          <div class="price">
            <div class="price__regular">£49.00</div>
            <div class="price__sale">£39.00</div>
          </div>
        </li></ul>
    """
    got = convert.html_to_markdown(html, URL, CollectionIntro(), CONV)
    assert "- [Desk lamp](https://x.test/products/lamp)\n\n  £49.00" in got.markdown
    assert "£39.00" not in got.markdown


@pytest.mark.parametrize(
    "grid",
    [
        """
        <ul id="product-grid"><li class="grid__item">
          <h3 class="card__heading"><a href="/products/lamp">Desk lamp</a></h3>
          <div class="price price--on-sale">
            <div class="price__regular">£80.00 GBP</div>
            <div class="price__sale">
              <span class="visually-hidden">Regular price</span><s>£80.00 GBP</s>
              <span class="visually-hidden">Sale price</span>
              <span class="price-item--sale">£60.00 GBP</span>
            </div>
          </div>
        </li></ul>
        """,
        """
        <product-list class="product-list"><product-item class="product-item">
          <a class="product-item-meta__title" href="/products/lamp">Desk lamp</a>
          <span class="price price--compare"><span class="visually-hidden">Regular price</span>
            £80.00 GBP</span>
          <span class="price"><span class="visually-hidden">Sale price</span>£60.00 GBP</span>
        </product-item></product-list>
        """,
        """
        <ul class="products"><li class="product">
          <a href="/products/lamp"><h2 class="woocommerce-loop-product__title">Desk lamp</h2></a>
          <span class="price">
            <del aria-hidden="true">£80.00 GBP</del>
            <span class="screen-reader-text">Original price was: £80.00 GBP.</span>
            <ins aria-hidden="true">£60.00 GBP</ins>
            <span class="screen-reader-text">Current price is: £60.00 GBP.</span>
          </span>
        </li></ul>
        """,
    ],
    ids=["dawn", "focal", "woocommerce"],
)
def test_storefront_recovers_sale_price_and_labels_previous_price(grid: str) -> None:
    class CollectionIntro(Passthrough):
        def select(self, html: str, url: str) -> str:
            return "<h1>Lighting</h1><p>Find a lamp for your desk.</p>"

    got = convert.html_to_markdown(grid, URL, CollectionIntro(), CONV)
    assert "[Desk lamp](https://x.test/products/lamp)\n\n  £60.00 GBP\n\n  was £80.00 GBP" in (
        got.markdown
    )


def test_storefront_does_not_duplicate_a_sale_card_with_both_prices() -> None:
    class SelectedCard(Passthrough):
        def select(self, html: str, url: str) -> str:
            return """
                <p><a href="/products/lamp">Desk lamp</a></p>
                <p>Regular price <s>£80.00 GBP</s> Sale price £60.00 GBP</p>
            """

    html = """
        <ul id="product-grid"><li class="grid__item">
          <h3 class="card__heading"><a href="/products/lamp">Desk lamp</a></h3>
          <div class="price price--on-sale"><div class="price__sale">
            <s>£80.00 GBP</s><span class="price-item--sale">£60.00 GBP</span>
          </div></div>
        </li></ul>
    """
    got = convert.html_to_markdown(html, URL, SelectedCard(), CONV)
    assert "Regular price ~~£80.00 GBP~~ Sale price £60.00 GBP" in got.markdown
    assert got.markdown.count("https://x.test/products/lamp") == 1


def test_focal_product_page_does_not_recover_other_product_cards() -> None:
    product = """
        <html><head><title>Desk lamp</title></head><body><main>
        <div class="product-meta">
          <h1 class="product-meta__title">Desk lamp</h1>
          <p>A compact desk lamp with an adjustable arm.</p>
          <p>The lamp gives an even light for reading and working at your desk.</p>
        </div>
    """
    card = """
        <product-list class="product-list"><div class="product-list__inner">
          <product-item class="product-item">
            <a class="product-item-meta__title" href="/products/shade">Lamp shade</a>
            <span class="price">£12.00</span>
          </product-item>
        </div></product-list>
    """
    end = "</main></body></html>"
    html = (
        product
        + f"<aside>{card}</aside><recently-viewed-products>{card}</recently-viewed-products>"
        + end
    )
    got = convert.html_to_markdown(html, URL, MAIN, CONV)
    assert "adjustable arm" in got.markdown
    assert got.markdown == CONV.convert(MAIN.select(html, URL), URL)


def test_woocommerce_post_does_not_recover_embedded_products() -> None:
    html = """
        <html><body class="single-post"><main><article>
          <h1>Lighting guide</h1><p>Some desks benefit from focused lighting.</p>
          <div class="woocommerce"><ul class="products"><li class="product">
            <a href="/product/lamp/"><h2 class="woocommerce-loop-product__title">Desk lamp</h2>
            <span class="price">£49.00</span></a>
          </li></ul></div>
        </article></main></body></html>
    """
    assert convert.html_to_markdown(html, URL, MAIN, CONV).markdown == CONV.convert(
        MAIN.select(html, URL), URL
    )


def test_anchors_scan_quotes_tags_entities_and_cap():
    html = (
        "<a href=\"/d\">double</a><A HREF='/s'>single</A><a class=x href=/u>unquoted</a>"
        '<a href="/e?a=1&amp;b=2">A &amp; <b>B</b></a><a name="n">none</a>'
    )
    assert convert.anchors(html) == [
        ("/d", "double"),
        ("/s", "single"),
        ("/u", "unquoted"),
        ("/e?a=1&b=2", "A & B"),
        ("", "none"),
    ]
    many = '<a href="/x">t</a>' * (convert.ANCHORS_MAX + 3)
    assert len(convert.anchors(many)) == convert.ANCHORS_MAX


@pytest.mark.parametrize(
    "raw",
    [
        "http://[",
        "java&#9;script:alert",
        "https://x.test:bad/",
        "DATA:text/html,x",
        "/embedded&#9;control",
    ],
)
def test_invalid_targets_and_real_base(raw):
    html = (
        f'<!--<base href="/fake/">--><script><base href="/fake/"></script>'
        f'<base data-href="/fake/" href = "{raw}">'
        f'<a href="{raw}">a long anchor label</a><img src="{raw}">'
        '<a href="ok">a good anchor label</a>'
    )
    assert convert.base_url(html, URL) == URL
    assert (
        convert.base_url(html.replace(f'href = "{raw}"', "href = /real/"), URL)
        == "https://x.test/real/"
    )
    recorder = Recording()
    convert.html_to_markdown(html, URL, Passthrough(), recorder)
    assert f'href = "{raw}"' not in recorder.calls[0][1]
    got = convert.html_to_markdown(html, URL, Passthrough(), CONV)
    assert convert.links_lost(html, "a long anchor label", URL) == (0, 0)
    (links,) = got.blocks
    assert links.type == "links" and [link.href for link in links.items] == [
        "https://x.test/docs/ok"
    ]


def test_oversized_base_and_link_warn_once():
    path = "x" * 20000
    html = f'<base href="/{path}/"><a href="{path}">label</a>'
    got = convert.html_to_markdown(html, URL, Passthrough(), CONV)
    assert not got.blocks and got.warnings == ("skipped oversized URL",)
    assert path not in got.markdown


def test_unclosed_metadata_scan():
    for count in (6000, 12000):
        assert not convert.page_title("<title>" * count)
        assert len(convert.anchors("<a>" * count)) == convert.ANCHORS_MAX


def test_route_page_uses_the_configured_converter_with_generic_blocks():
    from frankenweb import chains

    runner = chains.Runner(chains.http_only([]), {}, Passthrough(), converter=Recording())
    page = asyncio.run(
        runner.convert_page(
            '<title>Item</title><base href="/shop/"><a href="one">One</a>', URL, timeout_s=10
        )
    )
    assert page.title == "Item" and page.markdown.startswith(
        "converted [a](https://x.test/shop/rel.html)"
    )
    (links,) = page.blocks
    assert links.type == "links" and links.items[0].href == "https://x.test/shop/one"


def test_widget_cards_keep_names_and_prices_without_their_frame_data() -> None:
    data = '<noframes data-state>{"widgets":{"label":"<b>internal</b>"}}</noframes>'
    cards = "".join(
        f'<div><a href="/{i}"><span>Lamp {i}</span></a>{data}'
        f'<a href="/{i}"><span>{i}5 RUB</span></a></div>'
        for i in range(1, 4)
    )
    html = f"<main><h1>Lamps</h1>{cards}<p>Delivery included.</p></main>"
    got = convert.html_to_markdown(html, URL, MAIN, CONV)
    assert "widgets" not in got.markdown and "internal" not in got.markdown
    assert "Delivery included." in got.markdown
    text = got.markdown
    for i in range(1, 4):
        link = f"(https://x.test/{i})"
        name, price = f"[Lamp {i}]{link}", f"[{i}5 RUB]{link}"
        assert name in text and price in text
        assert text.index(name) < text.index(price)
        text = text.split(price, 1)[1]


def test_only_frame_data_is_removed_at_its_parser_position() -> None:
    data = '{"widgets":{"n":1}}'
    html = (
        f"<p>Visible {data}</p>\n<NOFRAMES>\n {data}\n</NOFRAMES>Tail"
        f"<script>let example = '<noframes>{data}</noframes>';</script>"
        "<noframes>Read this instead</noframes><noframes>[1, 2]</noframes>"
        "<noframes>[Link] to the index</noframes><p>Last</p>"
    )
    got = convert.html_to_markdown(html, URL, Passthrough(), None)
    assert got.markdown == html.replace(f"\n {data}\n", "").replace("[1, 2]", "")


def test_frame_data_alone_does_not_switch_an_article_to_the_whole_page() -> None:
    html = '<article><p>Visible text</p><noframes>{"data": 123}</noframes></article>'
    reader = Recording()
    result = convert.html_to_markdown(html, URL, Passthrough(), reader)
    assert not result.whole_page
    assert "Visible text" in reader.calls[0][1] and "123" not in reader.calls[0][1]


@pytest.mark.parametrize(
    "notice",
    [
        '<div id="CybotCookiebotDialog"><p>Cookie choices</p><button>Accept</button></div>',
        "<p>Subscribe to keep reading. "
        + "Monthly membership includes the archive. " * 25
        + "</p>",
    ],
)
def test_article_precedes_modal_notice_and_its_links(notice: str) -> None:
    html = (
        '<html><head><base href="/news/"><title>Trail report</title></head><body>'
        f'<div role="dialog" aria-modal="true">{notice}<a href="terms">Terms</a></div>'
        "<main><article><h1>Trail report</h1><p>The bridge opened on Friday.</p>"
        '<a href="map">Route map</a></article></main></body></html>'
    )
    got = convert.html_to_markdown(html, URL, MAIN, CONV)
    text = got.markdown
    assert got.title == "Trail report"
    label = "Cookie choices" if "Cookie choices" in notice else "Subscribe to keep reading."
    assert text.index("The bridge opened") < text.index(label) < text.index("[Terms]")
    assert text.count(label) == 1
    assert "[Route map](https://x.test/news/map)" in text
    assert "[Terms](https://x.test/news/terms)" in text


def test_external_modal_keeps_text_in_a_hidden_tab_panel() -> None:
    html = (
        "<main><h1>Shelving unit</h1><p>Includes mounting hardware.</p>"
        '<div role="tabpanel" hidden><p>Anchor the shelf to the wall.</p></div></main>'
        '<div role="dialog" aria-modal="true">Cookie choices</div>'
    )
    text = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert text.index("Anchor the shelf to the wall.") < text.index("Cookie choices")
    assert text.count("Cookie choices") == 1


def test_modal_keeps_full_listing_when_selection_joins_price_and_link_text() -> None:
    html = (
        "<html><body><main><h1>Lamps</h1><ul><li>Desk lamp "
        '<a href="/lamp"><div>£19.99</div><div>Learn more</div></a></li></ul></main>'
        '<div role="dialog" aria-modal="true">Cookie choices</div></body></html>'
    )
    text = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert text.index("[£19.99 Learn more](https://x.test/lamp)") < text.index("Cookie choices")


def test_full_page_cannot_reuse_words_or_join_separate_fields() -> None:
    assert not convert._keeps_words("99Learn 99 Learn", "99 Learn")
    assert not convert._keeps_words("19.99 ex VAT", "19.99ex VAT")


def test_external_modals_keep_document_order_and_nested_text_once() -> None:
    modal = '<div role="dialog" aria-modal="true">'
    html = f"{modal}First{modal}Nested</div></div><main><p>Article</p></main>{modal}Last</div>"
    text = convert.html_to_markdown(html, URL, MAIN, CONV).markdown
    assert text.split() == ["Article", "First", "Nested", "Last"]


@pytest.mark.parametrize(
    "html",
    [
        "<main><section role='dialog' aria-modal='true'>Inside</section></main>",
        "<section role='dialog' aria-modal='true'><main>Wrapped</main></section>",
        "<main>A</main><main>B</main><section role='dialog' aria-modal='true'>More</section>",
        "<main>A</main><section role='dialog' aria-modal='false'>More</section>",
        "<main>A</main><section hidden role='dialog' aria-modal='true'>Hidden</section>",
    ],
)
def test_only_separate_modals_with_one_main_change_selection(html: str) -> None:
    assert convert.html_to_markdown(html, URL, Passthrough(), None).markdown == html
