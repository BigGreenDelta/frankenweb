"""The general reader follows declared regions, without scoring their text."""

import pytest

from frankenweb.engines.base import EngineContext
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.reader import DEFAULT as MAIN
from frankenweb.envelope import blocks, convert
from frankenweb.envelope.types import LinkItem, Links

CONVERTER = Converter(EngineContext("html-to-markdown", "test"))
URL = "https://example.test/"


def read(html: str) -> str:
    return convert.html_to_markdown(html, URL, MAIN, CONVERTER).markdown


@pytest.mark.parametrize("landmark", ["main", "article", "div role=main", "div role=article"])
def test_sections_survive_without_repeating_nested_content(landmark: str) -> None:
    html = f"""
        <header>Page header</header><div role="navigation">Directory</div>
        <{landmark}><header>Report</header><section>Observations</section>
        <footer>Published yesterday</footer></{landmark.split()[0]}>
        <div><section aria-label="Discussion"><p>Comment</p></section></div>
        <div role="region" aria-label="Price">£12.50</div>
        <aside aria-labelledby="size"><h2 id="size">Size</h2>Small</aside>
        <footer>Page footer</footer>
    """
    assert (
        read(html).split()
        == "Report Observations Published yesterday Comment £12.50 ## Size Small".split()
    )


def test_internal_dialogs_and_form_options_are_product_content() -> None:
    html = """
        <main><h1>Lamp</h1><p><span>£20</span><span>£15</span></p>
        <dialog aria-labelledby="spec"><h2 id="spec">Details</h2><label>Weight:</label>2 kg</dialog>
        <div role="dialog" aria-modal="true"><p>Free delivery</p></div>
        <form><select><option>Blue</option><option>Green</option></select></form>
        <div hidden>Hidden</div><div style="visibility: hidden">Unavailable</div>
        <p>Last line</p></main>
    """
    assert (
        read(html).split()
        == ("# Lamp £20 £15 ## Details Weight: 2 kg Free delivery Blue Green Last line").split()
    )


def test_notices_follow_the_body_with_links_and_without_hidden_copies() -> None:
    html = """
        <dialog open>First <span hidden>Hidden</span><a href="/terms">Terms</a></dialog>
        <div role="main"><p>Story</p></div>
        <aside role="alertdialog" aria-modal="true">Last</aside>
    """
    assert read(html).split() == ["Story", "First", "[Terms](https://example.test/terms)", "Last"]


def test_only_the_mobile_copy_of_declared_navigation_is_removed() -> None:
    html = """
        <ul class="mobile-menu"><li><a href="/shop">Shop</a></li></ul>
        <nav><a href="/shop">Shop</a></nav>
        <ul class="mobile-menu"><li><a href="/shop">Prices</a></li></ul>
        <ul><li><a href="/news">News</a></li></ul>
    """
    md = read(html)
    assert "Shop" not in md
    assert "[Prices](https://example.test/shop)" in md and "[News](https://example.test/news)" in md


def test_highlighting_does_not_break_code_tokens() -> None:
    html = "<main><pre><code><span>file</span><span>name</span>\n  next</code></pre></main>"
    assert read(html) == "```\nfilename\n  next\n```\n"


def test_thumbnail_gets_the_first_real_label_even_at_the_link_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(blocks, "LINKS_MAX", 2)
    html = """
        <a href="/item"><img src="/thumbnail"></a><a href="/other">Other</a>
        <a href="/item">Lamp</a><a href="/item">Buy</a><a href="/extra">Extra</a>
    """
    page = convert.html_to_markdown(html, URL, MAIN, CONVERTER)
    assert Links([LinkItem("Lamp", URL + "item"), LinkItem("Other", URL + "other")]) in page.blocks


def test_article_without_a_body_tag() -> None:
    html = "<!doctype html><title>x</title><style>a{}</style><header>H</header>"
    assert read(html + "<main><h1>T</h1><p>Text</p></main>").split() == ["#", "T", "Text"]


def test_empty_main_does_not_hide_search_results() -> None:
    html = "<main></main><div><h1>T</h1><ul><li><a href=/1>Item one, 5 pounds</a></li></ul></div>"
    assert "[Item one, 5 pounds](https://example.test/1)" in read(html)


def test_main_survives_an_enclosing_header_or_dialog_mask() -> None:
    html = "<header><button><div>menu</div><main><h1>T</h1><p>Text</p></main></header>"
    assert read(html).split() == ["#", "T", "Text"]
    masked = "<div id=app aria-hidden=true><main>Text</main></div>"
    assert read(masked + "<div role=dialog aria-modal=true>Cookies?</div>").split() == [
        "Text",
        "Cookies?",
    ]


@pytest.mark.parametrize(
    "dialog",
    ["", "<div role=dialog>Cookies?</div>", "<div class=modal>Cookies?</div>"],
)
def test_masked_wrapper_keeps_main_without_a_declared_modal(dialog: str) -> None:
    assert "Text" in read(f"<div id=app aria-hidden=true><main>Text</main></div>{dialog}")


@pytest.mark.parametrize("tag", ["main", "article", "div"])
def test_open_modal_disables_the_page_without_hiding_its_text(tag: str) -> None:
    mask = "inert aria-hidden=true" if tag == "main" else "aria-hidden=true"
    page = f"<div id=app {mask}><{tag}>Text<span inert>Copy</span></{tag}></div>"
    dialog = "<div role=dialog aria-modal=true>Cookies?</div>"
    assert read(page + dialog).split() == ["Text", "Cookies?"]
    assert "Text" not in read(page + f"<div hidden>{dialog}</div>")


@pytest.mark.parametrize(
    "main",
    [
        "<main id=app aria-hidden=true>Products</main>",
        "<div role=main inert>Products</div>",
    ],
)
def test_consent_dialog_keeps_disabled_main(main: str) -> None:
    dialog = "<div role=dialog>Accept cookies</div>"
    assert read(main + dialog).split() == ["Products", "Accept", "cookies"]
    for mask in ("hidden", 'style="display:none"'):
        assert "Products" not in read(main.replace(">", f" {mask}>", 1) + dialog)


def test_recipe_banner_inside_main_keeps_its_time() -> None:
    html = "<main><div role=banner><h1>Recipe</h1><p>20 mins</p></div><p>Text</p></main>"
    assert read(html).split() == ["#", "Recipe", "20", "mins", "Text"]


def test_styled_word_price_and_path_stay_joined() -> None:
    assert read("<span>T</span><span>he quick fox</span>").strip() == "The quick fox"
    assert read("<span>£</span><span>6</span><span>.</span><span>99</span>").strip() == "£6.99"
    assert read("<span>1,299<span>.</span></span><span>99</span>").strip() == "1,299.99"
    assert read("<span>12</span><span>,345</span>").strip() == "12,345"
    url = "<span>https://</span><span>example.com</span><span>/path</span>"
    assert read(url).strip() == "https://example.com/path"


@pytest.mark.parametrize(("left", "right"), [("#", "1234"), ("@", "user"), ("v1.", "2")])
def test_split_references_and_versions_stay_joined(left: str, right: str) -> None:
    assert left + right in read(f"<span>{left}</span><span>{right}</span>")


def test_sidebar_and_site_header_inside_main_keep_their_text() -> None:
    html = "<main><header class=site-header>Title</header><aside class=sidebar>Box</aside></main>"
    assert read(html).split() == ["Title", "Box"]
