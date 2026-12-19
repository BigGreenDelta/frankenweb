"""Exercise public HTTP routes through the bearer middleware in ASGI tests."""

from starlette.types import ASGIApp, Receive, Scope, Send

from frankenweb.core import Core, make_app
from frankenweb.mcp.access import AccessKey, verifier


def authenticated(core: Core) -> ASGIApp:
    app = make_app(core, False, bearer=AccessKey(verifier(b"synthetic")))

    async def invoke(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != "/v0/download":
            scope = dict(
                scope, headers=[*scope["headers"], (b"authorization", b"Bearer synthetic")]
            )
        await app(scope, receive, send)

    return invoke
