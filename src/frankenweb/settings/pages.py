"""Server-rendered pages. Every value from outside goes through esc().

There is no template engine and so no autoescape: page code builds HTML only from
literal template strings and Markup that esc(), h() or the helpers here made.
"""

import datetime as dt
import html
from collections.abc import Iterable
from typing import Any

CSS = """
:root { color-scheme: dark; --bg: #0f1115; --panel: #161a20; --fg: #e3e6ea;
  --muted: #9aa3ad; --line: #2a3038; --ok: #3fb950; --bad: #f85149; --warn: #d29922;
  --accent: #6cb6ff; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
header { display: flex; flex-wrap: wrap; gap: 4px 18px; align-items: baseline;
  padding: 12px 16px; border-bottom: 1px solid var(--line); background: var(--panel); }
header strong { font-size: 17px; margin-right: 8px; }
nav a { color: var(--fg); text-decoration: none; margin-right: 14px; }
nav a.on { color: var(--accent); border-bottom: 2px solid var(--accent); }
main { padding: 16px; max-width: 1400px; }
h1 { font-size: 20px; margin: 4px 0 14px; }
h2 { font-size: 16px; margin: 22px 0 8px; color: var(--muted); }
.scroll { overflow-x: auto; border: 1px solid var(--line); border-radius: 6px; }
table { border-collapse: collapse; width: 100%; font-size: 13.5px; }
th, td { padding: 5px 9px; border-bottom: 1px solid var(--line); text-align: left;
  vertical-align: top; white-space: nowrap; }
th { color: var(--muted); font-weight: 600; background: var(--panel); }
td.wrap { white-space: normal; min-width: 14em; }
.ok { color: var(--ok); } .bad { color: var(--bad); } .warn { color: var(--warn); }
.muted { color: var(--muted); }
.banner { padding: 10px 14px; border-radius: 6px; margin: 0 0 14px;
  border: 1px solid var(--line); background: var(--panel); }
.banner.bad { border-color: var(--bad); }
.kv { display: grid; grid-template-columns: max-content 1fr; gap: 4px 16px; }
.kv dt { color: var(--muted); } .kv dd { margin: 0; }
form.inline { display: inline; margin: 0; }
button { background: var(--panel); color: var(--fg); border: 1px solid var(--line);
  border-radius: 5px; padding: 3px 10px; font: inherit; cursor: pointer; }
button:hover { border-color: var(--accent); }
ol.tried { margin: 0; padding-left: 18px; }
code { font-size: 12.5px; }
"""


class Markup(str):
    """HTML that is already safe: built only by esc(), h() and the helpers below."""


def esc(value: Any) -> Markup:
    if isinstance(value, Markup):
        return value
    if value is None:
        return Markup("")
    return Markup(html.escape(str(value), quote=True))


def h(template: str, *args: Any) -> Markup:
    """A literal template with escaped arguments: h("<b>{}</b>", user_text)."""
    return Markup(template.format(*(esc(a) for a in args)))


def join(parts: Iterable[Markup]) -> Markup:
    return Markup("".join(esc(p) for p in parts))


def when(ts: Any) -> str:
    if not isinstance(ts, int | float):
        return "" if ts is None else str(ts)
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def pct(rate: Any) -> str:
    return "" if rate is None else f"{rate * 100:.1f}%"


def table(headers: list[str], rows: Iterable[list[Any]], wrap: set[int] | None = None) -> Markup:
    wrap = wrap or set()
    head = join(h("<th>{}</th>", c) for c in headers)
    body = join(
        Markup(
            "<tr>"
            + "".join(
                h('<td class="wrap">{}</td>', cell) if i in wrap else h("<td>{}</td>", cell)
                for i, cell in enumerate(row)
            )
            + "</tr>"
        )
        for row in rows
    )
    if not body:
        body = h('<tr><td class="muted" colspan="{}">nothing yet</td></tr>', len(headers))
    return h('<div class="scroll"><table><tr>{}</tr>{}</table></div>', head, body)


def kv(pairs: list[tuple[str, Any]]) -> Markup:
    return h('<dl class="kv">{}</dl>', join(h("<dt>{}</dt><dd>{}</dd>", k, v) for k, v in pairs))


