"""Streamable HTTP on the public Core app, with the SDK owning the transport."""

import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
from typing import Any

import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import __version__
from ..core import Core
from ..envelope.schema import SCHEMA_URI, envelope_schema
from ..secrets import clean_token, read_frame
from .catalog import TOOLS, Object
from .jobs import TASKS, Context, Jobs, TaskParams, modern

SKILLS = "io.modelcontextprotocol/skills"


def bearer_from_pipe() -> bytes | None:
    if "MCP_BEARER_TOKEN" in os.environ:
        raise ValueError("Supply the bearer by pipe through FW_MCP_BEARER_FD")
    if raw := os.environ.get("FW_MCP_BEARER_FD"):
        fd = int(raw)
        try:
            return clean_token(read_frame(fd) or b"")
        finally:
            os.close(fd)
    return None


class Access:
    def __init__(self, app: ASGIApp, bearer: bytes | None) -> None:
        self.app = app
        self.expected = b"Bearer " + clean_token(bearer) if bearer is not None else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            if self.expected:
                values = Headers(scope=scope).getlist("authorization")
                if len(values) != 1 or not hmac.compare_digest(
                    values[0].encode("latin-1"), self.expected
                ):
                    await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                        scope, receive, send
                    )
                    return
            elif scope["path"].rstrip("/") == "/mcp":
                try:
                    local = ipaddress.ip_address((scope.get("client") or ("",))[0]).is_loopback
                except ValueError:
                    local = False
                if not local:
                    await Response(status_code=403)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def application(core: Core, routes: list[Route], bearer: bytes | None) -> Starlette:
    jobs = Jobs(core)
    files = {SCHEMA_URI: ("Envelope", "application/schema+json", json.dumps(envelope_schema()))}
    skills = {}
    for name in ("web", "login"):
        uri = f"skill://{name}/SKILL.md"
        raw = (Path(__file__).parent / "skills" / name / "SKILL.md").read_bytes()
        files[uri] = (name, "text/markdown", raw.decode())
        front = dict(
            line.split(": ", 1) for line in raw.decode().split("---")[1].strip().splitlines()
        )
        skills[uri] = dict(
            uri=uri,
            frontmatter=front,
            resources=[
                {
                    "uri": uri,
                    "size": len(raw),
                    "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                }
            ],
        )

    async def tools(ctx: Context, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(TOOLS.values()))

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
            return dict(resultType="complete", skills=list(skills.values()))
        uri = (ctx.params or {}).get("uri")
        if not isinstance(uri, str) or uri not in skills:
            raise MCPError(-32602, "Unknown skill")
        return dict(resultType="complete", skill=skills[uri])

    server: Server[dict[str, Any]] = Server(
        "web",
        version=__version__,
        lifespan=jobs.lifespan,
        instructions="Read pages with crawl. See skill://web/SKILL.md for formats and paging.",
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
    app = server.streamable_http_app(custom_starlette_routes=routes, transport_security=security)
    app.add_middleware(Access, bearer=bearer)
    return app
