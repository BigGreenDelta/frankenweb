"""Exercise the generation, Core and supervisor together, with no external URLs."""

import asyncio
import json
import os
import shutil
import socket
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from frankenweb import cache, chains, config, documents, stats, supervisor
from frankenweb.core import Core
from frankenweb.corpus import load, runner
from frankenweb.corpus.probe import probe
from frankenweb.corpus.score import failures
from frankenweb.documents import DocumentServer
from frankenweb.engines.base import EngineContext, EngineReply, FetchOpts, Health
from frankenweb.envelope.types import EngineRef, Table
from frankenweb.kinds import cargo
from frankenweb.paths import Paths
from frankenweb.secrets import TokenHolder
from frankenweb.util import sha256_file, tree_sha256
from frankenweb.workers.client import WorkerSpec
from frankenweb.workers.engine import WorkerEngine

ROOT = Path(__file__).parents[2]
BIN = os.environ.get("FIRECRAWL_LOCAL_TEST_BIN", "")
# A real Docling child converts the document. Alone it takes 2 to 3 s, but on a CPU
# shared with a full `pytest -n auto` run it can pass the 15 s default deadline
# ("docs: error (document deadline)"), so these fetches get a wide fixed margin.
DOCLING_DEADLINE_S = 120.0
CELLS = [
    "Facility / Activity",
    "Identify the hazards",
    "",
    "Who/what may be harmed",
    "Risk likelihood",
    "Severity of harm",
    "Overall risk",
    "Existing control measures",
    "Recommendations/ further action required",
]


