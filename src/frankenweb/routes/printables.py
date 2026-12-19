"""Read public Printables model details from the site's GraphQL API."""

import json
import re
from html import escape
from typing import Any
from urllib.parse import urlparse

from ..envelope.types import Block, ImageItem, Images, Table
from ._html import inline, to_markdown
from .base import Need, RouteContext, RouteResult

SITE = "https://www.printables.com"
API = "https://api.printables.com/graphql/"
MEDIA = "https://media.printables.com/"
_MODEL = re.compile(r"/model/([0-9]+)(?:-[^/]+)?(/files)?/?")
_IMAGE = re.compile(r"/?(media/prints/[A-Za-z0-9_./%~-]+)")
_QUERY = """
query PrintablesModel($id: ID!) {
  print(id: $id) {
    name
    description
    tags { name }
    user { publicUsername }
    images { filePath }
    stls { name fileSize }
    gcodes {
      name fileSize layerHeight nozzleDiameter printDuration
      material { name }
      printer { name }
      weight
    }
    slas { name fileSize layerHeight printDuration usedMaterial printer { name } }
    otherFiles { name fileSize }
  }
}
"""


def _entries(obj: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = obj.get(key)
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _label(value: Any) -> str:
    return inline(escape(value)) if isinstance(value, str) else ""


def _name(value: Any, key: str = "name") -> str:
    return _label(value.get(key)) if isinstance(value, dict) else ""


def _measure(value: Any, unit: str = "") -> str:
    if type(value) in (int, float) or isinstance(value, str):
        text = _label(str(value))
        if text:
            return f"{text} {unit}".strip()
    return ""


def _blocks(model: dict[str, Any]) -> list[Block]:
    blocks: list[Block] = []
    files: list[list[str]] = []
    settings: list[list[str]] = []
    for key in ("stls", "gcodes", "slas", "otherFiles"):
        for entry in _entries(model, key):
            name = _name(entry)
            if not name:
                continue
            size = entry.get("fileSize")
            files.append([name, str(size) if type(size) is int and size >= 0 else ""])
            if key in ("gcodes", "slas"):
                cells = [
                    _name(entry.get("printer")),
                    _name(entry.get("material")),
                    _measure(entry.get("layerHeight"), "mm"),
                    _measure(entry.get("nozzleDiameter"), "mm"),
                    _measure(entry.get("weight"), "g"),
                    _measure(entry.get("usedMaterial"), "ml"),
                    _measure(entry.get("printDuration")),
                ]
                if any(cells):
                    settings.append([name, *cells])
    if files:
        blocks.append(Table("Files", ["File", "Size (bytes)"], files))
    if settings:
        blocks.append(
            Table(
                "Print settings",
                [
                    "File",
                    "Printer",
                    "Material",
                    "Layer height",
                    "Nozzle",
                    "Weight",
                    "Resin used",
                    "Print duration",
                ],
                settings,
            )
        )
    sources = {}
    for image in _entries(model, "images"):
        path = image.get("filePath")
        if isinstance(path, str) and (match := _IMAGE.fullmatch(path)):
            src = MEDIA + match[1]
            sources[src] = ImageItem(src)
    if sources:
        blocks.append(Images(list(sources.values())))
    return blocks


class PrintablesRoute:
    name = "printables"
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        parts = urlparse(url)
        if parts.hostname in {"printables.com", "www.printables.com"}:
            if match := _MODEL.fullmatch(parts.path):
                return f"{SITE}/model/{match[1]}{match[2] or ''}"
        return None

    async def run(self, ctx: RouteContext) -> RouteResult:
        match = _MODEL.fullmatch(urlparse(ctx.url).path)
        if match is None:
            return RouteResult("failed", reason="invalid model path")
        reply = await ctx.post_json(API, {"query": _QUERY, "variables": {"id": match[1]}})
        if reply.status == "blocked":
            return RouteResult("blocked", ctx.fetcher_id, reason="model API blocked")
        if reply.status != "ok" or not reply.raw:
            return RouteResult("failed", ctx.fetcher_id, reason="model API unavailable")
        try:
            payload = json.loads(reply.raw)
        except ValueError, UnicodeError:
            return RouteResult("failed", ctx.fetcher_id, reason="invalid model API response")
        data = payload.get("data") if isinstance(payload, dict) else None
        model = data.get("print") if isinstance(data, dict) else None
        if not isinstance(model, dict) or not (title := _name(model)):
            return RouteResult("failed", ctx.fetcher_id, reason="model API returned no model")

        author = _name(model.get("user"), "publicUsername")
        tags = [name for item in _entries(model, "tags") if (name := _name(item))]
        lines = [f"# {title}"]
        if author:
            lines.append(f"**Author:** {author}")
        if tags:
            lines.append(f"**Tags:** {', '.join(tags)}")
        description = model.get("description")
        if isinstance(description, str) and (markdown := to_markdown(description, SITE)):
            lines.append(markdown)
        return RouteResult(
            "ok",
            ctx.fetcher_id,
            title=title,
            markdown="\n\n".join(lines) + "\n",
            blocks=_blocks(model),
            final_url=ctx.url,
        )