def okmark(ok: Any) -> Markup:
    if ok is True:
        return h('<span class="ok">{}</span>', "ok")
    if ok is False:
        return h('<span class="bad">{}</span>', "down")
    return h('<span class="muted">{}</span>', "unknown")


def form(action: str, label: str, csrf: str, fields: dict[str, str] | None = None) -> Markup:
    hidden = join(
        h('<input type="hidden" name="{}" value="{}">', k, v) for k, v in (fields or {}).items()
    )
    return h(
        '<form class="inline" method="post" action="{}">'
        '<input type="hidden" name="csrf" value="{}">{}<button type="submit">{}</button></form>',
        action,
        csrf,
        hidden,
        label,
    )


NAV = [("/", "Overview"), ("/engines", "Engines"), ("/usage", "Usage"), ("/calls", "Calls")]


def layout(title: str, path: str, body: Markup) -> bytes:
    nav = join(
        h('<a class="on" href="{}">{}</a>', href, name)
        if href == path
        else h('<a href="{}">{}</a>', href, name)
        for href, name in NAV
    )
    page = h(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="dark">'
        '<title>{} - frankenweb</title><link rel="stylesheet" href="/style.css"></head>'
        "<body><header><strong>frankenweb</strong><nav>{}</nav></header>"
        "<main><h1>{}</h1>{}</main></body></html>",
        title,
        nav,
        title,
        body,
    )
    return page.encode()


# --- pieces ------------------------------------------------------------------
def unreachable(err: str) -> Markup:
    return h('<div class="banner bad">The router admin API did not answer: {}</div>', err)


def live_verify_banner(lv: Any) -> Markup:
    if not isinstance(lv, dict) or lv.get("ok") is None:
        return h('<div class="banner">{}</div>', "Live generation: not verified yet.")
    if lv.get("ok"):
        return h(
            '<div class="banner"><span class="ok">{}</span> live generation {} verifies.</div>',
            "ok:",
            lv.get("generation") or "",
        )
    problems = join(h("<li>{}</li>", p) for p in lv.get("problems") or [])
    return h(
        '<div class="banner bad"><span class="bad">{}</span> live generation {} fails verify;'
        " the core stays down.<ul>{}</ul></div>",
        "live_verify failed:",
        lv.get("generation") or "",
        problems,
    )


def overview(status: dict | None, gens: dict | None, totals: dict | None, errors: list[str]):
    parts: list[Markup] = [unreachable(e) for e in errors]
    if status:
        core = status.get("core") or {}
        parts.append(live_verify_banner(status.get("live_verify")))
        parts.append(
            kv(
                [
                    ("Live generation", status.get("current") or "none"),
                    ("Previous generation", status.get("previous") or "none"),
                    ("Core", f"{core.get('state', '?')} (pid {core.get('pid')})"),
                    ("Core failed starts", core.get("failed_starts")),
                    ("Core last error", core.get("last_error") or ""),
                    ("Sessions", status.get("sessions")),
                ]
            )
        )
    if totals is not None:
        parts.append(h("<h2>{}</h2>", "Last 7 days"))
        parts.append(
            kv(
                [
                    ("Calls", totals.get("calls") or 0),
                    ("Success rate", pct(totals.get("success_rate"))),
                    ("Chars returned", totals.get("chars") or 0),
                    ("Estimated tokens", totals.get("tokens_est") or 0),
                ]
            )
        )
    if gens:
        parts.append(h("<h2>{}</h2>", "Generations"))
        rows = [
            [
                g.get("id"),
                "live" if g.get("current") else ("previous" if g.get("previous") else ""),
                when(g.get("built_at")),
            ]
            for g in reversed(gens.get("generations") or [])
        ]
        parts.append(table(["generation", "state", "built"], rows))
    return join(parts)


