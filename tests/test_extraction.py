"""Offline coverage through the normal core read and conversion path."""

import asyncio
from pathlib import Path
from urllib.parse import urljoin

import pytest
from test_core import FakeFetcher, _core

from frankenweb import chains
from frankenweb.engines.base import EngineReply
from frankenweb.envelope.types import Links
from frankenweb.extraction import (
    Entry,
    FieldName,
    Intent,
    ReplyRef,
    ResourceFile,
    Value,
    inspect_html,
)
from frankenweb.paths import Paths

URL = "https://models.example.test/items/desk-stand"
MODEL = (Path(__file__).parent / "fixtures" / "extraction" / "model.html").read_text()


def test_bargain_hardware_category_keeps_product_cards(paths: Paths) -> None:
    category = "https://www.bargainhardware.co.uk/components/graphics-cards/nvidia-graphics-cards"
    url = f"{category}/32gb_3"
    fixture = Path(__file__).parent / "fixtures" / "extraction" / "bargain-hardware-category.html"
    fetcher = FakeFetcher(
        "http", EngineReply("ok", 200, url, "text/html", html=fixture.read_text())
    )
    core, _ = _core(paths, fetcher)
    env, result = asyncio.run(core.fetch_envelope(url))

    assert env.status == "ok" and result.step == "http" and fetcher.calls == 1
    assert "Explore our extensive range of refurbished NVIDIA graphics cards" in env.markdown
    products = [
        (
            "NVIDIA Tesla V100 FH PCIe-x16 32GB HBM2 Compute Card (No CPU EPS Cable)",
            "nvidia-tesla-v100-fh-pcie-x16-32gb-hbm2-compute-card-no-cpu-eps-cable",
            "700.00",
            "840.00",
        ),
        (
            "NVIDIA Quadro GV100 - 32GB HBM2 FH PCIe-3.0x16 GPU",
            "nvidia-quadro-gv100-32gb-hbm2-fh-pcie-3-0x16-gpu",
            "1,150.00",
            "1,380.00",
        ),
        (
            "HP NVIDIA Quadro GV100 - 32GB HBM2 FH PCIe-3.0x16 GPU",
            "hp-l24529-001-nvidia-quadro-gv100-32gb-hbm2-fh-pcie-3-0x16-gpu-l11435-001",
            "1,150.00",
            "1,380.00",
        ),
        (
            "Dell NVIDIA Tesla V100 FH PCIe-x16 32GB HBM2 GPU Accelerator (No EPS Cable)",
            "dell-t39xp-nvidia-tesla-v100-fh-pcie-x16-32gb-hbm2-gpu-accelerator-0t39xp",
            "700.00",
            "840.00",
        ),
    ]
    links = {
        link.href: link.text
        for block in env.blocks
        if isinstance(block, Links)
        for link in block.items
    }
    for name, slug, excl, incl in products:
        href = f"{category}/{slug}"
        assert links[href] == name
        card = env.markdown.split(f"[{name}]({href})", 1)[1].split("[View Product]", 1)[0]
        assert "Part Numbers:" in card
        assert f"Excl. Tax £{excl} Incl. Tax £{incl} Out of stock" in " ".join(card.split())
    assert env.markdown.count("Out of stock") == len(products)


@pytest.mark.parametrize(
    ("shop", "url", "products", "count"),
    [
        (
            "pi-hut",
            "https://thepihut.com/collections/raspberry-pi-kits-and-bundles",
            [
                (
                    "Raspberry Pi 5 Starter Kit",
                    "/products/raspberry-pi-5-starter-kit",
                    "From £99.70",
                ),
                (
                    "Raspberry Pi Zero 2 Starter Kit",
                    "/products/raspberry-pi-zero-2-starter-kit",
                    "£67.50",
                ),
            ],
            4,
        ),
        (
            "scandi",
            "https://www.scandikitchen.co.uk/product-category/bread-grains-and-flour/crispbread/",
            [
                (
                    "Leksands Original - Rye Crispbread 200g",
                    "/product/leksands-trekant-normalgraddat-200g/",
                    "£2.39",
                ),
                (
                    "Wasa Husman - Traditional Rye Crispbread 260g",
                    "/product/wasa-husman-260g/",
                    "£2.59",
                ),
            ],
            4,
        ),
        (
            "immaculate",
            "https://immaculateconfections.co.uk/product-category-cold-porcelain-clay/",
            [
                (
                    "Artista Hearty Soft Air Drying Clay (Cold Porcelain)",
                    "/product/artista-hearty-soft-air-drying-clay-cold-porcelain/",
                    "£9.95",
                ),
                ("Modena & Artista Hearty Soft", "/product/modena-hearty-soft/", "£19.95"),
            ],
            3,
        ),
    ],
)
def test_storefront_category_keeps_product_cards(
    paths: Paths, shop: str, url: str, products: list[tuple[str, str, str]], count: int
) -> None:
    fixture = Path(__file__).parent / "fixtures" / "extraction" / f"{shop}-category.html"
    fetcher = FakeFetcher(
        "http", EngineReply("ok", 200, url, "text/html", html=fixture.read_text())
    )
    core, _ = _core(paths, fetcher)
    env, _ = asyncio.run(core.fetch_envelope(url))
    links = {
        item.href: item.text
        for block in env.blocks
        if isinstance(block, Links)
        for item in block.items
    }
    assert len(links) == count
    for name, path, price in products:
        href = urljoin(url, path)
        assert links[href] == name
        card = env.markdown.split(f"[{name}]({href})", 1)[1].split("[", 1)[0]
        assert price in card
    if shop == "pi-hut":
        assert env.markdown.count("Sold out") == 2
        assert "From £132.40\n\n  Sold out" in env.markdown
        assert "£67.50\n\n  Sold out" in env.markdown


