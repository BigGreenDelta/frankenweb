import json
from pathlib import Path

import pytest

from frankenweb.engines.base import EngineContext
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope.convert import html_to_markdown
from frankenweb.envelope.render import parse_options
from frankenweb.envelope.types import Envelope, Images
from frankenweb.mcp.catalog import arguments
from frankenweb.mcp.tools import view

FIXTURES = Path(__file__).parents[1] / "fixtures" / "product-images"
MAIN = MainContent(EngineContext("trafilatura", "test"))
CONVERTER = Converter(EngineContext("html-to-markdown", "test"))
AMAZON = "https://www.amazon.co.uk/dp/B000000001"


@pytest.mark.parametrize(
    ("site", "url", "count", "first"),
    [
        (
            "scan",
            "https://www.scan.co.uk/products/asus-ascent-gx10-desktop-ai-supercomputer"
            "-gb10-superchip-128gb-lpddr5x-1tb-ssd-200gb-connectx-7",
            4,
            "3723860-xl-a.jpg",
        ),
        (
            "ocuk",
            "https://www.overclockers.co.uk/gigabyte-ai-atom-atagb10-9002-nvidia-dgx-spark"
            "-gb10-processor-128gb-lpddr5x-ram-1tb-gen-4-nvme-ssd/FS-NVGB104-EP.html",
            8,
            "80705041766eaea25b290b20f1aaa448d660576a.png?sw=672",
        ),
        (
            "shopify",
            "https://www.bosgamepc.com/products/bosgame-m5-ai-mini-desktop-ryzen-ai-max-395",
            17,
            "-10-2_2000x.png?h=2000&q=80&w=2000",
        ),
        (
            "amazon-B0F6X332N6",
            "https://www.amazon.co.uk/dp/B0F6X332N6",
            8,
            "613NQd5zsjL._AC_SL1500_.jpg",
        ),
    ],
)
def test_scrubbed_live_gallery(site: str, url: str, count: int, first: str) -> None:
    html = (FIXTURES / f"{site}.html").read_text()
    page = html_to_markdown(html, url, MAIN, CONVERTER)
    (images,) = [block for block in page.blocks if isinstance(block, Images)]
    assert len(images.items) == count
    assert len({item.src for item in images.items}) == count
    assert images.items[0].src.endswith(first)
    env = Envelope(
        url=url, final_url=url, status="ok", markdown=page.markdown, blocks=list(page.blocks)
    )

    def rendered(**options: bool) -> tuple[str, dict]:
        args = arguments(
            "crawl",
            {
                "urls": [url],
                "format": ["markdown", "json"],
                "fields": ["body", "blocks.images"],
                **options,
            },
        )
        md, payload = view((env, None), args, parse_options(args))
        return md, json.loads(payload)

    md, data = rendered(images=True)
    assert first in md
    assert [item["src"] for item in data["blocks"][0]["items"]] == [
        item.src for item in images.items
    ]
    assert rendered() == (md, data)

    disabled_md, disabled = rendered(images=False)
    assert first not in disabled_md
    assert disabled["blocks"] == []
    assert disabled["markdown"] == data["markdown"]


def test_lazy_gallery_excludes_small_images_and_decorations() -> None:
    html = """
    <div class="product-gallery">
        <img src="/blank.gif" data-src="/first.png" alt="Front">
        <img src="/small.png" data-srcset="/second.png 640w, /second-large.png 1280w">
        <img src="/clear.gif" data-src="/event.gif" width="1" height="1">
        <img src="/brand.png" class="logo" alt="Company logo">
        <img src="/images/sprites.png">
    </div>
    """
    page = html_to_markdown(html, "https://shop.test/detail", MAIN, CONVERTER)
    (images,) = [block for block in page.blocks if isinstance(block, Images)]
    assert [item.src for item in images.items] == [
        "https://shop.test/first.png",
        "https://shop.test/second-large.png",
    ]


