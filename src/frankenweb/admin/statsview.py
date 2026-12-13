"""Read-only views of stats.sqlite for the admin API and the settings site.

The database is opened with mode=ro: a page view never creates the file, never
runs the schema and never writes. A missing database reads as empty, and so does
one whose schema the recorder has not created yet.
"""

import json
import sqlite3
import time
from dataclasses import fields
from pathlib import Path
from typing import Any

from ..stats import Call

# Every field the stats collect, in the table's column order (id, ts, then the
# rest). Derived from the dataclass, so a new stats field shows up here and in the
# pages by itself; a test ties it to the real schema.
FIELDS: tuple[str, ...] = ("id", "ts", *(f.name for f in fields(Call) if f.name != "ts"))
MAX_DAYS = 366
MAX_RECENT = 500
TOP = 50


def _open(db: Path) -> sqlite3.Connection | None:
    if not db.is_file():
        return None
    conn = sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        # The recorder creates the file before the schema, on its own thread. Until
        # the calls table is there the database reads as missing. The table only
        # ever appears, so once it is seen the queries that follow see it too.
        found = conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='calls'"
        ).fetchone()
    except BaseException:
        conn.close()
        raise
    if not found:
        conn.close()
        return None
    conn.row_factory = sqlite3.Row
    return conn


def columns(db: Path) -> list[str]:
    """The columns the database really has (empty when it does not exist yet)."""
    conn = _open(db)
    if conn is None:
        return []
    try:
        return [r["name"] for r in conn.execute("PRAGMA table_info(calls)")]
    finally:
        conn.close()


def _rate(ok: int | None, n: int | None) -> float | None:
    return round((ok or 0) / n, 3) if n else None


def _rows(conn: sqlite3.Connection, sql: str, args: tuple) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, args)]


def _grouped(conn: sqlite3.Connection, cols: str, since: float, limit: int = TOP) -> list[dict]:
    rows = _rows(
        conn,
        f"SELECT {cols}, COUNT(*) AS calls, SUM(status = 'ok') AS ok, "  # noqa: S608 - fixed names
        f"ROUND(AVG(wall_s), 3) AS avg_wall_s FROM calls WHERE ts >= ? "
        f"GROUP BY {cols} ORDER BY calls DESC LIMIT ?",
        (since, limit),
    )
    for r in rows:
        r["success_rate"] = _rate(r["ok"], r["calls"])
    return rows