@pytest.mark.parametrize(
    ("downloads", "status"), [("<dt>Downloads</dt><dd>81</dd>", "ok"), ("", "partial")]
)
def test_model_files_and_required_counts(paths: Paths, downloads: str, status: str) -> None:

    html = MODEL.replace("<!-- Downloads fixture slot -->", downloads)
    fetcher = FakeFetcher("http", EngineReply("ok", 200, URL, "text/html", html=html))
    core, _ = _core(paths, fetcher)
    intent = Intent(required=("likes", "collects", "downloads"))
    env, result = asyncio.run(core.fetch_envelope(URL, opts=chains.RequestOpts(intent=intent)))

    assert env.status == status, (result.warnings, result.tiers_tried, result.extraction)
    assert result.step == "http" and fetcher.calls == 1
    assert result.extraction is not None
    assert result.extraction.page.kind == "resource"
    fields = result.extraction.fields
    assert fields["identity"].value == "Desk stand"
    assert fields["files"].value == (
        ResourceFile("base.stl", href="https://models.example.test/files/base.stl"),
        ResourceFile("arm.stl", file_id="arm-02"),
    )
    assert fields["file_count"].value == 2
    assert fields["likes"].state == "present" and fields["likes"].value == 0
    assert fields["collects"].value == 17
    assert fields["downloads"].state == ("present" if downloads else "missing")
    assert fields["downloads"].value == (81 if downloads else None)


@pytest.mark.parametrize(
    ("body", "kind", "status"),
    [
        (
            '<main id="app"><span role="status">Loading...</span></main>'
            '<script src="/app.js"></script>',
            "unknown",
            "partial",
        ),
        (
            '<main><h1>Log in</h1><form><input type="password">'
            "<button>Log in</button></form></main>",
            "access_barrier",
            "blocked",
        ),
        (
            "<main><h1>Verify you are human</h1>"
            '<form><div data-sitekey="public"></div></form></main>',
            "access_barrier",
            "blocked",
        ),
        (
            '<nav><a href="/login">Sign in to continue</a></nav>'
            "<main><article><h1>Repairing a desk lamp</h1>"
            "<p>Remove the old shade and check that the new shade matches the socket. "
            "Tighten the retaining ring by hand before replacing the bulb.</p>"
            "</article></main>",
            "article",
            "ok",
        ),
    ],
)
def test_classification_in_core(paths: Paths, body: str, kind: str, status: str) -> None:
    html = f"<html><head><title>Example</title></head><body>{body}</body></html>"
    fetcher = FakeFetcher("http", EngineReply("ok", 200, URL, "text/html", html=html))
    backup = FakeFetcher("backup", EngineReply("ok", 200, URL))
    core, _ = _core(paths, fetcher, backup)
    env, result = asyncio.run(core.fetch_envelope(URL))
    assert result.extraction is not None
    assert result.extraction.page.kind == kind
    assert result.extraction.page.reasons
    assert env.status == status
    if status == "blocked":
        assert backup.calls == 0 and not env.markdown
        assert result.extraction.fields["barrier"].value in {"login required", "CAPTCHA required"}


