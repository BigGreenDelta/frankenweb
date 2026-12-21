"""Product photos from the original page, before main-content selection."""

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any
from urllib.parse import urlsplit

from lxml import etree
from lxml.html import HtmlElement, fromstring

from .types import ImageItem, Images
from .urls import resolve

IMAGES_MAX = 200
_DECORATION = re.compile(
    r"(?:^|[\W_])(?:logos?|icons?|sprites?|tracking|spacer|placeholder|swatches?)(?:$|[\W_])",
    re.I,
)
_GALLERY = re.compile(
    r"(?:^|[\s_-])(?:product[-_]?(?:gallery|images|media)|pdp[-_]?(?:gallery|images?|media))"
    r"(?:$|[\s_-])|\b(?:imageBlock|imgTagWrapperId)\b",
    re.I,
)
_GALLERY_NAV = re.compile(r"(?:^|[\s_-])(?:thumbnails?|preview)(?:$|[\s_-])", re.I)
_AMAZON_INITIAL = re.compile(r"""['"]colorImages['"]\s*:\s*\{\s*['"]initial['"]\s*:\s*""")
_AMAZON_PARSE_JSON = re.compile(r"A\.\$\.parseJSON\(\s*'\s*")
_AMAZON_PARSE_END = re.compile(r"\s*'\s*\)")
_AMAZON_ASSET = re.compile(
    r"/images/(?:W/[^/]+/images/)?I/([\w+%=-]+)(?:\._[\w,%-]+_)?\.(jpe?g|png|webp|avif)$",
    re.I,
)
_SRCSET_TOKEN = re.compile(r"[\s,]*([^\s]+)")


def image_url(base: str, value: str | None) -> str:
    src = resolve(base, value)
    if not src.startswith(("https://", "http://")):
        return ""
    parts = urlsplit(src)
    if parts.username or parts.password or _DECORATION.search(parts.path):
        return ""
    return src


def _srcset(value: str) -> Iterator[str]:
    # A data URL can contain commas. URLs in srcset end at whitespace, with
    # trailing commas or the descriptor's comma separating candidates.
    candidates: list[tuple[float, str]] = []
    pos = 0
    while token := _SRCSET_TOKEN.match(value, pos):
        src = token[1]
        pos = token.end()
        if src.endswith(","):
            candidates.append((1, src.rstrip(",")))
            continue
        end = value.find(",", pos)
        descriptor = value[pos : len(value) if end < 0 else end]
        score = re.fullmatch(r"\s*(\d+(?:\.\d+)?)[wx]\s*", descriptor)
        candidates.append((float(score[1]) if score else 1, src))
        if end < 0:
            break
        pos = end + 1
    for _, src in sorted(candidates, key=lambda candidate: candidate[0], reverse=True):
        yield src


def image_source(base: str, attrs: Mapping[str, str | None]) -> str:
    for key in ("width", "height"):
        if re.fullmatch(r"\s*[0-2](?:px)?\s*", attrs.get(key) or "", re.I):
            return ""
    if any(_DECORATION.search(attrs.get(key) or "") for key in ("id", "class")):
        return ""
    sources = (
        attrs.get("data-old-hires"),
        attrs.get("data-zoom-image"),
        attrs.get("data-large-image"),
        *_srcset(attrs.get("data-srcset") or ""),
        *_srcset(attrs.get("srcset") or ""),
        attrs.get("data-src"),
        attrs.get("data-lazy-src"),
        attrs.get("data-original"),
        attrs.get("src"),
    )
    return next((src for value in sources if (src := image_url(base, value))), "")


def _json_images(value: Any) -> Iterator[str]:
    values = value if isinstance(value, list) else [value]
    for item in values:
        if isinstance(item, dict):
            item = item.get("contentUrl") or item.get("url") or item.get("src")
        if isinstance(item, str):
            yield item


def _products(value: Any) -> Iterator[dict[str, Any]]:
    pending = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(reversed(node))
        elif isinstance(node, dict):
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if any(
                isinstance(kind, str) and kind.rsplit("/", 1)[-1] in ("Product", "ProductGroup")
                for kind in types
            ):
                yield node
            pending.extend(node[key] for key in ("@graph", "mainEntity") if key in node)


def _amazon_unique(sources: Iterable[str]) -> Iterator[str]:
    seen = set()
    for src in sources:
        if not src:
            continue
        asset = _AMAZON_ASSET.fullmatch(urlsplit(src).path)
        key = asset[1] if asset else src
        if key not in seen:
            seen.add(key)
            yield src


def _amazon_initial(root: HtmlElement, url: str) -> list[str]:
    partial: list[str] = []
    for script in root.iter("script"):
        text = script.text or ""
        if not (match := _AMAZON_INITIAL.search(text)):
            continue
        # ImageBlockATF can pass the initial array as a string to Amazon's
        # JSON parser. Read the JSON inside the call directly.
        wrapped = _AMAZON_PARSE_JSON.match(text, match.end())
        try:
            entries, end = json.JSONDecoder().raw_decode(
                text, wrapped.end() if wrapped else match.end()
            )
        except ValueError, RecursionError:
            continue
        if wrapped and not _AMAZON_PARSE_END.match(text, end):
            continue
        if isinstance(entries, list):
            urls = []
            for entry in entries:
                if isinstance(entry, dict):
                    if src := image_url(
                        url, entry.get("hiRes") if isinstance(entry.get("hiRes"), str) else None
                    ) or image_url(
                        url, entry.get("large") if isinstance(entry.get("large"), str) else None
                    ):
                        urls.append(src)
            unique = list(_amazon_unique(urls))
            if len(unique) >= 2:
                return unique
            if not partial:
                partial = unique
    return partial


