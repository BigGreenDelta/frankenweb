"""The core child: engines of the live generation behind a small HTTP API.

Public port: GET /health, POST /v0/fetch.
core.sock (unix, inside the container only): the same plus /v0/status,
/v0/secrets and /v0/sessions. S2 puts the MCP server "web" on top.

Every call is rendered in the format the caller names and recorded as one
row in stats.sqlite.
"""

import argparse
import asyncio
import datetime as dt
import importlib
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from . import hardening, store
from .engines.base import EngineContext, EngineReply, Fetcher, FetchOpts, MainContent
from .paths import Paths, resolve
from .secrets import OpError, SessionLocked, TokenHolder
from .stats import Call, Recorder, domain_of, tokens_est

LOG = logging.getLogger("frankenweb.core")
FORMATS = ("markdown", "json")
FRONT_MATTER_KEYS = (
    "url",
    "final_url",
    "title",
    "status",
    "engine",
    "fetched_at",
    "chars",
    "chars_total",
    "truncated",
    "warnings",
)


class InputError(ValueError):
    pass


def parse_format(value: Any) -> list[str]:
    """Required: "markdown", "json", or both as a list. No default."""
    choices = 'format is required: "markdown", "json", or ["markdown", "json"]'
    if value is None:
        raise InputError(choices)
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not items or any(i not in FORMATS for i in items):
        raise InputError(choices)
    return list(dict.fromkeys(items))


