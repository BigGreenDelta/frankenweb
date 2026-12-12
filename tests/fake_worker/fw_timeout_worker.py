"""Run the pinned crawler's own timeout handler without launching Chromium."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import crawler

from frankenweb.workers.searxncrawl import fetch as fetch
from frankenweb.workers.searxncrawl import health as health


async def pending_page(**kwargs: object) -> None:
    await asyncio.Event().wait()


browser = MagicMock()
browser.return_value.__aenter__.return_value.arun = pending_page
crawler.ensure_chromium = AsyncMock()
crawler.AsyncWebCrawler = browser