def engines(body: dict | None, status: dict | None, csrf: str, errors: list[str]) -> Markup:
    parts: list[Markup] = [unreachable(e) for e in errors]
    if status:
        parts.append(live_verify_banner(status.get("live_verify")))
    if body is None:
        return join(parts)
    if body.get("lock_error"):
        parts.append(h('<div class="banner bad">Lock: {}</div>', body["lock_error"]))
    health = body.get("health") or {}
    parts.append(
        kv(
            [
                ("Core", body.get("core")),
                ("Lock in use", body.get("lock") or ""),
                ("Live generation", (status or {}).get("current") or "none"),
            ]
        )
    )
    rows = []
    for e in body.get("engines") or []:
        hl = health.get(e.get("id")) if isinstance(health, dict) else None
        rows.append(
            [
                e.get("id"),
                e.get("kind"),
                e.get("group"),
                "yes" if e.get("enabled") else "no",
                e.get("update"),
                e.get("run_mode"),
                e.get("licence"),
                e.get("cost"),
                e.get("version"),
                e.get("resolved"),
                okmark(hl.get("ok")) if hl else okmark(None),
                (hl or {}).get("detail") or "",
                when((hl or {}).get("at")),
                form("/actions/check-updates", "Check for updates", csrf, {"engine": e["id"]})
                if isinstance(e.get("id"), str)
                else "",
            ]
        )
    parts.append(h("<h2>{}</h2>", "Engines"))
    parts.append(
        table(
            [
                "engine",
                "kind",
                "group",
                "enabled",
                "update rule",
                "run",
                "licence",
                "cost",
                "pin",
                "resolved",
                "health",
                "health detail",
                "checked",
                "",
            ],
            rows,
            wrap={11},
        )
    )
    parts.append(h("<h2>{}</h2>", "Generation"))
    parts.append(form("/actions/rollback", "Roll back to the previous generation", csrf))
    return join(parts)


def _group_rows(rows: list[dict], cols: list[str]) -> list[list[Any]]:
    return [
        [*(r.get(c) for c in cols), r.get("calls"), pct(r.get("success_rate")), r.get("avg_wall_s")]
        for r in rows
    ]


def usage(s: dict | None, days: int, errors: list[str]) -> Markup:
    parts: list[Markup] = [unreachable(e) for e in errors]
    choices = join(
        h('<a class="on" href="/usage?days={}">{} days</a> ', d, d)
        if d == days
        else h('<a href="/usage?days={}">{} days</a> ', d, d)
        for d in (1, 7, 30, 90, 180)
    )
    parts.append(h("<nav>{}</nav>", choices))
    if s is None:
        return join(parts)
    if s.get("db") == "missing":
        parts.append(h('<div class="banner">{}</div>', "No stats database yet: no calls so far."))
    t = s.get("totals") or {}
    parts.append(h("<h2>{}</h2>", "Totals"))
    parts.append(
        kv(
            [
                ("Calls", t.get("calls") or 0),
                ("ok", t.get("ok") or 0),
                ("Success rate", pct(t.get("success_rate"))),
                ("Chars returned", t.get("chars") or 0),
                ("Estimated tokens", t.get("tokens_est") or 0),
                ("Average wall time (s)", t.get("avg_wall_s")),
                ("Longest wall time (s)", t.get("max_wall_s")),
                ("First call", when(t.get("first_ts"))),
                ("Last call", when(t.get("last_ts"))),
            ]
        )
    )
    parts.append(h("<h2>{}</h2>", "Calls per day, tool and format"))
    parts.append(
        table(
            ["day", "tool", "format", "calls", "ok"],
            [
                [r.get("day"), r.get("tool"), r.get("format"), r.get("calls"), r.get("ok")]
                for r in s.get("per_day") or []
            ],
        )
    )
    parts.append(h("<h2>{}</h2>", "Engines tried (in-order attempts) and wins"))
    erows = [
        [
            e.get("engine") or "(no engine)",
            e.get("attempts"),
            e.get("wins"),
            pct(e.get("success_rate")),
            outcomes(e.get("outcomes")),
        ]
        for e in s.get("engines") or []
    ]
    parts.append(table(["engine", "attempts", "wins", "success rate", "outcomes"], erows, wrap={4}))
    parts.append(h("<h2>{}</h2>", "Chain steps"))
    srows = [
        [e.get("step"), e.get("attempts"), pct(e.get("success_rate")), outcomes(e.get("outcomes"))]
        for e in s.get("steps") or []
    ]
    parts.append(table(["step", "attempts", "success rate", "outcomes"], srows, wrap={3}))
    c = s.get("cache") or {}
    parts.append(h("<h2>{}</h2>", "Cache"))
    parts.append(
        kv(
            [
                ("Hits", c.get("hits") or 0),
                ("Misses", c.get("misses") or 0),
                ("Hit rate", pct(c.get("hit_rate"))),
                ("Average entry age on a hit (s)", c.get("avg_age_s")),
                ("Oldest entry served (s)", c.get("max_age_s")),
            ]
        )
    )
    parts.append(h("<h2>{}</h2>", "Cost"))
    parts.append(
        table(
            ["cost class", "calls", "credits"],
            [[r.get("cost_class"), r.get("calls"), r.get("credits")] for r in s.get("cost") or []],
        )
    )
    groups = [
        ("by_tool", "Tool", ["tool"]),
        ("by_format", "Format", ["format"]),
        ("by_status", "Status", ["status"]),
        ("by_domain", "Domain (success rate per domain)", ["domain"]),
        ("by_route", "Route", ["route"]),
        ("by_winner", "Winning engine and version", ["winner", "winner_version"]),
        ("by_generation", "Generation", ["generation"]),
        ("by_client", "Client", ["client"]),
        ("by_session", "Session (keyed hash)", ["session"]),
    ]
    for key, title, cols in groups:
        parts.append(h("<h2>{}</h2>", title))
        parts.append(
            table(
                [*cols, "calls", "success rate", "avg wall s"], _group_rows(s.get(key) or [], cols)
            )
        )
    parts.append(h("<h2>{}</h2>", "Fields the stats collect"))
    parts.append(h("<p>{}</p>", ", ".join(str(f) for f in s.get("fields") or [])))
    return join(parts)