def cut(markdown: str, max_chars: int | None) -> tuple[str, bool]:
    """Cut at a block boundary (blank line) at or before max_chars."""
    if not max_chars or len(markdown) <= max_chars:
        return markdown, False
    head = markdown[:max_chars]
    at = head.rfind("\n\n")
    return (head[:at] if at > max_chars // 2 else head).rstrip() + "\n", True


def render(envelope: dict[str, Any], formats: list[str]) -> list[str]:
    blocks = []
    for f in formats:
        if f == "markdown":
            meta = {k: envelope.get(k) for k in FRONT_MATTER_KEYS}
            lines = ["---"] + [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in meta.items()]
            blocks.append("\n".join(lines) + "\n---\n\n" + envelope.get("markdown", ""))
        else:
            blocks.append(json.dumps(envelope, ensure_ascii=False))
    return blocks


@dataclass
class Core:
    paths: Paths
    generation: str
    tokens: TokenHolder
    recorder: Recorder | None
    fetchers: list[Any] = field(default_factory=list)
    main_content: Any = None
    health: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def load(
        cls, paths: Paths, generation: str, tokens: TokenHolder, recorder: Recorder | None
    ) -> Core:
        core = cls(paths, generation, tokens, recorder)
        doc = store.resolved(paths, generation)
        for eid, e in sorted(doc["engines"].items()):
            if e.get("run_mode") != "inproc" or not e.get("entry"):
                continue
            mod_name, _, cls_name = e["entry"].partition(":")
            engine_cls = getattr(importlib.import_module(mod_name), cls_name)
            version = e["resolved"].split("==")[-1]
            engine = engine_cls(EngineContext(eid, version, e))
            if isinstance(engine, Fetcher):
                core.fetchers.append(engine)
            elif isinstance(engine, MainContent) and core.main_content is None:
                core.main_content = engine
        return core

    async def start(self) -> None:
        for e in [*self.fetchers, self.main_content]:
            if e is not None:
                await e.start()

    async def check_health(self) -> None:
        for e in [*self.fetchers, self.main_content]:
            if e is None:
                continue
            try:
                h = await e.health()
                self.health[e.id] = {"ok": h.ok, "detail": h.detail, "at": time.time()}
            except Exception as exc:  # noqa: BLE001
                self.health[e.id] = {"ok": False, "detail": type(exc).__name__, "at": time.time()}

    async def fetch(self, url: str, timeout_s: float = 15.0) -> dict[str, Any]:
        started = time.monotonic()
        tried: list[dict[str, Any]] = []
        reply: EngineReply | None = None
        winner = None
        for eng in self.fetchers:
            if self.health.get(eng.id, {}).get("ok") is False:
                tried.append({"engine": eng.id, "outcome": "down", "wall_s": 0})
                continue
            r = await eng.fetch(url, FetchOpts(timeout_s=timeout_s))
            tried.append(
                {
                    "engine": eng.id,
                    "outcome": r.status if r.status != "failed" else "error",
                    "wall_s": round(r.wall_s, 3),
                }
            )
            reply = r
            if r.status in ("ok", "not_found"):
                winner = eng
                break
        envelope: dict[str, Any] = {
            "url": url,
            "final_url": reply.final_url if reply else url,
            "title": "",
            "status": "error",
            "engine": None,
            "content_type": reply.content_type if reply else "",
            "fetched_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "from_cache": False,
            "chars": 0,
            "chars_total": 0,
            "truncated": False,
            "next_cursor": None,
            "cost": {"class": "free", "wall_s": 0.0, "credits": 0},
            "tiers_tried": [f"{t['engine']}: {t['outcome']}" for t in tried],
            "warnings": [] if self.tokens.loaded else ["session locked"],
            "markdown": "",
            "blocks": [],
        }
        if reply is not None and winner is not None:
            envelope["engine"] = {
                "id": winner.id,
                "version": winner.version,
                "generation": self.generation,
            }
            if reply.html and self.main_content is not None:
                title, md = self.main_content.to_markdown(reply.html, reply.final_url)
                envelope.update(title=title, markdown=md)
            elif reply.markdown:
                envelope["markdown"] = reply.markdown
            elif reply.raw is not None:
                envelope["warnings"].append("binary content: no document parser yet")
            envelope["status"] = "ok" if reply.status == "ok" else "error"
            if envelope["status"] == "ok" and len(envelope["markdown"]) < 400:
                envelope["warnings"].append("short page")
        elif reply is not None:
            envelope["status"] = "blocked" if reply.status == "blocked" else "error"
            if reply.error:
                envelope["warnings"].append(reply.error)
        envelope["cost"]["wall_s"] = round(time.monotonic() - started, 3)
        envelope["chars_total"] = envelope["chars"] = len(envelope["markdown"])
        return envelope


def make_app(core: Core, admin: bool):
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def health(_req: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "generation": core.generation})

    async def fetch(req: Request) -> JSONResponse:
        try:
            body = await req.json()
        except json.JSONDecodeError, ValueError:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        call = Call(
            tool="fetch",
            generation=core.generation,
            client=req.headers.get("x-fw-client", "")[:80],
            session=req.headers.get("mcp-session-id", "")[:80],
        )
        try:
            formats = parse_format(body.get("format"))
            url = body.get("url")
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                raise InputError("url must be an http(s) URL")
            max_chars = body.get("max_chars")
            if max_chars is not None and (not isinstance(max_chars, int) or max_chars < 1):
                raise InputError("max_chars must be a positive integer")
        except InputError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        call.format = "+".join(formats)
        call.domain = domain_of(url)
        env = await core.fetch(url, float(body.get("timeout", 15)))
        env["markdown"], env["truncated"] = cut(env["markdown"], max_chars)
        env["chars"] = len(env["markdown"])
        blocks = render(env, formats)
        call.engines_tried = [
            {"engine": t.split(": ")[0], "outcome": t.split(": ")[1]} for t in env["tiers_tried"]
        ]
        if env["engine"]:
            call.winner, call.winner_version = env["engine"]["id"], env["engine"]["version"]
        call.status = env["status"]
        call.chars = sum(len(b) for b in blocks)
        call.tokens_est = sum(tokens_est(len(b), f) for b, f in zip(blocks, formats, strict=True))
        call.wall_s = env["cost"]["wall_s"]
        if core.recorder:
            core.recorder.record(call)
        return JSONResponse({"blocks": blocks, "formats": formats})

    routes = [Route("/health", health), Route("/v0/fetch", fetch, methods=["POST"])]

    if admin:

        async def status(_req: Request) -> JSONResponse:
            return JSONResponse(
                {
                    "generation": core.generation,
                    "fetchers": [e.id for e in core.fetchers],
                    "main_content": core.main_content.id if core.main_content else None,
                    "health": core.health,
                    "sessions": "unlocked" if core.tokens.loaded else "locked",
                }
            )

        async def secrets(_req: Request) -> JSONResponse:
            try:
                who = await asyncio.to_thread(core.tokens.whoami)
                return JSONResponse({"sessions": "unlocked", "op_whoami": who})
            except SessionLocked as exc:
                return JSONResponse({"sessions": "locked", "error": str(exc)})
            except OpError as exc:
                return JSONResponse({"sessions": "unlocked", "error": str(exc)})

        async def sessions(_req: Request) -> JSONResponse:
            out = []
            for site, ref in configured_sessions().items():
                item: dict[str, Any] = {"site": site, "ref": ref}
                try:
                    raw = await asyncio.to_thread(core.tokens.read, ref)
                    item.update(readable=True, **cookie_summary(raw))
                except (SessionLocked, OpError) as exc:
                    item.update(readable=False, error=str(exc))
                out.append(item)
            return JSONResponse({"sessions": out})

        routes += [
            Route("/v0/status", status),
            Route("/v0/secrets", secrets),
            Route("/v0/sessions", sessions),
        ]
    return Starlette(routes=routes)