def _per(rows: list[dict], key: str, wins: dict) -> list[dict[str, Any]]:
    """Attempts per engine (or per step) with each outcome's count and mean wall time."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        name = r[key] if r[key] is not None else ""
        e = out.setdefault(name, {key: name, "attempts": 0, "outcomes": {}})
        if wins:
            e["wins"] = wins.get(name, 0) if name else 0
        e["attempts"] += r["attempts"]
        o = e["outcomes"].setdefault(str(r["outcome"]), {"attempts": 0, "avg_wall_s": None})
        # Merge the per-step groups of one engine: a count-weighted mean of the means.
        prev_n, prev_avg = o["attempts"], o["avg_wall_s"]
        o["attempts"] += r["attempts"]
        if r["avg_wall_s"] is not None:
            o["avg_wall_s"] = (
                r["avg_wall_s"]
                if prev_avg is None
                else round((prev_avg * prev_n + r["avg_wall_s"] * r["attempts"]) / o["attempts"], 3)
            )
    for e in out.values():
        e["success_rate"] = _rate(e["outcomes"].get("ok", {}).get("attempts"), e["attempts"])
    return list(out.values())


def empty_summary(days: int) -> dict[str, Any]:
    return {
        "days": days,
        "db": "missing",
        "fields": list(FIELDS),
        "totals": {},
        "per_day": [],
        "by_tool": [],
        "by_format": [],
        "by_status": [],
        "by_route": [],
        "by_domain": [],
        "by_winner": [],
        "by_generation": [],
        "by_client": [],
        "by_session": [],
        "engines": [],
        "steps": [],
        "cache": {},
        "cost": [],
    }


def summary(db: Path, days: int = 7, now: float | None = None) -> dict[str, Any]:
    """Aggregates over the last `days` days, covering every stats field."""
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be 1..{MAX_DAYS}")
    conn = _open(db)
    if conn is None:
        return empty_summary(days)
    since = (now or time.time()) - days * 86400
    try:
        out = empty_summary(days)
        out["db"] = "ok"
        t = conn.execute(
            "SELECT COUNT(*) AS calls, SUM(status = 'ok') AS ok, SUM(chars) AS chars, "
            "SUM(tokens_est) AS tokens_est, ROUND(AVG(wall_s), 3) AS avg_wall_s, "
            "ROUND(MAX(wall_s), 3) AS max_wall_s, MIN(ts) AS first_ts, MAX(ts) AS last_ts "
            "FROM calls WHERE ts >= ?",
            (since,),
        ).fetchone()
        out["totals"] = dict(t) | {"success_rate": _rate(t["ok"], t["calls"])}
        out["per_day"] = _rows(
            conn,
            "SELECT date(ts, 'unixepoch') AS day, tool, format, COUNT(*) AS calls, "
            "SUM(status = 'ok') AS ok FROM calls WHERE ts >= ? "
            "GROUP BY day, tool, format ORDER BY day DESC, calls DESC",
            (since,),
        )
        for key, cols in (
            ("by_tool", "tool"),
            ("by_format", "format"),
            ("by_status", "status"),
            ("by_route", "route"),
            ("by_domain", "domain"),
            ("by_winner", "winner, winner_version"),
            ("by_generation", "generation"),
            ("by_client", "client"),
            ("by_session", "session"),
        ):
            out[key] = _grouped(conn, cols, since)
        # engines_tried entries: {step, engine, outcome, wall_s} from the fetch chain;
        # older rows carry {engine, outcome} and sometimes wall_s. A missing value
        # stays None: it is never shown as a number. Only object entries count:
        # json_extract on a string entry raises "malformed JSON" and would take the
        # whole summary down.
        attempts = _rows(
            conn,
            "SELECT json_extract(j.value, '$.step') AS step, "
            "json_extract(j.value, '$.engine') AS engine, "
            "json_extract(j.value, '$.outcome') AS outcome, COUNT(*) AS attempts, "
            "ROUND(AVG(json_extract(j.value, '$.wall_s')), 3) AS avg_wall_s "
            "FROM calls, json_each(calls.engines_tried) AS j "
            "WHERE calls.ts >= ? AND json_valid(calls.engines_tried) AND j.type = 'object' "
            "GROUP BY step, engine, outcome ORDER BY step, engine, attempts DESC",
            (since,),
        )
        wins = {
            r["winner"]: r["calls"]
            for r in _rows(
                conn,
                "SELECT winner, COUNT(*) AS calls FROM calls WHERE ts >= ? GROUP BY winner",
                (since,),
            )
        }
        out["engines"] = _per(attempts, "engine", wins)
        out["steps"] = _per([r for r in attempts if r["step"] is not None], "step", {})
        c = conn.execute(
            "SELECT SUM(cache_hit) AS hits, SUM(1 - cache_hit) AS misses, "
            "ROUND(AVG(CASE WHEN cache_hit THEN cache_age_s END), 1) AS avg_age_s, "
            "ROUND(MAX(CASE WHEN cache_hit THEN cache_age_s END), 1) AS max_age_s "
            "FROM calls WHERE ts >= ?",
            (since,),
        ).fetchone()
        looked = (c["hits"] or 0) + (c["misses"] or 0)
        out["cache"] = dict(c) | {"hit_rate": _rate(c["hits"], looked)}
        out["cost"] = _rows(
            conn,
            "SELECT cost_class, COUNT(*) AS calls, ROUND(SUM(credits), 3) AS credits "
            "FROM calls WHERE ts >= ? GROUP BY cost_class ORDER BY calls DESC",
            (since,),
        )
        return out
    finally:
        conn.close()


def recent(db: Path, n: int = 50) -> list[dict[str, Any]]:
    """The last n calls with every field; engines_tried parsed when it is valid JSON."""
    if not 1 <= n <= MAX_RECENT:
        raise ValueError(f"n must be 1..{MAX_RECENT}")
    conn = _open(db)
    if conn is None:
        return []
    try:
        rows = _rows(conn, "SELECT * FROM calls ORDER BY ts DESC, id DESC LIMIT ?", (n,))
    finally:
        conn.close()
    for r in rows:
        try:
            r["engines_tried"] = json.loads(r.get("engines_tried") or "[]")
        except ValueError:
            pass  # shown as the raw text
    return rows
