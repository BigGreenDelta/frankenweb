"""Patchright (Playwright with stealth patches) on the store's patchright-chromium,
as a BrowserProvider: the stealth browser the AliExpress and Thingiverse routes
use. See _browser.PageBrowser for the launch and context rules.

Contexts are off the record (launch() plus new_context()), never a persistent
profile: a session's cookies stay in memory."""

from ._browser import PageBrowser


class PatchrightBrowser(PageBrowser):
    module = "patchright"
    caps = frozenset({"js_render", "stealth", "browser_session", "response_capture"})
