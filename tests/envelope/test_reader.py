"""The general reader follows declared regions, without scoring their text."""

import pytest

from frankenweb.engines.base import EngineContext
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope import blocks, convert
from frankenweb.envelope.types import LinkItem, Links

MAIN = MainContent(EngineContext("trafilatura", "test"))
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
