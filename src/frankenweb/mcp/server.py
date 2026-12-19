"""Streamable HTTP on the public Core app, with the SDK owning the transport."""

import base64
import hashlib
import json
import os
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import mcp_types as types
import yaml
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from pydantic import HttpUrl, ValidationError
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import __version__, payloads
from ..core import Core, payload_session_prefix
from ..envelope.schema import SCHEMA_URI, envelope_schema
from .access import AccessKey
from .catalog import TOOLS, Object
from .jobs import TASKS, Context, Jobs, TaskParams, modern

SKILLS = "io.modelcontextprotocol/skills"


async def download_file(
    inventory: payloads.Inventory, scope: Scope, receive: Receive, send: Send
) -> None:
    values = Headers(scope=scope).getlist("authorization")
    token = ""
    if len(values) == 1 and re.fullmatch(r"Basic [A-Za-z0-9+/=]{1,80}", values[0], re.I):
        try:
            credential = base64.b64decode(values[0][6:], validate=True)
        except ValueError:
            credential = b""
        if re.fullmatch(rb"download:[A-Za-z0-9_-]{43}", credential):
            token = credential[9:].decode("ascii")
    download = inventory.claim(token) if token else None
    headers = {"Cache-Control": "no-store"}
    if download is None:
        await Response(status_code=404, headers=headers)(scope, receive, send)
        return

    async def chunks() -> AsyncIterator[memoryview]:
        for start in range(0, len(download.body), 256 * 1024):
            yield memoryview(download.body)[start : start + 256 * 1024]

    complete = False

    async def finish_body(message: Any) -> None:
        nonlocal complete
        await send(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            complete = True

    filename = quote(download.item.name, safe="")
    headers.update(
        {
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "Content-Length": str(len(download.body)),
            "X-Content-Type-Options": "nosniff",
        }
    )
    try:
        await StreamingResponse(chunks(), headers=headers, media_type=download.item.content_type)(
            scope, receive, finish_body
        )
    finally:
        inventory.finish(token, download, complete=complete)


class Access:
    def __init__(self, app: ASGIApp, bearer: AccessKey | None, core: Core) -> None:
        self.app = app
        self.key = bearer or AccessKey()
        self.core = core

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            if scope["method"] == "GET" and scope["path"] == payloads.DOWNLOAD_PATH:
                await download_file(self.core.payload_inventory, scope, receive, send)
                return
            headers = Headers(scope=scope)
            values = headers.getlist("authorization")
            if len(values) != 1 or not self.key.accepts(values[0].encode("latin-1")):
                await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                    scope, receive, send
                )
                return
            # Never retain the raw bearer in SDK request contexts or tasks.
            scope = dict(
                scope,
                headers=[(k, v) for k, v in scope["headers"] if k.lower() != b"authorization"],
            )
            sid = headers.get("mcp-session-id")
            if sid and scope["method"] == "DELETE" and scope["path"] == "/mcp":

                async def finish(message: Any) -> None:
                    if message["type"] == "http.response.start" and 200 <= message["status"] < 300:
                        self.core.payload_inventory.close_scope(payload_session_prefix(sid))
                    await send(message)

                await self.app(scope, receive, finish)
                return
        await self.app(scope, receive, send)


def _settings_url() -> str | None:
    url = os.environ.get("FW_SETTINGS_URL", "")
    # Reject ambiguous spellings before the browser URL parser can normalize them.
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    match = re.fullmatch(
        rf"https?://(?P<host>{label}(?:\.{label})*\.?|\[[a-f0-9:.]+\])(?::[0-9]+)?"
        r"(?:/(?:[a-z0-9._~!$&'()*+,;=:@/-]|%(?![01][0-9a-f]|7f)[0-9a-f]{2})*)?",
        url,
        re.ASCII | re.IGNORECASE,
    )
    if match is None:
        return None
    try:
        parsed = HttpUrl(url)
    except ValidationError:
        return None
    if parsed.host in {"0.0.0.0", "[::]"} or parsed.port == 0:  # noqa: S104
        return None
    # The URL parser can reinterpret octal, hexadecimal and shortened IPv4 addresses.
    if (
        parsed.host
        and parsed.host != match["host"]
        and re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", parsed.host)
    ):
        return None
    return url