def test_json_ld_image_objects_and_open_graph_fallback() -> None:
    url = "https://shop.test/item"
    html = """
    <meta property="og:image" content="//cdn.test/preview.jpg">
    <script type="application/ld+json">
      {"@graph": [
        {"@type":"Product","url":"/other","image":"/unrelated.jpg"},
        {"@type":"https://schema.org/Product","url":"/item",
         "image":[{"@type":"ImageObject","contentUrl":"/hero.jpg"},"/rear.jpg"]}
      ]}
    </script>
    """
    for source, expected in (
        (html, ["https://shop.test/hero.jpg", "https://shop.test/rear.jpg"]),
        (html.split("<script")[0], ["https://cdn.test/preview.jpg"]),
    ):
        page = html_to_markdown(source, url, MAIN, CONVERTER)
        (images,) = [block for block in page.blocks if isinstance(block, Images)]
        assert [item.src for item in images.items] == expected


@pytest.mark.parametrize("product_url", ["/related", "/item"])
def test_content_photos_survive_product_metadata(product_url: str) -> None:
    url = "https://shop.test/item"
    html = f"""
    <meta property="og:type" content="product">
    <meta property="og:image" content="/social-preview.jpg">
    <script type="application/ld+json">
      {{"@type":"Product","url":"{product_url}","image":"/angle.jpg"}}
    </script>
    <main>
        <img src="/front.jpg">
        <img src="/rear.jpg">
        <img src="/angle.jpg" alt="Side view">
        <img src="/detail.jpg">
        <img src="/package.jpg">
    </main>
    """
    page = html_to_markdown(html, url, None, CONVERTER)
    (images,) = [block for block in page.blocks if isinstance(block, Images)]
    names = ["front", "rear", "angle", "detail", "package"]
    if product_url == "/item":
        names.remove("angle")
        names.insert(0, "angle")
        assert images.items[0].alt == "Side view"
    expected = [f"https://shop.test/{name}.jpg" for name in names]
    assert [item.src for item in images.items] == expected


def test_product_names_and_descriptive_alt_are_kept() -> None:
    html = """
    <main>
        <img src="/google-pixel-9-pro.jpg" alt="Google Pixel 9 Pro">
        <img src="/transparent-phone-case.jpg" alt="Transparent phone case">
        <img src="/blank-white-t-shirt.jpg" alt="Blank white T-shirt">
        <img src="/badge-reel.jpg" alt="Badge reel">
        <img src="/detail.jpg" alt="Detail of the logo">
        <img src="/pixel.gif" width="1" height="1">
    </main>
    """
    page = html_to_markdown(html, "https://shop.test/item", None, CONVERTER)
    (images,) = [block for block in page.blocks if isinstance(block, Images)]
    assert [item.alt for item in images.items] == [
        "Google Pixel 9 Pro",
        "Transparent phone case",
        "Blank white T-shirt",
        "Badge reel",
        "Detail of the logo",
    ]


def test_amazon_initial_gallery_prefers_hires_and_ignores_other_variants() -> None:
    html = """
    <script>
        var imageData = {'colorImages': {'initial': [
            {"hiRes": "https://media.test/front.jpg", "large": "/smaller.jpg"},
            {"hiRes": null, "large": "/side.jpg"}
        ], 'other': [{"hiRes": "/other-variant.jpg"}]}};
    </script>
    <img id="landingImage" src="/thumbnail.jpg">
    """
    page = html_to_markdown(html, AMAZON, MAIN, CONVERTER)
    (images,) = [block for block in page.blocks if isinstance(block, Images)]
    assert [item.src for item in images.items] == [
        "https://media.test/front.jpg",
        "https://www.amazon.co.uk/side.jpg",
    ]


