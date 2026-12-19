"""Request-local progress, elicitation and SEP-2663 tasks.

An input request suspends the original guard call. No replay of preceding
fetches, no approval in tool arguments, no serialized pending work.
"""

import asyncio
import json
import secrets
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import mcp_types as types
from mcp.server.context import ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from .. import cache, chains, payloads, stats
from ..core import Core, client_label, payload_session_prefix, session_label
from ..envelope import cursor
from ..envelope.render import InputError
from ..routes.aliexpress import item_id
from .catalog import TOOLS, Object, arguments
from .tools import Invocation

TASKS = "io.modelcontextprotocol/tasks"
TTL = 7200
FORM = {
    "type": "object",
    "properties": {"approve": {"type": "boolean", "title": "Allow this charge?"}},
    "required": ["approve"],
}
type Context = ServerRequestContext[Any, Any]


def modern(ctx: Context) -> bool:
    return ctx.protocol_version in MODERN_PROTOCOL_VERSIONS


def opted(ctx: Context) -> bool:
    caps = ctx.session.client_capabilities
    return bool(modern(ctx) and caps and TASKS in (caps.extensions or {}))


def long_call(name: str, args: Object) -> bool:
    if name == "crawl_site":
        return True
    if name != "crawl":
        return False
    urls = args["urls"]
    return len(urls) >= 5 or sum(bool(item_id(u)) for u in urls) >= 2


def identity(ctx: Context) -> tuple[str, str]:
    p = ctx.session.client_params
    client = f"{p.client_info.name}/{p.client_info.version}" if p else ""
    headers = ctx.request.headers if ctx.request else {}
    sid = headers.get("mcp-session-id", "")
    # Modern calls are stateless. A random capability is also required to
    # retrieve or answer any job, even with the same client and bearer.
    # One principal per launcher. Replacing the bearer restarts the
    # process and discards every pending request and task.
    return client, session_label(json.dumps([sid, client]))


def result(texts: list[str], *, error: bool = False) -> Object:
    return dict(
        resultType="complete", isError=error, content=[dict(type="text", text=t) for t in texts]
    )


def approved(answer: Any) -> chains.Decision:
    if isinstance(answer, types.ElicitResult):
        return chains.Decision(
            answer.action == "accept" and (answer.content or {}).get("approve") is True
        )
    return chains.Decision(False)


class TaskParams(types.RequestParams):
    task_id: str
    input_responses: dict[str, Any] | None = None


class Job:
    def __init__(
        self, core: Core, ctx: Context, call: stats.Call, args: Object, background: bool
    ) -> None:
        self.owner = identity(ctx)
        self.args = args
        self.background = background
        self.key = secrets.token_hex(32)
        self.created = self.updated = cache.iso(time.time())
        self.status = "working"
        self.message = ""
        self.output: Object | None = None
        self.question: Object = {}
        self.answer: asyncio.Future[chains.Decision] | None = None
        self.changed = asyncio.Event()
        self.context: Context | None = None if background else ctx
        self.modern = modern(ctx)
        self.task: asyncio.Task[None] | None = None
        self.timer: asyncio.TimerHandle | None = None
        self.inv = Invocation(core, call, self.progress)
        headers = ctx.request.headers if ctx.request else {}
        scope = headers.get("x-fw-payload-scope", "")
        peer = ctx.request.client if ctx.request else None
        self.inv.payload_owner = payload_session_prefix(
            headers.get("mcp-session-id", "")
        ) + session_label(json.dumps([self.owner, scope, peer.host if peer else ""]))
        if ctx.request is not None:
            self.inv.download_origin = payloads.download_origin(
                str(ctx.request.url), headers.get("x-forwarded-proto", "")
            )
        caps = ctx.session.client_capabilities
        if (
            caps
            and caps.elicitation
            and (caps.elicitation.form is not None or ctx.protocol_version == "2025-06-18")
        ):
            self.inv.approver = self.ask

    def transition(self, state: str) -> None:
        self.status = state
        self.updated = cache.iso(time.time())
        if state != "working":
            self.changed.set()

    async def progress(self, n: int, total: int) -> None:
        self.message = f"{n} of {total} pages"
        self.updated = cache.iso(time.time())
        ctx = self.context
        if ctx and ctx.meta and (token := ctx.meta.get("progress_token")) is not None:
            await ctx.session.send_progress_notification(
                token, n, total, self.message, related_request_id=str(ctx.request_id)
            )

    async def ask(self, prompt: str) -> chains.Decision:
        if not self.modern:
            assert self.context
            return approved(
                await self.context.session.elicit_form(
                    prompt, FORM, related_request_id=self.context.request_id
                )
            )
        key = secrets.token_hex(16)
        self.question = {
            key: dict(
                method="elicitation/create",
                params=dict(mode="form", message=prompt, requestedSchema=FORM),
            )
        }
        self.answer = asyncio.get_running_loop().create_future()
        self.transition("input_required")
        try:
            return await self.answer
        finally:
            self.question = {}
            self.answer = None
            self.transition("working")

    def respond(self, answers: Object | None) -> None:
        if (
            not answers
            or answers.keys() != self.question.keys()
            or not self.answer
            or self.answer.done()
        ):
            raise MCPError(-32602, "No matching input request")
        answer = next(iter(answers.values()))
        if isinstance(answer, dict):
            allow = (
                answer.get("action") == "accept"
                and isinstance(answer.get("content"), dict)
                and answer["content"].get("approve") is True
            )
            decision = chains.Decision(allow)
        else:
            decision = approved(answer)
        self.changed.clear()
        self.transition("working")
        self.answer.set_result(decision)

    def snapshot(self, create: bool = False) -> Object:
        if not self.inv.authorized():
            raise MCPError(-32602, "Task unavailable")
        data: Object = dict(
            taskId=self.key,
            status=self.status,
            createdAt=self.created,
            lastUpdatedAt=self.updated,
            pollIntervalMs=2000,
            ttlMs=TTL * 1000,
            resultType="task" if create else "complete",
        )
        if self.message:
            data["statusMessage"] = self.message
        if not create:
            if self.status == "input_required":
                data["inputRequests"] = self.question
            elif self.output:
                data["result"] = self.output
        return data

    async def run(self, gate: asyncio.Semaphore) -> None:
        row = self.inv.call
        try:
            if self.background:
                async with gate:
                    texts = await self.inv.read(self.args)
            else:
                texts = await self.inv.read(self.args)
            if not self.inv.authorized():
                raise cache.EntryGone
            row.status = row.status or "ok"
            row.chars = sum(map(len, texts))
            row.tokens_est = sum(
                stats.tokens_est(len(t), f)
                for t, f in zip(texts, (row.format or "json").split("+"), strict=True)
            )
            self.output = result(texts)
        except asyncio.CancelledError:
            row.status = "cancelled"
            self.transition("cancelled")
            raise
        except TimeoutError:
            row.status = "timeout"
            message = "Site crawl timed out" if row.tool == "crawl_site" else "Tool timed out"
            self.output = result([message], error=True)
        except cache.EntryGone, cursor.CursorExpired:
            row.status = "cursor_expired"
            self.output = result(["cursor expired or session changed"], error=True)
        except InputError, cursor.BadCursor:
            row.status = "bad_request"
            self.output = result(["Check the URL, session name and paging arguments"], error=True)
        except Exception:
            row.status = "error"
            self.output = result(["Tool execution failed"], error=True)
        finally:
            self.context = None
            self.inv.record()
        self.transition("completed")