def application(core: Core, routes: list[Route], bearer: AccessKey | None) -> Starlette:
    jobs = Jobs(core)
    instructions = "Read pages with crawl. See skill://web/SKILL.md for formats and paging."
    catalog = TOOLS.copy()
    settings_url = _settings_url()
    if settings_url:
        instructions += (
            "\n\nOpen the settings page in the user's browser only when asked.\n" + settings_url
        )
        crawl = catalog["crawl"]
        catalog["crawl"] = crawl.model_copy(
            update={"description": f"{crawl.description}\nSettings page {settings_url}"}
        )
    files = {SCHEMA_URI: ("Envelope", "application/schema+json", json.dumps(envelope_schema()))}
    skills = {}
    for name in ("web", "login"):
        uri = f"skill://{name}/SKILL.md"
        raw = (Path(__file__).parent / "skills" / name / "SKILL.md").read_bytes()
        text = raw.decode()
        files[uri] = (name, "text/markdown", text)
        _, frontmatter, _ = text.split("---\n", 2)
        skills[uri] = dict(
            uri=uri,
            frontmatter=yaml.safe_load(frontmatter),
            resources=[
                {
                    "uri": uri,
                    "size": len(raw),
                    "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                }
            ],
        )

    async def tools(ctx: Context, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(catalog.values()))

    async def resources(ctx: Context, params: Any) -> types.ListResourcesResult:
        return types.ListResourcesResult(
            resources=[
                types.Resource(uri=uri, name=name, mime_type=mime)
                for uri, (name, mime, _) in files.items()
            ]
        )

    async def read(
        ctx: Context, params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        if params.uri not in files:
            raise MCPError(-32002, "Unknown resource")
        _, mime, text = files[params.uri]
        return types.ReadResourceResult(
            contents=[types.TextResourceContents(uri=params.uri, mime_type=mime, text=text)]
        )

    async def skill(ctx: Context, params: types.RequestParams) -> Object:
        if not modern(ctx):
            raise MCPError(-32601, "Method unavailable")
        if ctx.method == "skills/list":
            return dict(
                resultType="complete", skills=list(skills.values()), ttlMs=0, cacheScope="private"
            )
        uri = (ctx.params or {}).get("uri")
        if not isinstance(uri, str) or uri not in skills:
            raise MCPError(-32602, "Unknown skill")
        return dict(resultType="complete", skill=skills[uri], ttlMs=0, cacheScope="private")

    server: Server[dict[str, Any]] = Server(
        "web",
        version=__version__,
        lifespan=jobs.lifespan,
        instructions=instructions,
        website_url=settings_url,
        on_list_tools=tools,
        on_list_resources=resources,
        on_read_resource=read,
    )
    server.middleware.clear()  # no tracing of client arguments
    server.extensions = {TASKS: {}, SKILLS: {}}
    server.add_request_handler("tools/call", types.CallToolRequestParams, jobs.call)
    for action in ("get", "update", "cancel"):
        server.add_request_handler("tasks/" + action, TaskParams, jobs.task)
    for action in ("list", "get"):
        server.add_request_handler("skills/" + action, types.RequestParams, skill)
    security = TransportSecuritySettings(
        allowed_hosts=["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"],
        allowed_origins=["http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"],
    )
    for host in os.environ.get("FW_MCP_ALLOWED_HOSTS", "").split(","):
        if host.strip():
            if not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", host.strip()):
                raise ValueError("Expected exact MCP host names")
            security.allowed_hosts.append(host.strip())
    app = server.streamable_http_app(custom_starlette_routes=routes, transport_security=security)
    app.add_middleware(Access, bearer=bearer, core=core)
    return app
