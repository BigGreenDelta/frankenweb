"""A stand-in for searxncrawl's `crawler` package, for tests that run the real
worker-side module (frankenweb.workers.searxncrawl) in a worker process. No network."""

from dataclasses import dataclass, field
from typing import Any

from . import search_orchestrator as search_orchestrator


@dataclass
class CrawledDocument:
    request_url: str
    final_url: str
    status: str
    markdown: str
    html: str | None = None
    headers: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None


async def crawl_page_async(url: str, *, timeout: float) -> CrawledDocument:
    if url.endswith("/missing"):
        return CrawledDocument(url, url, "failed", "", metadata={"status_code": 404})
    if url.endswith("/hang"):
        raise TimeoutError
    return CrawledDocument(
        url,
        url + "?landed",
        "success",
        f"# Fake page\n\ncrawled with timeout {timeout:g}",
        html=(
            "<html><body><article><p>" + "Fake page text. " * 90 + "</p></article></body></html>"
            if url.endswith("/item")
            else "<h1>Fake page</h1>"
        ),
        headers={"content-type": "text/html; charset=utf-8"},
        metadata={"status_code": 200},
    )