def seconds(value: Any) -> str:
    """A duration only when there is one: never "( s)" or "None s"."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ""
    return f"{value:g} s"


def outcomes(outs: Any) -> str:
    if not isinstance(outs, dict):
        return ""
    parts = []
    for k, v in outs.items():
        v = v if isinstance(v, dict) else {}
        avg = seconds(v.get("avg_wall_s"))
        parts.append(f"{k}: {v.get('attempts')}" + (f" (avg {avg})" if avg else ""))
    return ", ".join(parts)


def attempt(t: dict) -> str:
    """One engines_tried entry: "step / engine: outcome (1.2 s)"; each part only if set."""
    step, engine = t.get("step") or "", t.get("engine") or ""
    name = f"{step} / {engine}" if step and engine and step != engine else (step or engine)
    took = seconds(t.get("wall_s"))
    return f"{name or '?'}: {t.get('outcome')}" + (f" ({took})" if took else "")


def tried(value: Any) -> Markup:
    if not isinstance(value, list):
        return esc(value)
    items = [h("<li>{}</li>", attempt(t) if isinstance(t, dict) else t) for t in value]
    return h('<ol class="tried">{}</ol>', join(items))


def calls(body: dict | None, n: int, errors: list[str]) -> Markup:
    parts: list[Markup] = [unreachable(e) for e in errors]
    choices = join(
        h('<a class="on" href="/calls?n={}">{}</a> ', k, k)
        if k == n
        else h('<a href="/calls?n={}">{}</a> ', k, k)
        for k in (20, 50, 100, 200, 500)
    )
    parts.append(h("<nav>Last {} calls: {}</nav>", n, choices))
    if body is None:
        return join(parts)
    fields = [str(f) for f in body.get("fields") or []]
    rows = []
    for r in body.get("calls") or []:
        row: list[Any] = []
        for f in fields:
            v = r.get(f)
            if f == "ts":
                v = when(v)
            elif f == "engines_tried":
                v = tried(v)
            elif f == "cache_hit":
                v = "hit" if v else "miss"
            row.append(v)
        rows.append(row)
    parts.append(table(fields, rows))
    return join(parts)


def result(action: str, code: int, answer: dict | None, err: str | None) -> Markup:
    if err:
        return unreachable(err)
    answer = answer or {}
    if answer.get("refused"):
        return h(
            '<div class="banner">Not done: {}</div><p><a href="/engines">{}</a></p>',
            answer.get("error"),
            "Back to engines",
        )
    return h(
        '<div class="banner">{} answered HTTP {}: {}</div><p><a href="/engines">{}</a></p>',
        action,
        code,
        answer.get("error") or "ok",
        "Back to engines",
    )


def error_page(code: int, message: str) -> bytes:
    return h(
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{}</title>'
        '<link rel="stylesheet" href="/style.css"></head><body><main><h1>{}</h1><p>{}</p>'
        "</main></body></html>",
        code,
        code,
        message,
    ).encode()
