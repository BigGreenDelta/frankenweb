import time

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

    import sqlite3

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
    assert conn.execute("PRAGMA user_version").fetchone() == (2,)
    (since,) = conn.execute("SELECT v FROM meta WHERE k = 'engines_tried_v2_from'").fetchone()
    assert float(since) >= before
    conn.close()
    conn = stats.connect(old)  # a second open keeps the first boundary
    assert conn.execute("SELECT v FROM meta WHERE k = 'engines_tried_v2_from'").fetchone() == (
        since,
    )
    conn.close()
