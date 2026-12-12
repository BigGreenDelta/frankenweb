"""Stand-in for crawler.search_orchestrator: SearXNG when SEARXNG_URL is set."""

import os
from dataclasses import dataclass, field


class SearchProviderError(RuntimeError):
    pass


@dataclass
class SearchResult:
    title: str
    url: str
    content: str
    publishedDate: str = ""  # noqa: N815 - upstream's field name
    providers: list[str] = field(default_factory=lambda: ["searxng"])


def configured_providers() -> list[str]:
    return ["searxng"] if os.environ.get("SEARXNG_URL") else []


async def search(query: str, *, max_results: int = 10, **_kw) -> list[SearchResult]:
    return [
        SearchResult(f"{query} {i}", f"https://example.org/{i}", "snippet")
        for i in range(1, max_results + 1)
    ]