def test_amazon_single_image_from_live_evidence() -> None:
    html = (FIXTURES / "amazon.html").read_text()
    page = html_to_markdown(html, "https://www.amazon.co.uk/dp/B0F6X332N6", MAIN, CONVERTER)
    (images,) = [block for block in page.blocks if isinstance(block, Images)]
    assert [item.src for item in images.items] == [
        "https://m.media-amazon.com/images/I/613NQd5zsjL._AC_SL1500_.jpg",
    ]
    env = Envelope(AMAZON, AMAZON, status="ok", blocks=[images])
    for enabled in (True, False):
        args = arguments("crawl", {"urls": [AMAZON], "format": "json", "images": enabled})
        (payload,) = view((env, None), args, parse_options(args))
        result = json.loads(payload)
        assert result["warnings"] == (
            ["Amazon gallery not found; returned the main image only"] if enabled else []
        )


def test_amazon_uses_hero_and_thumbnails_from_live_markup() -> None:
    html = (FIXTURES / "amazon-B0HB8VXFQZ.html").read_text()
    page = html_to_markdown(html, "https://www.amazon.co.uk/dp/B0HB8VXFQZ", MAIN, CONVERTER)
    (images,) = [block for block in page.blocks if isinstance(block, Images)]
    assert [item.src for item in images.items] == [
        "https://m.media-amazon.com/images/I/71ZPUabQHML._AC_SL1500_.jpg",
        "https://m.media-amazon.com/images/I/41YnwJFcC+L._AC_SL1500_.jpg",
        "https://m.media-amazon.com/images/I/515JFvLtyXL._AC_SL1500_.jpg",
        "https://m.media-amazon.com/images/I/41EIPHs6HgL._AC_SL1500_.jpg",
        "https://m.media-amazon.com/images/I/41Zen4m2I9L._AC_SL1500_.jpg",
        "https://m.media-amazon.com/images/I/41OWqpEYdXL._AC_SL1500_.jpg",
        "https://m.media-amazon.com/images/I/41CS8YaFrzL._AC_SL1500_.jpg",
    ]


def test_amazon_fallback_skips_selected_and_prefers_thumbnail_hires() -> None:
    cdn = "https://m.media-amazon.com/images"
    treatment = f"{cdn}/W/BW_MEDIAX_AVIF_MEASUREMENT_1306696-T4/images/I"
    plain = f"{cdn}/I"
    html = f"""
    <script>var data = {{'colorImages': {{'initial': [
        {{"hiRes": "{plain}/sideHires._AC_SL2000_.jpg",
          "thumb": "{plain}/side._AC_US40_.jpg"}}
    ]}}}};</script>
    <img id="landingImage" data-old-hires="{treatment}/front._AC_SL1500_.jpg"
         data-a-dynamic-image='{{"{plain}/front._SX300_.jpg": [300, 300],
                               "{plain}/angle._SX300_.jpg": [300, 300]}}'>
    <ul id="altImages">
        <li><img src="{treatment}/side._AC_US40_.jpg"></li>
        <li class="item selected"><img src="{plain}/frontThumb._AC_US40_.jpg"></li>
        <li><img src="{treatment}/rear._SS40_.jpg"
                 data-a-dynamic-image='{{"{plain}/rear._SX2000_.jpg": [2000, 1500],
                                        "{plain}/rear._SX300_.jpg": [300, 225]}}'></li>
        <li><img src="{treatment}/detail._SS40_.jpg"
                 data-a-dynamic-image='{{"{plain}/detail._SX40_.jpg": [40, 30]}}'></li>
        <li><img src="{treatment}/video.SS40_BG85,85,85_BR-120_PKdp-play-icon-overlay__.png"
                 data-a-dynamic-image="invalid"></li>
    </ul>
    """
    page = html_to_markdown(html, AMAZON, MAIN, CONVERTER)
    (images,) = [block for block in page.blocks if isinstance(block, Images)]
    assert [item.src for item in images.items] == [
        f"{treatment}/front._AC_SL1500_.jpg",
        f"{plain}/angle._AC_SL1500_.jpg",
        f"{plain}/sideHires._AC_SL2000_.jpg",
        f"{plain}/rear._SX2000_.jpg",
        f"{treatment}/detail._AC_SL1500_.jpg",
    ]
