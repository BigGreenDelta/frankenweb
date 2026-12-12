"""Playwright's Chromium (the store's playwright-chromium headless shell) as a
BrowserProvider. See _browser.PageBrowser for the launch and context rules."""

from ._browser import PageBrowser


class PlaywrightBrowser(PageBrowser):
    module = "playwright"
    caps = frozenset({"js_render", "browser_session", "response_capture"})
