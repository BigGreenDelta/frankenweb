"""Read public Printables model details from the site's GraphQL API."""

import asyncio
import json
import re
from functools import partial
from html import escape
from typing import Any
from urllib.parse import urlparse

from ..envelope.types import Block, ImageItem, Images, PayloadItem, Table
from ..payloads import MAX_DOWNLOAD_BYTES, Candidate, Discovery, media_type
from ._html import inline, to_markdown
from .base import Need, RouteContext, RouteResult

SITE = "https://www.printables.com"
API = "https://api.printables.com/graphql/"
MEDIA = "https://media.printables.com/"
_MODEL = re.compile(r"/model/([0-9]+)(?:-[^/]+)?(/files)?/?")
_IMAGE = re.compile(r"/?(media/prints/[A-Za-z0-9_./%~-]+)")
_FILE_TYPE = {"stls": "stl", "gcodes": "gcode", "slas": "sla", "otherFiles": "other"}
_MIME = {".stl": "model/stl", ".3mf": "model/3mf", ".zip": "application/zip"}
_FILE_HOSTS = {"files.printables.com", "media.printables.com"}
_QUERY = """
query PrintablesModel($id: ID!) {
  print(id: $id) {
    name
    description
    tags { name }
    user { publicUsername }
    images { filePath }
    stls { id name fileSize }
    gcodes {
      id name fileSize layerHeight nozzleDiameter printDuration
      material { name }
      printer { name }
      weight
    }
    slas { id name fileSize layerHeight printDuration usedMaterial printer { name } }
    otherFiles { id name fileSize }
  }
}
"""
_DOWNLOAD = """
mutation GetDownloadLink($id: ID!, $printId: ID!, $fileType: DownloadFileTypeEnum!) {
  getDownloadLink(id: $id, printId: $printId, fileType: $fileType, source: model_detail) {
    ok
    output { link }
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
    for key in _FILE_TYPE:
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


async def _download(ctx: RouteContext, print_id: str, file_id: str, file_type: str) -> bytes:
    async with asyncio.timeout(ctx.timeout_s):
        reply = await ctx.post_json(
            API,
            {
                "query": _DOWNLOAD,
                "variables": {"id": file_id, "printId": print_id, "fileType": file_type},
            },
        )
        if reply.status != "ok" or not reply.raw:
            return b""
        try:
            result = json.loads(reply.raw)["data"]["getDownloadLink"]
            url = result["output"]["link"] if result["ok"] is True else ""
            parts = urlparse(url) if isinstance(url, str) else None
        except ValueError, KeyError, TypeError:
            return b""
        if not parts or parts.scheme != "https" or parts.netloc not in _FILE_HOSTS:
            return b""
        file = await ctx.get(url, raw=True, follow_redirects=False, max_bytes=MAX_DOWNLOAD_BYTES)
        media = media_type(file.content_type)
        if (
            file.http_status == 200
            and file.status == "ok"
            and media not in {"text/html", "application/json", "application/xml", "text/xml"}
        ):
            return file.raw or b""
        return b""


def _files(ctx: RouteContext, model: dict[str, Any], print_id: str) -> Discovery:
    from ..chains import RequestOpts

    # Keep only the public fetcher and pacing context alive beyond the crawl.
    public = RouteContext(
        ctx.url, ctx.timeout_s, RequestOpts(), fetcher=ctx.fetcher, pacer=ctx.pacer
    )
    candidates = []
    for key, file_type in _FILE_TYPE.items():
        for entry in _entries(model, key):
            file_id = entry.get("id")
            if not isinstance(file_id, str) or not re.fullmatch(r"[0-9]+", file_id):
                continue
            original = entry.get("name")
            if not isinstance(original, str) or not original.strip():
                continue
            basename = original.replace("\\", "/").rsplit("/", 1)[-1]
            name = re.sub(r"[^\w.() -]", "_", basename).strip(" .")
            suffix = "." + name.rpartition(".")[2].lower() if "." in name else ""
            if name in {"", "-"} or len(name.encode()) > 160:
                name = "model" + (suffix if len(suffix) <= 12 else "")
            size = entry.get("fileSize")
            size = size if type(size) is int and size >= 0 else None
            item = PayloadItem(
                "", name, "linked", _MIME.get(suffix, "application/octet-stream"), size
            )
            candidates.append(
                Candidate(
                    item,
                    ctx.url,
                    binary=True,
                    load=partial(_download, public, print_id, file_id, file_type),
                )
            )
    return Discovery(tuple(candidates))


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
            discovered=_files(ctx, model, match[1]),
        )
