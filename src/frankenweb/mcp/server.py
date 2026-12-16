"""Streamable HTTP on the public Core app, with the SDK owning the transport."""

import hashlib
import json
import os
import re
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
from ..core import Core, payload_session_prefix
from ..envelope.schema import SCHEMA_URI, envelope_schema
from .access import AccessKey
from .catalog import TOOLS, Object
from .jobs import TASKS, Context, Jobs, TaskParams, modern

SKILLS = "io.modelcontextprotocol/skills"


class Access:
    def __init__(self, app: ASGIApp, bearer: AccessKey | None, core: Core) -> None:
        self.app = app
        self.key = bearer or AccessKey()
        self.core = core

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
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


def application(core: Core, routes: list[Route], bearer: AccessKey | None) -> Starlette:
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
    for host in os.environ.get("FW_MCP_ALLOWED_HOSTS", "").split(","):
        if host.strip():
            if not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", host.strip()):
                raise ValueError("Expected exact MCP host names")
            security.allowed_hosts.append(host.strip())
    app = server.streamable_http_app(custom_starlette_routes=routes, transport_security=security)
    app.add_middleware(Access, bearer=bearer, core=core)
    return app
