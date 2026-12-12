"""The searxncrawl engine: the worker-side mapping (with a fake `crawler` package, no
network) and its config (own group, worker mode, licence gate)."""

import asyncio
import importlib
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from frankenweb import config
from frankenweb.engines import searxncrawl as core_side
from frankenweb.paths import Paths
from frankenweb.workers.host import EngineError

ROOT = Path(__file__).parent.parent


@dataclass
class Doc:
    status: str = "success"
    final_url: str = "https://a.test/final"
    markdown: str = "# Hi"
    html: str | None = "<h1>Hi</h1>"
    headers: dict[str, Any] = field(default_factory=lambda: {"Content-Type": "text/html"})
    metadata: dict[str, Any] = field(default_factory=lambda: {"status_code": 200})
    error_message: str | None = None


@dataclass
class Result:
    title: str
    url: str
    content: str
    publishedDate: str = ""  # noqa: N815 - upstream's field name
    providers: list[str] = field(default_factory=lambda: ["searxng"])


class ProviderError(RuntimeError):
    pass


class FakeUpstream:
    def __init__(self) -> None:
        self.doc: Any = Doc()
        self.crawled: list[tuple[str, float]] = []
        self.searched: list[tuple[str, dict]] = []
        self.providers = ["searxng"]
        self.results: Any = [Result("A", "https://a.test/1", "snip", "2026-01-02")]

    async def crawl_page_async(self, url: str, *, timeout: float) -> Any:
        self.crawled.append((url, timeout))
        if isinstance(self.doc, BaseException):
            raise self.doc
        return self.doc

    async def search(self, query: str, **kw: Any) -> Any:
        self.searched.append((query, kw))
        if isinstance(self.results, BaseException):
            raise self.results
        return self.results


@pytest.fixture
def up(monkeypatch):
    fake = FakeUpstream()
    crawler = types.ModuleType("crawler")
    so = types.ModuleType("crawler.search_orchestrator")
    vars(crawler).update(crawl_page_async=fake.crawl_page_async, search_orchestrator=so)
    vars(so).update(
        search=fake.search,
        configured_providers=lambda: list(fake.providers),
        SearchProviderError=ProviderError,
    )
    monkeypatch.setitem(sys.modules, "crawler", crawler)
    monkeypatch.setitem(sys.modules, "crawler.search_orchestrator", so)
    monkeypatch.delitem(sys.modules, "frankenweb.workers.searxncrawl", raising=False)
    mod = importlib.import_module("frankenweb.workers.searxncrawl")
    yield fake, mod
    sys.modules.pop("frankenweb.workers.searxncrawl", None)


def _fetch(mod, **args):
    return asyncio.run(mod.fetch({"url": "https://a.test/p", **args}))


def test_fetch_maps_a_crawled_document(up):
    fake, mod = up
    r = _fetch(mod, timeout_s=12, max_bytes=1000)
    assert fake.crawled == [("https://a.test/p", 12.0)]
    assert r["status"] == "ok" and r["http_status"] == 200
    assert r["final_url"] == "https://a.test/final"
    assert r["html"] == "<h1>Hi</h1>" and r["markdown"] == "# Hi"
    assert r["content_type"] == "text/html" and r["error"] == ""


@pytest.mark.parametrize(
    ("status", "code", "want"),
    [
        ("success", 404, "not_found"),
        ("failed", 410, "not_found"),
        ("success", 403, "blocked"),
        ("success", 429, "blocked"),
        ("success", 500, "failed"),
        ("failed", None, "failed"),
        ("redirected", 200, "ok"),
        ("success", None, "ok"),
    ],
)
def test_fetch_status_by_code(up, status, code, want):
    fake, mod = up
    fake.doc = Doc(status=status, metadata={"status_code": code}, error_message=None)
    r = _fetch(mod)
    assert r["status"] == want
    assert r["http_status"] == code
    if want != "ok":
        assert r["error"]


def test_fetch_keeps_upstream_error_text_without_a_code(up):
    fake, mod = up
    fake.doc = Doc(status="failed", metadata={}, error_message="net::ERR_NAME_NOT_RESOLVED")
    r = _fetch(mod)
    assert r["status"] == "failed" and r["error"] == "net::ERR_NAME_NOT_RESOLVED"


@pytest.mark.parametrize(
    ("html", "markdown", "code", "expected"),
    [
        ("ééé", "ok", 200, "too_large"),
        ("ok", "ééé", 200, "too_large"),
        ("abcdef", "abcdef", 403, "too_large"),
        ("abcdef", "", 404, "not_found"),
        ("", "abcdef", 410, "not_found"),
    ],
)
def test_oversized_body_drops_both_formats_and_stops(
    up, html: str, markdown: str, code: int, expected: str
) -> None:
    fake, mod = up
    fake.doc = Doc(html=html, markdown=markdown, metadata={"status_code": code})
    r = _fetch(mod, max_bytes=5)
    assert r["status"] == expected and r["http_status"] == code
    assert r["html"] == r["markdown"] == ""


