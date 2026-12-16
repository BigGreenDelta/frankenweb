import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from frankenweb import stats


def test_domain_only():
    assert stats.domain_of("https://Www.Example.com/a/b?q=secret#x") == "www.example.com"
    assert stats.domain_of("not a url") == ""


def test_insert_summary_recent_prune(tmp_path):
    db = tmp_path / "stats.sqlite"
    conn = stats.connect(db)
    old = stats.Call(tool="fetch", domain="a.com", status="ok", ts=time.time() - 400 * 86400)
    new = stats.Call(
        tool="fetch",
        format="markdown",
        domain="b.com",
        status="ok",
        chars=10,
        tokens_est=3,
        engines_tried=[{"engine": "x", "outcome": "ok"}],
    )
    stats.insert(conn, old)
    stats.insert(conn, new)
    assert stats.prune(conn, 180) == 1
    conn.close()
    s = stats.summary(db, 7)
    assert s["calls"] == 1 and s["by_domain"][0]["domain"] == "b.com"
    rows = stats.recent(db, 5)
    assert rows[0]["engines_tried"] == [{"engine": "x", "outcome": "ok"}]
    # the schema has no column that could hold a URL path, page content or a query
    cols = {r[1] for r in stats.connect(db).execute("PRAGMA table_info(calls)")}
    assert not cols & {"url", "path", "query", "content", "markdown", "cookies"}


def test_recorder_writes_off_the_request_path(tmp_path):
    db = tmp_path / "s.sqlite"
    rec = stats.Recorder(db, retention_days=30)
    rec.record(stats.Call(tool="fetch", domain="c.com"))
    rec.close()
    assert stats.summary(db)["calls"] == 1


def test_tokens_estimate():
    assert stats.tokens_est(350, "markdown") == 100
    assert stats.tokens_est(300, "json") == 100


def test_schema_version_and_the_s1_boundary(tmp_path):
    """N5: a new database is stamped; an S1 database records when rows changed shape."""
    fresh = stats.connect(tmp_path / "new.sqlite")
    assert fresh.execute("PRAGMA user_version").fetchone() == (stats.SCHEMA_VERSION,)
    assert fresh.execute("SELECT v FROM meta WHERE k = 'engines_tried_v2_from'").fetchone() is None
    fresh.close()

    old = tmp_path / "s1.sqlite"
    conn = sqlite3.connect(old)
    conn.executescript(stats.SCHEMA)
    conn.execute(
        "INSERT INTO calls (ts, tool, engines_tried) VALUES (1.0, 'fetch', ?)",
        ('[{"engine":"http","outcome":"ok"}]',),
    )
    conn.commit()
    conn.close()
    before = time.time()
    conn = stats.connect(old)
    assert conn.execute("PRAGMA user_version").fetchone() == (stats.SCHEMA_VERSION,)
    (since,) = conn.execute("SELECT v FROM meta WHERE k = 'engines_tried_v2_from'").fetchone()
    assert float(since) >= before
    conn.close()
    conn = stats.connect(old)  # a second open keeps the first boundary
    assert conn.execute("SELECT v FROM meta WHERE k = 'engines_tried_v2_from'").fetchone() == (
        since,
    )
    conn.close()


def test_corpus_column_migrates_v2_and_preserves_old_writers(tmp_path: Path) -> None:
    db = tmp_path / "stats.sqlite"
    with closing(sqlite3.connect(db)) as legacy:
        legacy.executescript(stats.SCHEMA)
        legacy.execute("PRAGMA journal_mode=WAL")
        legacy.execute("PRAGMA user_version=2")
        legacy.execute("INSERT INTO calls (ts, tool, client) VALUES (1, 'crawl', 'corpus')")
        legacy.commit()

        def open_stats() -> int:
            with closing(stats.connect(db)) as conn:
                return conn.execute("PRAGMA user_version").fetchone()[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            opens = [pool.submit(open_stats) for _ in range(2)]
            assert [result.result() for result in opens] == [stats.SCHEMA_VERSION] * 2

        legacy.execute("INSERT INTO calls (ts, tool, client) VALUES (2, 'crawl', 'corpus')")
        legacy.commit()
        assert legacy.execute("SELECT ts, tool FROM calls ORDER BY id").fetchall() == [
            (1, "crawl"),
            (2, "crawl"),
        ]

    with closing(stats.connect(db)) as conn:
        assert conn.execute("SELECT corpus_request_id FROM calls ORDER BY id").fetchall() == [
            (None,),
            (None,),
        ]
        request_id = "a" * 64
        for _ in range(2):
            stats.insert(
                conn, stats.Call(tool="crawl", client="corpus", corpus_request_id=request_id)
            )
        lookup = "SELECT id FROM calls WHERE corpus_request_id = ?"
        assert conn.execute(lookup, (request_id,)).fetchall() == [(3,), (4,)]
        assert (
            "calls_corpus_request_id"
            in conn.execute(
                f"EXPLAIN QUERY PLAN {lookup}",
                (request_id,),  # noqa: S608
            ).fetchone()[3]
        )