class Jobs:
    def __init__(self, core: Core) -> None:
        self.core = core
        self.jobs: dict[str, Job] = {}
        self.gate = asyncio.Semaphore(4)

    def forget(self, key: str) -> None:
        if job := self.jobs.pop(key, None):
            if job.timer:
                job.timer.cancel()
            if job.task and not job.task.done():
                job.task.cancel()

    @asynccontextmanager
    async def lifespan(self, _server: Any) -> AsyncGenerator[dict[str, Any]]:
        try:
            yield {}
        finally:
            tasks = [j.task for j in self.jobs.values() if j.task]
            for key in list(self.jobs):
                self.forget(key)
            await asyncio.gather(*tasks, return_exceptions=True)

    def get(self, ctx: Context, key: str, background: bool) -> Job:
        job = self.jobs.get(key)
        if (
            not job
            or job.background != background
            or job.owner != identity(ctx)
            or not job.inv.authorized()
        ):
            raise MCPError(-32602, "Task unavailable")
        return job

    async def task(self, ctx: Context, params: TaskParams) -> Object:
        if not opted(ctx):
            raise MCPError(-32021, "Tasks capability required")
        if ctx.request and ctx.request.headers.get("mcp-name", params.task_id) != params.task_id:
            raise MCPError(-32602, "Task header mismatch")
        job = self.get(ctx, params.task_id, True)
        if ctx.method == "tasks/get":
            return job.snapshot()
        if ctx.method == "tasks/update":
            job.respond(params.input_responses)
        elif job.task and not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
        return {"resultType": "complete"}

    async def call(self, ctx: Context, params: types.CallToolRequestParams) -> Object:
        name = params.name
        client, owner = identity(ctx)
        row = stats.Call(
            tool=name if name in TOOLS else "unknown",
            generation=self.core.generation,
            client=client_label(client.replace("/", "-")),
            session=owner,
        )
        try:
            args = arguments(name, params.arguments or {})
            if params.request_state is not None:
                job = self.get(ctx, params.request_state, False)
                if job.inv.call.tool != name or job.args != args or not modern(ctx):
                    raise MCPError(-32602, "Invalid continuation")
                job.respond(params.input_responses)
                job.context = ctx
            else:
                if params.input_responses is not None or len(self.jobs) >= 128:
                    raise MCPError(-32602, "Unexpected response or server busy")
                job = Job(self.core, ctx, row, args, opted(ctx) and long_call(name, args))
                self.jobs[job.key] = job
                job.timer = asyncio.get_running_loop().call_later(TTL, self.forget, job.key)
                job.task = asyncio.create_task(job.run(self.gate))
                if job.background:
                    return job.snapshot(create=True)
                # A foreground client may abandon an input request. Once the
                # guard times out, nobody is left to run call's cleanup.
                job.task.add_done_callback(lambda _: self.forget(job.key))
        except (ValueError, MCPError) as exc:
            row.status = "bad_request"
            if self.core.recorder:
                self.core.recorder.record(row)
            if isinstance(exc, MCPError):
                raise
            return result(
                [
                    "Check arguments. Reading tools require format: markdown, json "
                    'or ["markdown", "json"].'
                ],
                error=True,
            )

        try:
            await job.changed.wait()
            if job.status == "input_required" and job.inv.authorized():
                job.context = None
                return dict(
                    resultType="input_required", inputRequests=job.question, requestState=job.key
                )
            if not job.output or not job.inv.authorized():
                raise MCPError(-32602, "Result unavailable")
            return job.output
        finally:
            if job.status != "input_required" or job.context is not None:
                self.forget(job.key)
