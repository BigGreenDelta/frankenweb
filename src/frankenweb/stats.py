"""Usage statistics: one row per call in stats.sqlite, written off the request path.

Stored: time, tool, format, domain (host only) and route, engines tried with
outcome and latency, the winner and its version, generation, status, chars,
estimated tokens, cache hit and entry age, cost, client (a short [a-z0-9._-] label,
else "other"), session (a keyed hash per core process), and for valid corpus
case requests, a hash of the request nonce. Raw session ids and nonces are omitted.
Never stored: page content, cookies or other session data, full URLs, queries.
"""

import json
import queue
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    tool TEXT NOT NULL,
    format TEXT,
    domain TEXT,
    route TEXT,
    engines_tried TEXT,
    winner TEXT,
    winner_version TEXT,
    generation TEXT,
    status TEXT,
    chars INTEGER,
    tokens_est INTEGER,
    cache_hit INTEGER,
    cache_age_s REAL,
    cost_class TEXT,
    credits REAL,
    client TEXT,
    session TEXT,
    wall_s REAL
);
CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""
# PRAGMA user_version of stats.sqlite.
#   0/1 (S1): [{"engine", "outcome"}], outcome one of ok, blocked, not_found, error.
#   2 (S2.1): [{"step", "engine", "outcome", "wall_s"}], one entry per chain step in
#     the order it ran; engine is "" for a step skipped before any engine ran;
#     outcome is a judge outcome (chains.Attempt). Bad requests are rows with status
#     "bad_request".
#   3: nullable corpus_request_id column and a partial lookup index.
# A database older than 2 gets meta "engines_tried_v2_from" = the time it moved to 2:
# rows before that time have the S1 shape.
SCHEMA_VERSION = 3
DEFAULT_RETENTION_DAYS = 180
# Characters per token by output format, to be calibrated against a real tokenizer.
CHARS_PER_TOKEN = {"markdown": 3.5, "json": 3.0}


def domain_of(url: str) -> str:
    """Host only: never the path or the query."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def tokens_est(chars: int, fmt: str) -> int:
    return int(round(chars / CHARS_PER_TOKEN.get(fmt, 3.5)))


@dataclass
class Call:
    tool: str
    format: str = ""
    domain: str = ""
    route: str = ""
    engines_tried: list[dict[str, Any]] = field(default_factory=list)
    winner: str = ""
    winner_version: str = ""
    generation: str = ""
    status: str = ""
    chars: int = 0
    tokens_est: int = 0
    cache_hit: bool = False
    cache_age_s: float | None = None
    cost_class: str = "free"
    credits: float = 0.0
    client: str = ""
    session: str = ""
    wall_s: float = 0.0
    ts: float = field(default_factory=time.time)
    corpus_request_id: str | None = None


def connect(db: Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Upgrade stats atomically, including when multiple processes open it."""
    (version,) = conn.execute("PRAGMA user_version").fetchone()
    if version >= SCHEMA_VERSION:
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        (version,) = conn.execute("PRAGMA user_version").fetchone()
        if version >= SCHEMA_VERSION:
            return
        if version < 2 and conn.execute("SELECT 1 FROM calls LIMIT 1").fetchone() is not None:
            conn.execute(
                "INSERT OR IGNORE INTO meta VALUES ('engines_tried_v2_from', ?)",
                (str(time.time()),),
            )
        conn.execute("ALTER TABLE calls ADD COLUMN corpus_request_id TEXT")
        # Retain duplicate evidence so consumers can reject ambiguous matches.
        conn.execute(
            "CREATE INDEX calls_corpus_request_id ON calls(corpus_request_id) "
            "WHERE corpus_request_id IS NOT NULL"
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION:d}")


def insert(conn: sqlite3.Connection, call: Call) -> None:
    row = asdict(call)
    row["engines_tried"] = json.dumps(row["engines_tried"], separators=(",", ":"))
    row["cache_hit"] = int(row["cache_hit"])
    cols = ", ".join(row)
    conn.execute(
        f"INSERT INTO calls ({cols}) VALUES ({', '.join('?' * len(row))})",  # noqa: S608
        list(row.values()),
    )
    conn.commit()


def prune(conn: sqlite3.Connection, retention_days: int, now: float | None = None) -> int:
    cutoff = (now or time.time()) - retention_days * 86400
    n = conn.execute("DELETE FROM calls WHERE ts < ?", (cutoff,)).rowcount
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('last_prune', ?)", (str(now or time.time()),))
    conn.commit()
    conn.execute("VACUUM")
    return n


class Recorder:
    """Background writer: record() never blocks a request on the database."""

    def __init__(self, db: Path, retention_days: int = DEFAULT_RETENTION_DAYS) -> None:
        self.db = db
        self.retention_days = retention_days
        self._q: queue.Queue[Call | None] = queue.Queue(maxsize=10000)
        self._thread = threading.Thread(target=self._loop, name="stats", daemon=True)
        self._thread.start()

    def record(self, call: Call) -> None:
        try:
            self._q.put_nowait(call)
        except queue.Full:
            pass  # stats must never slow down or fail a call

    def close(self) -> None:
        self._q.put(None)
        self._thread.join(timeout=10)

    def _loop(self) -> None:
        conn = connect(self.db)
        next_prune = 0.0
        while True:
            try:
                item = self._q.get(timeout=60)
            except queue.Empty:
                item = ...
            if item is None:
                conn.close()
                return
            if isinstance(item, Call):
                try:
                    insert(conn, item)
                except sqlite3.Error:
                    pass
            if time.time() >= next_prune:
                try:
                    prune(conn, self.retention_days)
                except sqlite3.Error:
                    pass
                next_prune = time.time() + 86400


def summary(db: Path, days: int = 7) -> dict[str, Any]:
    conn = connect(db)
    since = time.time() - days * 86400
    q = conn.execute
    out: dict[str, Any] = {
        "days": days,
        "calls": q("SELECT COUNT(*) FROM calls WHERE ts >= ?", (since,)).fetchone()[0],
    }
    for col in ("tool", "status", "domain", "winner", "format"):
        rows = q(
            f"SELECT {col}, COUNT(*), ROUND(AVG(wall_s), 2) FROM calls "  # noqa: S608
            f"WHERE ts >= ? GROUP BY {col} ORDER BY 2 DESC LIMIT 20",
            (since,),
        ).fetchall()
        out[f"by_{col}"] = [{col: r[0], "calls": r[1], "avg_wall_s": r[2]} for r in rows]
    hits = q(
        "SELECT SUM(cache_hit), SUM(chars), SUM(tokens_est) FROM calls WHERE ts >= ?", (since,)
    ).fetchone()
    out["cache_hits"], out["chars"], out["tokens_est"] = (hits[0] or 0, hits[1] or 0, hits[2] or 0)
    conn.close()
    return out


def recent(db: Path, n: int = 20) -> list[dict[str, Any]]:
    conn = connect(db)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM calls ORDER BY ts DESC LIMIT ?", (n,))]
    conn.close()
    for r in rows:
        r["engines_tried"] = json.loads(r["engines_tried"] or "[]")
    return rows