def test_fetch_preserves_each_format_at_the_byte_limit(up) -> None:
    fake, mod = up
    fake.doc = Doc(html="éé!", markdown="12345")
    r = _fetch(mod, max_bytes=5)
    assert r["status"] == "ok" and r["html"] == "éé!" and r["markdown"] == "12345"
    assert _fetch(mod, max_bytes=0)["status"] == "too_large"


def test_fetch_refuses_a_proxy_and_cookies_without_crawling(up):
    fake, mod = up
    assert _fetch(mod, proxy="http://p.test:3128")["status"] == "failed"
    r = _fetch(mod, cookies=[{"name": "s", "value": "v"}])
    assert r["status"] == "failed" and "cookies" in r["error"]
    assert fake.crawled == []


@pytest.mark.parametrize(
    ("exc", "want"), [(TimeoutError(), "timeout after"), (ValueError("https://a.test/?k=1"), "")]
)
def test_fetch_errors_become_failed_replies_without_the_message(up, exc, want):
    fake, mod = up
    fake.doc = exc
    r = _fetch(mod, timeout_s=3)
    assert r["status"] == "failed"
    assert "k=1" not in r["error"]
    assert want in r["error"]
    if not want:
        assert r["error"] == "crawl error: ValueError"


@pytest.mark.parametrize("url", [None, "", "file:///etc/passwd", "ftp://a.test/"])
def test_fetch_needs_an_http_url(up, url):
    _fake, mod = up
    with pytest.raises(EngineError):
        asyncio.run(mod.fetch({"url": url}))


def test_search_maps_hits_and_asks_searxng_only(up):
    fake, mod = up
    out = asyncio.run(
        mod.search(
            {"query": "q", "limit": 3, "language": "de", "time_range": "week", "categories": []}
        )
    )
    assert fake.searched == [
        ("q", {"max_results": 3, "providers": ["searxng"], "language": "de", "time_range": "week"})
    ]
    assert out["hits"] == [
        {
            "url": "https://a.test/1",
            "title": "A",
            "snippet": "snip",
            "engine": "searxng",
            "rank": 1,
            "published": "2026-01-02",
        }
    ]


def test_search_without_searxng_or_with_a_provider_error(up):
    fake, mod = up
    fake.results = ProviderError("All selected search providers failed: searxng: HTTP 502")
    with pytest.raises(EngineError, match="HTTP 502"):
        asyncio.run(mod.search({"query": "q"}))
    fake.providers = []
    with pytest.raises(EngineError, match="SEARXNG_URL"):
        asyncio.run(mod.search({"query": "q"}))
    with pytest.raises(EngineError):
        asyncio.run(mod.search({"query": " "}))


def test_health_and_info(up, monkeypatch):
    _fake, mod = up
    assert mod.health() == {"ok": True, "detail": "search providers: searxng"}
    monkeypatch.setattr(mod.importlib.metadata, "version", lambda name: "0.33.2")
    assert mod.info()["roles"] == ["fetcher", "searcher"]


# --- config ----------------------------------------------------------------------------------


def _repo_config() -> config.Config:
    p = Path("/nonexistent")
    return config.load(Paths(ROOT, p, p, p, p, p), use_local=False)


def test_searxncrawl_is_a_pinned_worker_in_its_own_group():
    spec = _repo_config().spec("searxncrawl")
    assert spec.run_mode == "worker" and spec.group == "searxncrawl" and not spec.in_core
    assert spec.table["version"] == "==0.33.2"
    assert spec.table["entry"] == "frankenweb.engines.searxncrawl:Engine"
    assert core_side.Engine.MODULE == "frankenweb.workers.searxncrawl"
    assert "HOME" not in spec.get("env_allow")  # the worker gets a private HOME
    assert config.licence_problem(spec) is None  # MIT: allowed as a worker


def test_no_worker_engine_ships_enabled():
    """Workers run under the core's uid for now: none is on by default (review D3)."""
    workers = [s for s in _repo_config().specs() if s.run_mode == "worker"]
    assert [s.id for s in workers] == ["searxncrawl"]
    assert not any(s.enabled for s in workers)


def test_the_licence_gate_would_refuse_a_copyleft_worker():
    spec = _repo_config().spec("searxncrawl")
    gpl = config.EngineSpec(spec.id, spec.section, {**spec.table, "licence": "AGPL-3.0"}, {})
    assert "may only run as server" in str(config.licence_problem(gpl))


def test_the_searxncrawl_group_leaves_nltk_out():
    """crawl4ai works without nltk (its default chunking is RegexChunking)."""
    import tomllib

    assert _repo_config().spec("searxncrawl").table["exclude"] == ["nltk"]
    group = Path(__file__).parent.parent / "engines" / "groups" / "searxncrawl"
    lock = tomllib.loads((group / "uv.lock").read_text())
    names = {p["name"] for p in lock["package"]}
    assert "crawl4ai" in names and "nltk" not in names
    assert lock["manifest"]["excludes"] == ["nltk"]
