"""Read the Honest John notice linked from Drive's referral banner."""

from urllib.parse import parse_qs, urlsplit

from .. import judge
from ..engines.base import BrowserOpts
from .base import Need, RouteContext, RouteResult

_HOST = "drive.co.uk"
_NOTICE = f"https://{_HOST}/looking-for-honestjohn-welcome-to-drive"


class DriveHonestJohnRoute:
    name = "drive-honest-john"
    needs: frozenset[Need] = frozenset({"browser"})

    def target(self, url: str) -> str | None:
        parts = urlsplit(url)
        if (
            parts.scheme in {"http", "https"}
            and parts.netloc in {_HOST, f"www.{_HOST}"}
            and parts.path in {"", "/"}
            and parse_qs(parts.query).get("from") == ["hj"]
        ):
            return _NOTICE
        return None

    async def run(self, ctx: RouteContext) -> RouteResult:
        reply = await ctx.run_page(
            BrowserOpts(timeout_s=ctx.timeout_s, wait=ctx.opts.wait),
            within_route_deadline=True,
        )
        if reply.status == "blocked" or reply.cloudflare_challenge:
            reason = f"Drive blocked automated reads (HTTP {reply.http_status})"
            return RouteResult("final", ctx.browser_id, reason=reason, block=True)
        if reply.status != "ok" or reply.final_url != _NOTICE or ctx.convert is None:
            return RouteResult("failed", ctx.browser_id, reason="Drive notice unavailable")
        converted = await ctx.convert(reply.html, reply.final_url)
        verdict = judge.judge(reply, converted.markdown, reply.html, "rendered", ctx.thresholds)
        if verdict.kind == "challenge":
            return RouteResult("final", ctx.browser_id, reason="Drive challenge page", block=True)
        if verdict.kind != "ok":
            return RouteResult("failed", ctx.browser_id, reason="Drive notice did not load")
        return RouteResult(
            "ok",
            ctx.browser_id,
            converted.title,
            converted.markdown,
            list(converted.blocks),
            warnings=list(converted.warnings),
            final_url=reply.final_url,
            evidence_page=reply,
        )