def _amazon_dynamic(node: HtmlElement) -> Iterator[str]:
    try:
        images = json.loads(node.get("data-a-dynamic-image", "{}"))
    except ValueError, RecursionError:
        return
    if isinstance(images, dict):
        yield from images


def _amazon_upgrade(url: str, value: str) -> str:
    if not (src := image_url(url, value)):
        return ""
    parts = urlsplit(src)
    if not (asset := _AMAZON_ASSET.fullmatch(parts.path)):
        return ""
    path = parts.path[: asset.end(1)] + f"._AC_SL1500_.{asset[2]}"
    return parts._replace(path=path).geturl()


def _amazon_images(root: HtmlElement, url: str) -> Iterator[str]:
    parts = urlsplit(url)
    if parts.hostname not in {"amazon.co.uk", "www.amazon.co.uk"} or not re.search(
        r"/(?:dp|gp/product)/[A-Z0-9]{10}(?:/|$)", parts.path, re.I
    ):
        return
    initial = _amazon_initial(root, url)
    if len(initial) >= 2:
        yield from initial
        return

    heroes = root.cssselect("img#landingImage, img#imgBlkFront")
    hero = next((src for node in heroes if (src := image_url(url, node.get("data-old-hires")))), "")
    if not hero:
        src = next((src for node in heroes if (src := image_source(url, node.attrib))), "")
        hero = _amazon_upgrade(url, src) or src
    candidates = [hero] if hero else initial
    for node in heroes:
        candidates.extend(_amazon_upgrade(url, value) for value in _amazon_dynamic(node))
    for node in root.cssselect("#altImages img"):
        candidates.extend(_amazon_upgrade(url, value) for value in _amazon_dynamic(node))
        candidates.append(_amazon_upgrade(url, image_source(url, node.attrib)))
    yield from _amazon_unique(candidates)


def _gallery(root: HtmlElement) -> Iterator[HtmlElement]:
    for node in root.iter("img"):
        ancestors = [
            f"{ancestor.tag} {ancestor.get('id', '')} {ancestor.get('class', '')}"
            for ancestor in node.iterancestors()
        ]
        if any(_GALLERY.search(a) for a in ancestors) and not any(
            _GALLERY_NAV.search(a) for a in ancestors
        ):
            yield node


def _collect(base: str, candidates: Iterable[tuple[str, str]]) -> Images | None:
    images: dict[str, ImageItem] = {}
    for value, alt in candidates:
        if (src := image_url(base, value)) and src not in images:
            images[src] = ImageItem(src, " ".join(alt.split())[:300])
            if len(images) == IMAGES_MAX:
                break
    return Images(list(images.values())) if images else None


def product_images(html: str, page_url: str, base: str, content: Images | None) -> Images | None:
    """Recover product images, with the social preview as a last resort."""
    lowered = html.lower()
    if not any(
        signal in lowered
        for signal in (
            "application/ld+json",
            "og:image",
            "gallery",
            "colorimages",
            "altimages",
            "product-image",
            "productimages",
            "product-media",
            "imageblock",
            "landingimage",
            "imgblkfront",
        )
    ):
        return None
    try:
        root = fromstring(html)
    except etree.ParserError, ValueError:
        return None

    if amazon := _collect(base, ((src, "") for src in _amazon_images(root, page_url))):
        return amazon
    products = []
    for node in root.xpath('//script[@type="application/ld+json"]'):
        try:
            data = json.loads(node.text or "")
        except ValueError, RecursionError:
            continue
        products.extend(_products(data))

    structured = None
    if products:
        matched = [
            node
            for node in products
            if isinstance(node.get("url"), str)
            and urlsplit(resolve(base, node["url"]))[:3] == urlsplit(page_url)[:3]
        ]
        primary = matched or (products if len(products) == 1 and not products[0].get("url") else [])
        structured = _collect(
            base, ((url, "") for node in primary for url in _json_images(node.get("image")))
        )
        if structured and len(structured.items) > 1:
            return structured
    if gallery := _collect(
        base, ((image_source(base, node.attrib), node.get("alt", "")) for node in _gallery(root))
    ):
        return gallery
    if structured and content:
        (hero,) = structured.items
        remaining = [item for item in content.items if item.src != hero.src]
        hero = next((item for item in content.items if item.src == hero.src), hero)
        return Images([hero, *remaining[: IMAGES_MAX - 1]])
    if structured:
        return structured
    if content:
        return None
    return _collect(
        base,
        (
            (node.get("content", ""), "")
            for node in root.iter("meta")
            if node.get("property", "").lower()
            in {"og:image", "og:image:url", "og:image:secure_url"}
        ),
    )
