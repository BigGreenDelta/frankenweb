"""No .env reaches the real searxncrawl worker (review F2), end to end.

crawl4ai calls a bare load_dotenv() at import. This builds the searxncrawl group
venv from its committed uv.lock (network for the packages, no browser), plants a
.env in every directory above the worker's state dir, and checks that the worker
sees the same search providers as without them. Host only: it downloads packages.
"""

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from frankenweb.workers.client import Worker, WorkerSpec

pytestmark = pytest.mark.host

REPO = Path(__file__).parent.parent
GROUP = REPO / "engines" / "groups" / "searxncrawl"
CANARY = "SEARXNG_URL=http://canary.test\nYDC_API_KEY=ydc_canary\n"


@pytest.fixture(scope="module")
def group_python(tmp_path_factory) -> Path:
    uv = shutil.which("uv")
    assert uv is not None, "uv is needed to build the group venv"
    venv = tmp_path_factory.mktemp("group") / "venv"
    subprocess.run(
        [uv, "sync", "--locked", "--no-dev", "--no-install-project", "--project", str(GROUP)],
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)},
        check=True,
        capture_output=True,
        timeout=900,
    )
    return venv / "bin" / "python"


@contextlib.contextmanager
def _worker(python: Path, state: Path) -> Generator[Worker]:
    spec = WorkerSpec(
        name="searxncrawl",
        python=python,
        module="frankenweb.workers.searxncrawl",
        code_path=(str(REPO / "src"),),
        state_dir=state,
        env_allow=("PATH", "TMPDIR", "LANG", "SEARXNG_URL", "PLAYWRIGHT_BROWSERS_PATH"),
        start_timeout_s=120.0,
        backoff_s=(0.05,),
    )
    w = Worker(spec)
    w.start()
    try:
        deadline = time.monotonic() + 120
        while w.state not in ("up", "down") and time.monotonic() < deadline:
            time.sleep(0.1)
        assert w.state == "up", w.status()
        yield w
    finally:
        w.stop()


def test_a_dotenv_above_the_real_worker_is_ignored(group_python, tmp_path, monkeypatch):
    for k in ("SEARXNG_URL", "YDC_API_KEY", "PYTHON_DOTENV_DISABLED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FW_UNSAFE_SAME_UID_OP", "1")  # not root here: no uid drop
    with _worker(group_python, tmp_path / "control" / "w") as w:
        control = w.health_detail
    state = tmp_path / "planted" / "run-workers" / "searxncrawl"
    d = state.parent
    while d != tmp_path.parent:
        d.mkdir(parents=True, exist_ok=True)
        (d / ".env").write_text(CANARY)
        d = d.parent
    with _worker(group_python, state) as w:
        assert "searxng" not in w.health_detail
        assert w.health_detail == control


def test_real_search_orchestrator_against_loopback(group_python, tmp_path, monkeypatch):
    queries = []
    hit = {"url": "https://example.org/", "title": "Example", "content": "A result"}

    class Search(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            queries.extend(parse_qs(urlsplit(self.path).query).get("q", []))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"results": [hit]}).encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    monkeypatch.setenv("FW_UNSAFE_SAME_UID_OP", "1")
    with ThreadingHTTPServer(("127.0.0.1", 0), Search) as server:
        monkeypatch.setenv("SEARXNG_URL", f"http://127.0.0.1:{server.server_port}")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with _worker(group_python, tmp_path / "search") as w:
                assert "searxng" in w.health_detail
                answer = asyncio.run(w.call("engine_search", {"query": "example", "limit": 1}))
        finally:
            server.shutdown()
    assert queries == ["example"]
    (result,) = answer["hits"]
    assert result["url"] == hit["url"] and result["snippet"] == hit["content"]
    assert result["rank"] == 1 and result["engine"] == "searxng"