@pytest.fixture
def runtime(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> Paths:
    for name in ("FIRECRAWL_API_KEY", "SITE_SESSIONS", "FETCH_TIERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FW_UNSAFE_SAME_UID_OP", "1")
    monkeypatch.setenv("PLAYWRIGHT_NODEJS_PATH", "")
    monkeypatch.setenv("PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD", "1")
    return replace(paths, defaults=ROOT)


def load_core(
    paths: Paths,
    binary: Path | None = None,
    *,
    staging: bool = False,
    primary: bool = False,
    changes: dict[str, str] | None = None,
) -> Core:
    generation = "candidate" if staging else "sample"
    folder = paths.gen_dir / generation
    folder.mkdir(parents=True)
    entry = dict(
        kind="cargo", run_mode="server", entry=cargo.ENTRY, resolved=cargo.RESOLVED, cost="free"
    )
    if binary:
        source = paths.local / cargo.NAME
        source.mkdir(exist_ok=True)
        shutil.copyfile(binary, source / cargo.NAME)
        entry.update(cargo.install(paths, folder, folder, sha256_file(binary)))
    entry.update(changes or {})
    cfg = config.load(paths)
    converter = cfg.spec("html-to-markdown")
    http = cfg.spec("scrapling-http")
    engines = {
        cargo.NAME: entry,
        http.id: {
            "cost": "free",
            "run_mode": "inproc",
            "entry": http.table["entry"],
            "resolved": http.table["version"],
        },
        converter.id: {
            "cost": "free",
            "run_mode": "inproc",
            "entry": converter.table["entry"],
            "resolved": converter.table["version"],
        },
    }
    if primary:
        spec = cfg.spec("docling")
        engines["docling"] = {
            "kind": "pypi",
            "group": "core",
            "cost": "free",
            "run_mode": "inproc",
            "entry": spec.table["entry"],
            "resolved": "docling-slim" + spec.table["version"],
        }
    (folder / "resolved.json").write_text(json.dumps({"engines": engines}))
    return Core.load(paths, generation, TokenHolder(), None, staging=staging)


@pytest.mark.parametrize(
    "change",
    [
        {"resolved": "firecrawl-local 0.2.0"},
        {"cost": "paid"},
        {"run_mode": "inproc"},
        {"entry": "other:Engine"},
        {"path": "/elsewhere"},
        {"tree_sha256": ""},
    ],
)
def test_refuse_mismatched_server(runtime: Paths, change: dict[str, str]) -> None:
    core = load_core(runtime, Path(__file__), changes=change)
    assert cargo.NAME not in core.slots
    assert core.health[cargo.NAME]["ok"] is False


@pytest.mark.parametrize("key", [None, "", "fixture"])
def test_missing_or_key_stays_off(
    runtime: Paths, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    if key is not None:
        monkeypatch.setenv("FIRECRAWL_API_KEY", key)
    core = load_core(runtime, Path(__file__) if key is not None else None)
    assert cargo.NAME not in core.slots
    assert core.health[cargo.NAME]["ok"] is False
    env, _ = asyncio.run(core.fetch_envelope("https://example.invalid/a.pdf"))
    assert env.tiers_tried == ["docs: skipped (engine not loaded)"] * 2
    assert not core.health["docling"]["ok"]


def test_launch_rechecks_inputs(runtime: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    core = load_core(runtime, Path(__file__))
    server = core.slots[cargo.NAME].engine
    assert isinstance(server, DocumentServer)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "")
    with pytest.raises(OSError, match="cloud key"):
        server.child.make_argv()
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    (server.directory / cargo.NAME).write_bytes(b"changed")
    with pytest.raises(OSError, match="changed since sync"):
        server.child.make_argv()


def test_isolated_launch_and_exited_child(runtime: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    # Observe the process before the real entrypoint clears the environment.
    # Read the kernel flag in this child only. Suppress the pre-exec flag to
    # simulate its loss on a uid change even in a same-uid developer run.
    monkeypatch.setenv("FW_FIXTURE_MARKER", "parent")
    monkeypatch.setattr(supervisor, "_pdeathsig", lambda: None)
    directory = runtime.local / "probe"
    directory.mkdir()
    script = directory / cargo.LAUNCHER
    script.write_text(
        f"#!{sys.executable} -I\n"
        "import ctypes, signal\n"
        "from pathlib import Path\n"
        "if Path('/proc/self/environ').read_bytes(): raise SystemExit(10)\n"
        "sig = ctypes.c_int()\n"
        "if ctypes.CDLL(None).prctl(2, ctypes.byref(sig), 0, 0, 0): raise SystemExit(2)\n"
        "if sig.value != signal.SIGKILL: raise SystemExit(3)\n"
    )
    script.chmod(0o700)
    server = DocumentServer(directory, tree_sha256(directory))
    with server.child._launch() as proc:
        server.child.proc = proc
        try:
            assert proc.wait(timeout=5) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
    health = AsyncMock(return_value=Health(True))
    monkeypatch.setattr(documents.FirecrawlLocal, "health", health)
    assert not server._probe()
    health.assert_not_awaited()
    server.child.bound.set()
    assert not server._probe()
    health.assert_awaited_once()


def test_retry_after_another_listener_wins(runtime: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = runtime.local / "probe"
    directory.mkdir()
    script = directory / cargo.LAUNCHER
    script.write_text(
        f"#!{sys.executable} -I\n"
        "import socket, sys, time\n"
        "port = int(sys.argv[-1])\n"
        "s = socket.socket()\n"
        "s.bind(('127.0.0.1', port))\n"
        "s.listen()\n"
        "print(f'firecrawl-local listening on http://127.0.0.1:{port}', file=sys.stderr)\n"
        "time.sleep(60)\n"
    )
    script.chmod(0o700)
    server = DocumentServer(directory, tree_sha256(directory))
    server.child.backoff_s = (0,)
    health = AsyncMock(return_value=Health(True))
    monkeypatch.setattr(documents.FirecrawlLocal, "health", health)
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        candidate = documents._candidate_port
        monkeypatch.setattr(
            documents,
            "_candidate_port",
            lambda: candidate() if server.child.failed_starts else other.getsockname()[1],
        )
        try:
            asyncio.run(server.start())
            assert server._up()
            assert server.child.failed_starts == 1
            health.assert_awaited_once()
        finally:
            asyncio.run(server.stop())


def test_timeout_and_stop(runtime: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    sleeper = runtime.local / "sleeper"
    sleeper.write_text("#!/bin/sh\nexec /bin/sleep 60\n")
    monkeypatch.setattr(documents, "START_TIMEOUT_S", 0.6)
    core = load_core(runtime, sleeper)
    server = core.slots[cargo.NAME].engine
    assert isinstance(server, DocumentServer)

    async def check() -> None:
        start = time.monotonic()
        await core.start()
        try:
            assert time.monotonic() - start < 3
            proc = server.child.proc
            assert proc and proc.poll() is None
            assert os.getpgid(proc.pid) == proc.pid
            assert not (await server.health()).ok
            reply = await server.fetch("https://example.invalid/a.pdf", FetchOpts())
            assert reply.status == "failed"
        finally:
            await core.stop()
        assert proc.poll() is not None

    asyncio.run(check())


@pytest.mark.parametrize("cancel", [False, True])
def test_interrupted_start_reaps_worker_and_server_once(
    runtime: Paths, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    sleeper = runtime.local / "sleeper"
    sleeper.write_text("#!/bin/sh\nexec /bin/sleep 60\n")
    monkeypatch.setattr(documents, "START_TIMEOUT_S", 10 if cancel else 0.5)
    close = Mock(wraps=cache.Cache.close)
    monkeypatch.setattr(cache.Cache, "close", lambda self: close(self))
    core = load_core(runtime, sleeper)
    spec = WorkerSpec(
        name="fake",
        python=Path(sys.executable),
        module="fw_fake_worker",
        code_path=(str(ROOT / "src"), str(ROOT / "tests/fake_worker")),
        state_dir=runtime.local / "worker",
    )
    worker = WorkerEngine(EngineContext("fake", "test"), spec)
    core.slots = {"fake": chains.Slot(worker, "free"), **core.slots}
    worker_stop = AsyncMock(wraps=worker.stop)
    monkeypatch.setattr(worker, "stop", worker_stop)
    server = core.slots[cargo.NAME].engine
    stop = AsyncMock(wraps=server.stop)
    monkeypatch.setattr(server, "stop", stop)
    later = AsyncMock()
    later.start.side_effect = RuntimeError("startup")
    core.fetchers.append(later)

    async def check() -> None:
        async with asyncio.timeout(5):
            task = asyncio.create_task(core.start())
            while server.child.proc is None or worker.worker.managed.proc is None:
                await asyncio.sleep(0.01)
            proc = server.child.proc
            worker_proc = worker.worker.managed.proc
            if cancel:
                task.cancel()
            with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
                await task
            assert worker_proc.poll() is not None and proc.poll() is not None
            await core.stop()
            stop.assert_awaited_once()
            worker_stop.assert_awaited_once()
            close.assert_called_once_with(core.cache)

    asyncio.run(check())


@pytest.mark.parametrize(
    "override",
    [
        'version = "0.1.2"',
        'env_allow = ["FIRECRAWL_API_KEY"]',
        'cost = "paid"',
        'run = {mode = "server", args = ["other"]}',
        'base_url = "https://example.invalid"',
    ],
)
def test_local_override_cannot_change_the_server(runtime: Paths, override: str) -> None:
    (runtime.local / "engines.local.toml").write_text(f"[engines.firecrawl-local]\n{override}\n")
    with pytest.raises(config.ConfigError, match="pinned free server"):
        config.load(runtime)


@pytest.mark.parametrize(
    ("case", "path", "minimum", "phrase"),
    [
        ("w3c-dummy-pdf", "short.pdf", 1, "Dummy PDF file"),
        ("w3c-dummy-pdf", "report", 1, "Dummy PDF file"),
        ("arxiv-pdf-small", "paper", 20_000, "VERY DEEP CONVOLUTIONAL NETWORKS"),
        ("govuk-pdf", "report.pdf", 100_000, "Block Exemption"),
        ("govuk-docx", "template.docx", 150, "Risk Assessment Template"),
    ],
)
def test_primary_without_fallback(
    runtime: Paths, serve_routes: Any, case: str, path: str, minimum: int, phrase: str
) -> None:
    fixture = ROOT / "corpus/fixtures" / case
    mime = json.loads((fixture / "manifest.json").read_text())["exchanges"][0]["headers"][
        "content-type"
    ]
    if path == "report":
        mime = "text/plain"
    site = serve_routes({("GET", "/" + path): (200, mime, next(fixture.glob("00.*")).read_bytes())})
    core = load_core(runtime, primary=True)
    assert cargo.NAME not in core.slots

    async def check() -> None:
        await core.start()
        try:
            env, result = await core.fetch_envelope(f"{site.base}/{path}", DOCLING_DEADLINE_S)
            assert env.status == "ok" and len(env.markdown) >= minimum and phrase in env.markdown
            assert env.engine == EngineRef("docling", "2.150.1", "sample", "docs")
            assert env.cost.cost_class == "free" and env.cost.credits == 0
            assert [a.engine for a in result.attempts] == ["scrapling-http", "docling"]
            assert site.hits == [f"GET /{path}"]
            if case == "govuk-docx":
                (table,) = env.blocks
                assert isinstance(table, Table) and table.columns == [""] * 9
                assert table.rows == [CELLS]
        finally:
            await core.stop()

    asyncio.run(check())


@pytest.mark.skipif(not BIN, reason="needs FIRECRAWL_LOCAL_TEST_BIN")
def test_real_documents_through_core(
    runtime: Paths,
    documents: Any,
    forms: Any,
    markers: dict[str, str],
    cloud_stub: Any,
    serve_routes: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FIRECRAWL_CLOUD", "auto")
    monkeypatch.setenv("FIRECRAWL_API_URL", cloud_stub.base)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    files = ROOT / "corpus" / "fixtures"
    cases = {
        "govuk-pdf": ("budget.pdf", "Block Exemption", 10000),
        "arxiv-pdf-small": ("paper", "Very Deep Convolutional Networks", 20000),
        "govuk-docx": ("template.docx", "Identify the hazards", 150),
        "w3c-dummy-pdf": ("tiny.pdf", "Dummy PDF file", 1),
    }
    routes = {}
    for case, (path, _, _) in cases.items():
        fixture = files / case
        mime = json.loads((fixture / "manifest.json").read_text())["exchanges"][0]["headers"][
            "content-type"
        ]
        routes["GET", "/" + path] = (200, mime, next(fixture.glob("00.*")).read_bytes())
    corpus = serve_routes(routes)
    production = DocumentServer._argv

    def fixture_only(instance: DocumentServer) -> list[str]:
        args = production(instance)
        assert args[-3].endswith("/firecrawl-local-entrypoint") and args[-2] == "--port"
        assert "--allow-private" not in args
        return [*args, "--allow-private"]

    monkeypatch.setattr(DocumentServer, "_argv", fixture_only)
    core = load_core(runtime, Path(BIN))
    server = core.slots[cargo.NAME].engine
    assert core.slots[cargo.NAME].cost == "free"
    assert isinstance(server, DocumentServer)

    async def compare_recordings() -> None:
        # Both sides run isolated cores on this machine. Only the URLs and
        # pacing change for replay. Keep all assertions from corpus.toml.
        original = load(ROOT)
        subset = {
            key: dict(original.cases[key], url=f"{corpus.base}/{path}")
            for key, (path, _, _) in cases.items()
        }
        replay = replace(original, cases=subset, pace={"default": 0.01})
        stage = replace(runtime, cache=runtime.cache / "candidate", run=runtime.run / "candidate")
        candidate = load_core(stage, Path(BIN), staging=True, primary=True)
        loop = asyncio.get_running_loop()
        report: dict = {"live": core.generation, "candidate": candidate.generation, "cases": []}

        def fetch(body: dict) -> tuple[int, dict]:
            reader = candidate if body["generation"] == candidate.generation else core
            assert body["generation"] == reader.generation and body["digest"] == original.digest
            challenge = runner.Challenge(bytes(32), body)
            attempts: list[chains.Attempt] = []
            args = (reader, subset[body["id"]], stats.Call("crawl"), attempts, challenge)
            job = (
                probe(*args)
                if reader is candidate
                else probe(*args, document_reader="firecrawl-local")
            )
            outcome = asyncio.run_coroutine_threadsafe(job, loop).result(timeout=45)
            winner = "docling" if reader is candidate else cargo.NAME
            assert [a.engine for a in attempts if a.step == "docs" and a.outcome == "ok"] == [
                winner
            ]
            assert not any(a.credits or a.step == "paid" for a in attempts)
            return 200, outcome

        try:
            await candidate.start()
            other = candidate.slots[cargo.NAME].engine
            await candidate.check_health()
            assert candidate.health["docling"]["ok"]
            fallback = AsyncMock(wraps=other.fetch)
            monkeypatch.setattr(other, "fetch", fallback)
            assert other.client and server.client and other.client.base != server.client.base
            endpoint = runner.Endpoint(fetch, bytes(32))
            await asyncio.to_thread(
                runner.compare, replay, report, endpoint, endpoint, threading.Event()
            )
            assert len(report["cases"]) == 4
            for side in ("candidate", "live"):
                assert all(row[side]["status"] == "ok" for row in report["cases"])
                assert all(not row[side]["failed"] for row in report["cases"])
            assert report["complete"] and report["ok"] and report["parity_ok"]
            fallback.assert_not_awaited()
            # Repeat each input with only the primary failure injected.
            # The server still has to fetch and convert the actual recording.
            failure = AsyncMock()
            monkeypatch.setattr(candidate.slots["docling"].engine, "parse", failure)
            for case in subset.values():
                failure.reset_mock()
                fallback.reset_mock()
                url = case["url"]
                failure.return_value = EngineReply("failed", None, url)
                env, result = await candidate.fetch_envelope(
                    url, opts=chains.RequestOpts(fresh=True)
                )
                failure.assert_awaited_once()
                fallback.assert_awaited_once()
                assert env.status == "ok" and env.engine == EngineRef(
                    cargo.NAME, "0.1.1", "candidate", "docs"
                )
                assert [(a.step, a.engine, a.outcome) for a in result.attempts] == [
                    ("http", "scrapling-http", "document"),
                    ("docs", "docling", "error"),
                    ("docs", cargo.NAME, "ok"),
                ]
                assert env.cost.cost_class == "free" and env.cost.credits == 0
                assert failures(case, env, result.attempts, None) == []
                assert failures(
                    case,
                    env,
                    result.attempts,
                    None,
                    document_reader=EngineRef("docling", "2.150.1", candidate.generation, "docs"),
                ) == ["winners"]
                if case["id"] == "govuk-docx":
                    (table,) = env.blocks
                    assert isinstance(table, Table) and table.columns == [""] * 9
                    assert [[cell.strip("*") for cell in row] for row in table.rows] == [CELLS]
        finally:
            await candidate.stop()
        assert other.child.proc and other.child.proc.poll() is not None
        assert (await server.health()).ok

    async def check() -> None:
        await core.start()
        try:
            await core.check_health()
            assert core.health[cargo.NAME]["ok"], server.child.status()
            proc = server.child.proc
            assert proc is not None
            child_env = Path(f"/proc/{proc.pid}/environ").read_bytes().split(b"\0")
            assert b"FIRECRAWL_CLOUD=off" in child_env
            assert not any(v.startswith((b"FIRECRAWL_API_", b"FW_")) for v in child_env)
            for kind, marker in markers.items():
                env, result = await core.fetch_envelope(f"{documents.base}/doc/fixture.{kind}")
                assert env.status == "ok", result.tiers_tried
                assert env.engine == EngineRef(cargo.NAME, "0.1.1", "sample", "docs")
                assert env.cost.cost_class == "free" and env.cost.credits == 0
                assert marker in env.markdown
                assert env.tiers_tried == ["docs: skipped (engine not loaded)", "docs: ok"]
                assert not core.health["docling"]["ok"]
            assert cloud_stub.hits == []
            assert server.client
            client = server.client
            for form, words in {
                "heading": ["Signed form"],
                "date": ["Signed form", "Date: 1 May"],
                "small": ["Signed form", "Date: 1 May"],
                "fields": ["Name", "Address", "Signature"],
                "empty": [],
                "fragment": [],
                "number": [],
                "raster": [],
                "cut": [],
            }.items():
                env, result = await core.fetch_envelope(f"{forms.base}/{form}.pdf")
                assert env.status == ("ok" if words else "error"), form
                assert all(word in env.markdown for word in words)
                assert env.cost.cost_class == "free" and env.cost.credits == 0
                assert [a.engine for a in result.attempts] == ["docling", cargo.NAME]
            original_cases = load(ROOT).cases
            for case, (path, phrase, minimum) in cases.items():
                env, result = await core.fetch_envelope(f"{corpus.base}/{path}")
                assert env.status == "ok" and len(env.markdown) >= minimum, case
                assert phrase.casefold() in env.markdown.casefold()
                if case == "arxiv-pdf-small":
                    assert "## VERY DEEP CONVOLUTIONAL NETWORKS\n" in env.markdown
                    # The corpus phrase matches case: the title-case form must still fail.
                    title_case = dict(original_cases[case])
                    title_case["expect"] = {
                        **title_case["expect"],
                        "must_contain": ["Very Deep Convolutional Networks"],
                    }
                    assert failures(title_case, env, result.attempts, None) == ["must_contain"]
                    assert failures(original_cases[case], env, result.attempts, None) == []
                assert env.cost.cost_class == "free" and env.cost.credits == 0
                assert env.engine == EngineRef(cargo.NAME, "0.1.1", "sample", "docs")
                assert all(a.step != "paid" for a in result.attempts)
                if case == "w3c-dummy-pdf":
                    assert env.markdown == "## Dummy PDF file\n"
                if case == "govuk-docx":
                    assert "Risk Assessment Template" in env.markdown
                    assert "| **Identify the hazards** |" in env.markdown
                    (table,) = env.blocks
                    assert isinstance(table, Table) and table.columns == [""] * 9
                    assert len(table.rows) == 1 and len(table.rows[0]) == 9
                    assert "Identify the hazards" in table.rows[0][1]
                    assert table.rows[0][2] == ""
            await compare_recordings()
            scan_url = f"{documents.base}/doc/scan.pdf"
            data = (
                await client._call(
                    "POST", "/v2/scrape", {"url": scan_url, "formats": ["markdown"]}, 10
                )
            ).json()["data"]
            assert data["metadata"]["numPages"] == 1
            assert "scanned images" in data["warning"]
            assert not data["markdown"].strip()
            env, result = await core.fetch_envelope(scan_url)
            assert env.status == "error"
            assert [a.engine for a in result.attempts] == ["docling", cargo.NAME]
            assert cloud_stub.hits == []
            proc.kill()
            await asyncio.to_thread(proc.wait, 3)
            assert not (await server.health()).ok
            async with asyncio.timeout(10):
                while not (await server.health()).ok:
                    await asyncio.sleep(0.05)
            restarted = server.child.proc
            assert restarted is not None and restarted.pid != proc.pid
        finally:
            await core.stop()
        assert restarted.poll() is not None

    asyncio.run(check())