def configured_sessions() -> dict[str, str]:
    """SITE_SESSIONS: site=op://... pairs. The references are not secrets."""
    out = {}
    for part in os.environ.get("SITE_SESSIONS", "").replace(";", ",").split(","):
        name, sep, ref = part.partition("=")
        if sep and ref.strip().startswith("op://"):
            out[name.strip().lower()] = ref.strip()
    return out


def cookie_summary(raw: bytes) -> dict[str, Any]:
    """Counts only, never a value: how many cookies, on how many domains."""
    try:
        cookies = json.loads(raw).get("cookies", [])
    except json.JSONDecodeError, AttributeError:
        return {"cookies": 0, "note": "not a storage_state JSON"}
    return {"cookies": len(cookies), "domains": len({c.get("domain", "") for c in cookies})}


async def serve(paths: Paths, host: str, port: int, generation: str) -> None:
    import uvicorn

    tokens = TokenHolder()
    fd = os.environ.get("FW_TOKEN_FD")
    if fd:
        os.set_inheritable(int(fd), False)  # no child of the core may read later frames
        tokens.follow(int(fd))
    retention = int(os.environ.get("FW_STATS_RETENTION_DAYS", "180"))
    recorder = Recorder(paths.stats_db, retention)
    core = Core.load(paths, generation, tokens, recorder)
    await core.start()
    asyncio.get_running_loop().create_task(core.check_health())
    paths.run.mkdir(parents=True, exist_ok=True)
    paths.core_sock.unlink(missing_ok=True)
    public = uvicorn.Server(
        uvicorn.Config(
            make_app(core, admin=False), host=host, port=port, log_level="warning", access_log=False
        )
    )
    admin = uvicorn.Server(
        uvicorn.Config(
            make_app(core, admin=True),
            uds=str(paths.core_sock),
            log_level="warning",
            access_log=False,
        )
    )
    LOG.info("core of generation %s on %s:%s", generation, host, port)
    try:
        await asyncio.gather(public.serve(), admin.serve())
    finally:
        recorder.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="frankenweb.core")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9555)
    ap.add_argument("--generation", required=True)
    args = ap.parse_args(argv)
    hardening.no_dumps()  # the token lives in this process
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr
    )
    asyncio.run(serve(resolve(), args.host, args.port, args.generation))
    return 0


if __name__ == "__main__":
    sys.exit(main())