@pytest.mark.parametrize(
    ("rows", "state", "value"),
    [
        ("", "missing", None),
        ("<dt>Downloads</dt><dd>Not disclosed</dd>", "unavailable", None),
        ("<dt>Downloads</dt><dd>0</dd>", "present", 0),
        ("<dt>Downloads</dt><dd>2</dd><dt>Downloads</dt><dd>4</dd>", "conflicting", None),
    ],
)
def test_metric_states(rows: str, state: str, value: int | None) -> None:
    report = inspect_html(MODEL.replace("<!-- Downloads fixture slot -->", rows), URL, Intent())
    downloads = report.fields["downloads"]
    assert downloads.state == state and downloads.value == value
    assert len(downloads.observations) == rows.count("<dd>")
    assert all(entry.source.startswith("html:") for entry in downloads.observations)
    assert report.fields["file_count"].value == 2
    assert "downloads" in report.optional and "downloads" not in report.gaps


@pytest.mark.parametrize(
    ("markup", "field", "value"),
    [
        ('<article id="root"><p>First post</p><p>No replies</p></article>', "replies", ()),
        (
            '<article id="root"><p>First post</p></article>'
            '<article id="child" data-parent-id="root"><p>Second post</p></article>',
            "replies",
            (ReplyRef("child", "root"),),
        ),
        ("<h1>Search</h1><p>No results</p>", "entries", ()),
        (
            '<h1>Index</h1><ul><li><a href="/a">Item A</a></li>'
            '<li><a href="/b">Item B</a></li><li><a href="/a">Duplicate</a></li></ul>',
            "entries",
            (
                Entry("Item A", "https://models.example.test/a"),
                Entry("Item B", "https://models.example.test/b"),
            ),
        ),
    ],
)
def test_discussion_and_listing_contracts(markup: str, field: FieldName, value: Value) -> None:
    report = inspect_html(f"<main>{markup}</main>", URL, Intent())
    assert report.page.kind == ("discussion" if field == "replies" else "listing")
    assert not report.gaps
    assert report.fields[field].value == value


def test_variant_price_belongs_to_current_item_and_capture() -> None:
    def product(price: str) -> str:
        return f"""
        <main><h1>Desk lamp</h1>
        <script type="application/ld+json">[
          {{"@type":"Product","name":"Wrong item","sku":"other",
            "offers":{{"@type":"Offer","price":"1","priceCurrency":"USD"}}}},
          {{"@type":"Product","name":"Desk lamp","sku":"blue", "offers":{price}}}
        ]</script></main>
        """

    offer = '{"@type":"Offer","price":"12.50","priceCurrency":"GBP"}'
    signed = inspect_html(product(offer), URL, Intent())
    guest = inspect_html(product("null"), URL, Intent())
    assert signed.page.kind == guest.page.kind == "product"
    assert signed.fields["variant"].value == guest.fields["variant"].value == "blue"
    assert signed.fields["price"].value == "12.50"
    assert signed.fields["currency"].value == "GBP"
    assert guest.gaps == ("price", "currency")
    assert guest.fields["price"].observations == ()


def test_explicit_intent_keeps_unknown_classification() -> None:
    report = inspect_html(
        "<main><h1>Desk stand</h1><p>Loading...</p></main>", URL, Intent("resource")
    )
    assert report.page.kind == "unknown" and report.page.confidence == "low"
    assert report.gaps == ("files",)


def test_variant_disagreement_leaves_price_unresolved() -> None:
    html = """
    <main><h1>Desk lamp</h1><meta itemprop="sku" content="green">
    <script type="application/ld+json">
      {"@type":"Product","name":"Desk lamp","sku":"blue",
       "offers":{"@type":"Offer","price":"12.50","priceCurrency":"GBP"}}
    </script></main>
    """
    report = inspect_html(html, URL, Intent())
    assert report.fields["variant"].state == "conflicting"
    assert report.fields["price"].state == "missing"
    assert report.fields["currency"].state == "missing"


class ProseOnly:
    def select(self, html: str, url: str) -> str:
        return "<h1>Desk stand</h1><p>Print both parts before assembling the stand.</p>"


def test_evidence_survives_main_content_selection(paths: Paths) -> None:
    fetcher = FakeFetcher("http", EngineReply("ok", 200, URL, "text/html", html=MODEL))
    core, _ = _core(paths, fetcher)
    core.main_content = ProseOnly()
    env, result = asyncio.run(core.fetch_envelope(URL))
    assert result.extraction is not None
    assert result.extraction.page.kind == "resource"
    assert result.extraction.fields["files"].state == "present"
    assert "base.stl" not in env.markdown
    assert env.markdown.count("Print both parts") == 1 and fetcher.calls == 1
