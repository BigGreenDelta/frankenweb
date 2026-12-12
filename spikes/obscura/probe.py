"""Capability probe: drive a browser over Playwright and check each effect we need.

    OBSCURA_BIN=/path/to/obscura uv run spikes/obscura/probe.py --engine obscura --out probe.json
    uv run spikes/obscura/probe.py --engine chromium --out probe-chromium.json

The engine loads a loopback test site (fixture_server.py). A check counts as
"works" only when its effect is seen: the header arrives at the echo route,
the screenshot is a real image, the fulfilled body shows in the page. A call
that returns without an error proves nothing on its own.

Run with DEBUG=pw:protocol and stderr to a file to see the CDP traffic; the
failing CDP method of each check is read from that log.
"""

import argparse
import asyncio
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    StorageState,
    async_playwright,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixture_server  # noqa: E402
import metrics  # noqa: E402
from launch import Obscura, env_binary  # noqa: E402

type Result = tuple[str, str]  # (works | partial | missing, detail)
type Check = Callable[[Browser, str], Awaitable[Result]]

CHECK_TIMEOUT_S = 25.0


def first_lines(e: BaseException, n: int = 2) -> str:
    """The first n non-empty lines of an error: Playwright puts the CDP reason on line 2."""
    lines = [line.strip() for line in str(e).splitlines() if line.strip()]
    return " | ".join(lines[:n])


async def fresh(browser: Browser, **kw: Any) -> tuple[BrowserContext, bool]:
    """A new context, or the default one when new_context fails. (context, is_new)."""
    try:
        return await browser.new_context(**kw), True
    except Exception:
        if kw:
            raise
        return browser.contexts[0], False


async def close(ctx: BrowserContext, is_new: bool, page: Page | None = None) -> None:
    try:
        if is_new:
            await ctx.close()
        elif page is not None:
            await page.close()
    except Exception as e:
        print(f"close: {e}", file=sys.stderr)


async def echo(page: Page, base: str, path: str = "/echo") -> dict[str, Any]:
    """The echo route's view of a fetch made from inside the page."""
    return await page.evaluate(
        "async (u) => (await fetch(u, {credentials: 'include'})).json()", base + path
    )


# ---------------------------------------------------------------- checks


async def c_default_context(browser: Browser, base: str) -> Result:
    if not browser.contexts:
        return "missing", "browser.contexts is empty"
    page = await browser.contexts[0].new_page()
    await page.goto(base + "/second")
    title = await page.title()
    await page.close()
    return (
        ("works", "default context opens pages") if title == "probe second" else ("partial", title)
    )


async def c_new_context(browser: Browser, base: str) -> Result:
    ctx = await browser.new_context()
    page = await ctx.new_page()
    await page.goto(base + "/second")
    title = await page.title()
    await ctx.close()
    return ("works", "") if title == "probe second" else ("partial", f"title={title!r}")


async def c_goto_load(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    t0 = time.monotonic()
    resp = await page.goto(base + "/", wait_until="load")
    dt = time.monotonic() - t0
    ok = resp is not None and resp.status == 200 and await page.title() == "probe index"
    await close(ctx, new, page)
    return ("works", f"{dt:.2f}s") if ok else ("partial", f"resp={resp}")


async def c_networkidle(browser: Browser, base: str) -> Result:
    """networkidle must not return before the delayed XHR has filled #late."""
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    t0 = time.monotonic()
    await page.goto(base + "/", wait_until="networkidle")
    dt = time.monotonic() - t0
    late = await page.text_content("#late")
    await close(ctx, new, page)
    if late == "late text arrived":
        return "works", f"returned after {dt:.2f}s with XHR content"
    return "partial", f"returned after {dt:.2f}s, #late={late!r}"


async def c_wait_for_selector(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.goto(base + "/", wait_until="domcontentloaded")
    await page.wait_for_function(
        "document.querySelector('#late').textContent === 'late text arrived'", timeout=10000
    )
    loc = page.locator("#late")
    await loc.wait_for(state="visible", timeout=5000)
    await close(ctx, new, page)
    return "works", "wait_for_function and locator.wait_for"


async def c_evaluate(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.goto(base + "/second")
    a = await page.evaluate("1 + 2")
    b = await page.evaluate(
        "async () => { await new Promise(r => setTimeout(r, 50)); return 'p'; }"
    )
    c = await page.evaluate("(x) => x.n * 2", {"n": 21})
    d = await page.evaluate("document.querySelector('h1').textContent")
    handle = await page.evaluate_handle("document.body")
    e = await handle.evaluate("b => b.children.length")
    await close(ctx, new, page)
    got = (a, b, c, d, e)
    return ("works", "") if got == (3, "p", 42, "Second", 1) else ("partial", repr(got))


async def c_content(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.goto(base + "/", wait_until="load")
    # Wait on the DOM itself: networkidle is checked on its own above.
    await page.wait_for_function("document.getElementById('late').textContent !== 'waiting'")
    html = await page.content()
    inner = await page.inner_text("body")
    await close(ctx, new, page)
    ok = "late text arrived" in html and html.lstrip().lower().startswith("<!doctype")
    detail = f"{len(html)} chars, live DOM={'late text arrived' in html}, inner_text={len(inner)}"
    return ("works" if ok else "partial"), detail


async def c_cookies_add(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    await ctx.add_cookies([{"name": "probe", "value": "v1", "url": base + "/"}])
    page = await ctx.new_page()
    await page.goto(base + "/second")
    seen = (await echo(page, base))["cookies"].get("probe")
    resp = await page.goto(base + "/echo")
    nav = json.loads(await resp.text())["cookies"].get("probe") if resp else None
    await close(ctx, new, page)
    if seen == "v1" and nav == "v1":
        return "works", "sent on fetch and on navigation"
    return "partial", f"fetch={seen!r} navigation={nav!r}"


async def c_cookies_read(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.goto(base + "/set-cookie")
    await page.goto(base + "/second")
    await page.evaluate("document.cookie = 'js_cookie=from-js; path=/'")
    names = {c["name"]: c["value"] for c in await ctx.cookies()}
    await close(ctx, new, page)
    want = {"srv_cookie": "from-server", "js_cookie": "from-js"}
    got = {k: names.get(k) for k in want}
    if got == want:
        return "works", "Set-Cookie and document.cookie both visible"
    return "partial", f"got {got}"


async def _saved_state(browser: Browser, base: str) -> StorageState:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.goto(base + "/set-cookie")
    await page.goto(base + "/second")
    await page.evaluate("localStorage.setItem('ls_key', 'ls_val')")
    state = await ctx.storage_state()
    await close(ctx, new, page)
    return state


async def c_storage_state_save(browser: Browser, base: str) -> Result:
    state = await _saved_state(browser, base)
    cookie_ok = any(c["name"] == "srv_cookie" for c in state["cookies"])
    ls_ok = any(
        any(i["name"] == "ls_key" for i in o.get("localStorage", [])) for o in state["origins"]
    )
    if cookie_ok and ls_ok:
        return "works", "cookies and localStorage saved"
    if cookie_ok or ls_ok:
        return "partial", f"cookies={cookie_ok} localStorage={ls_ok}"
    return "missing", "nothing saved"


async def c_storage_state_restore(browser: Browser, base: str) -> Result:
    """Restore cookies and localStorage into a fresh context; the server must see the cookie."""
    state = await _saved_state(browser, base)
    try:
        ctx = await browser.new_context(storage_state=state)
    except Exception as e:
        return "missing", f"new_context(storage_state=...) failed: {first_lines(e)}"
    page = await ctx.new_page()
    await page.goto(base + "/second")
    back = (await echo(page, base))["cookies"].get("srv_cookie")
    ls_back = await page.evaluate("localStorage.getItem('ls_key')")
    await ctx.close()
    if back == "from-server" and ls_back == "ls_val":
        return "works", ""
    return "partial", f"cookie={back!r} localStorage={ls_back!r}"


async def c_clear_cookies(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    await ctx.add_cookies([{"name": "gone", "value": "1", "url": base + "/"}])
    await ctx.clear_cookies()
    left = [c["name"] for c in await ctx.cookies()]
    await close(ctx, new)
    return ("works", "") if "gone" not in left else ("partial", f"left={left}")


async def c_extra_headers(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    await ctx.set_extra_http_headers({"X-Probe": "ctx"})
    page = await ctx.new_page()
    resp = await page.goto(base + "/echo")
    nav = json.loads(await resp.text())["headers"].get("x-probe") if resp else None
    sub = (await echo(page, base))["headers"].get("x-probe")
    await close(ctx, new, page)
    if nav == "ctx" and sub == "ctx":
        return "works", "on navigation and on fetch"
    if nav != "ctx" and sub != "ctx":
        return "missing", "call returned, header never sent"
    return "partial", f"navigation={nav!r} fetch={sub!r}"


async def c_user_agent(browser: Browser, base: str) -> Result:
    ctx = await browser.new_context(user_agent="ProbeAgent/1.0")
    page = await ctx.new_page()
    resp = await page.goto(base + "/echo")
    nav = json.loads(await resp.text())["headers"].get("user-agent") if resp else None
    js = await page.evaluate("navigator.userAgent")
    await ctx.close()
    if nav == "ProbeAgent/1.0" and js == "ProbeAgent/1.0":
        return "works", "header and navigator.userAgent"
    if nav != "ProbeAgent/1.0" and js != "ProbeAgent/1.0":
        return "missing", f"call returned, UA unchanged: {js!r}"
    return "partial", f"header={nav!r} navigator={js!r}"


async def c_response_headers(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    resp = await page.goto(base + "/set-cookie")
    assert resp is not None
    h = resp.headers
    allh = await resp.all_headers()
    status = resp.status
    await close(ctx, new, page)
    ok = status == 200 and h.get("content-type") == "application/json"
    sc = "set-cookie" in allh
    detail = (
        f"status={status} content-type={h.get('content-type')!r} set-cookie in all_headers={sc}"
    )
    return ("works" if ok and sc else "partial"), detail


async def c_request_headers(browser: Browser, base: str) -> Result:
    """Request headers as the network events report them (not what the server got)."""
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    resp = await page.goto(base + "/echo")
    assert resp is not None
    req_h = await resp.request.all_headers()
    await close(ctx, new, page)
    if "user-agent" in req_h:
        return "works", f"{len(req_h)} headers"
    return "missing", f"request.all_headers() has {len(req_h)} headers"


async def c_screenshot(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser, viewport={"width": 800, "height": 600})
    page = await ctx.new_page()
    await page.goto(base + "/")
    shot = await page.screenshot()
    full = await page.screenshot(full_page=True)
    elem = await page.locator("#box").screenshot()
    await close(ctx, new, page)
    info = [metrics.png_info(b) for b in (shot, full, elem)]
    w, h, red = info[0]
    detail = "; ".join(f"{iw}x{ih} red={r:.2f}" for iw, ih, r in info)
    ok = (w, h) == (800, 600) and red > 0.01 and info[2][2] > 0.8
    return ("works" if ok else "partial"), detail


async def c_route_fulfill(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()

    async def handler(route: Any) -> None:
        await route.fulfill(
            status=200, content_type="application/json", body='{"msg": "fulfilled"}'
        )

    await page.route("**/api/data", handler)
    await page.goto(base + "/", wait_until="networkidle")
    await page.wait_for_timeout(500)
    late = await page.text_content("#late")
    await close(ctx, new, page)
    return ("works", "") if late == "fulfilled" else ("partial", f"#late={late!r}")


async def c_route_document(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()

    async def handler(route: Any) -> None:
        await route.fulfill(status=200, content_type="text/html", body="<h1>swapped</h1>")

    await page.route("**/second", handler)
    await page.goto(base + "/second")
    h1 = await page.text_content("h1")
    await close(ctx, new, page)
    return ("works", "") if h1 == "swapped" else ("partial", f"h1={h1!r}")


async def c_route_abort(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    failed: list[str] = []
    page.on("requestfailed", lambda r: failed.append(r.url))
    await page.route("**/*.png", lambda route: route.abort())
    await page.goto(base + "/", wait_until="load")
    width = await page.evaluate("document.getElementById('img').naturalWidth")
    await close(ctx, new, page)
    png_failed = any(u.endswith("/blank.png") for u in failed)
    ok = width == 0 and png_failed
    return ("works" if ok else "partial"), f"naturalWidth={width} png requestfailed={png_failed}"


async def c_route_continue_headers(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()

    async def handler(route: Any) -> None:
        headers = {**route.request.headers, "x-routed": "yes"}
        await route.continue_(headers=headers)

    await page.route("**/echo", handler)
    resp = await page.goto(base + "/echo")
    nav = json.loads(await resp.text())["headers"].get("x-routed") if resp else None
    await close(ctx, new, page)
    return ("works", "") if nav == "yes" else ("partial", f"x-routed={nav!r}")


async def c_response_body(browser: Browser, base: str) -> Result:
    """The Thingiverse route reads the site's own API answers from response events."""
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    bodies: list[str] = []

    async def on_response(resp: Any) -> None:
        if resp.url.endswith("/api/data"):
            try:
                bodies.append((await resp.body()).decode())
            except Exception as e:
                bodies.append(f"error: {str(e).splitlines()[0]}")

    page.on("response", on_response)
    async with page.expect_response("**/api/data", timeout=10000) as info:
        await page.goto(base + "/")
    resp = await info.value
    direct = await resp.json()
    await page.wait_for_timeout(300)
    await close(ctx, new, page)
    ok = direct.get("msg") == "late text arrived" and any("late text" in b for b in bodies)
    return ("works" if ok else "partial"), f"expect_response json={direct} events={bodies}"


async def c_multi_pages(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    pages = [await ctx.new_page() for _ in range(3)]
    paths = ["/", "/second", "/echo"]
    await asyncio.gather(*(p.goto(base + u) for p, u in zip(pages, paths, strict=True)))
    urls = [p.url.removeprefix(base) for p in pages]
    titles = [await p.title() for p in pages]
    for p in pages:
        await p.close()
    await close(ctx, new)
    return ("works", f"titles={titles}") if urls == paths else ("partial", f"urls={urls}")


async def c_context_isolation(browser: Browser, base: str) -> Result:
    a = await browser.new_context()
    b = await browser.new_context()
    await a.add_cookies([{"name": "who", "value": "a", "url": base + "/"}])
    pa, pb = await a.new_page(), await b.new_page()
    await pa.goto(base + "/second")
    await pb.goto(base + "/second")
    ca = (await echo(pa, base))["cookies"].get("who")
    cb = (await echo(pb, base))["cookies"].get("who")
    await a.close()
    await b.close()
    return ("works", "") if (ca, cb) == ("a", None) else ("partial", f"a={ca!r} b={cb!r}")


async def c_click_block(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.goto(base + "/")
    await page.evaluate(
        "document.body.insertAdjacentHTML('beforeend', "
        '\'<button id=btn style="display:block;width:100px;height:30px" '
        "onclick=\"location.href=\\'/second\\'\">go</button>')"
    )
    await page.click("#btn")
    await page.wait_for_url("**/second", timeout=10000)
    title = await page.title()
    await close(ctx, new, page)
    return ("works", "") if title == "probe second" else ("partial", f"title={title!r}")


async def _click_case(browser: Browser, base: str, markup: str) -> Result:
    """Put markup holding <a id=t href=/echo> into a page, click it, expect /echo."""
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.goto(base + "/second")
    await page.evaluate("(m) => document.body.insertAdjacentHTML('beforeend', m)", markup)
    rect = await page.evaluate(
        "(() => { const r = document.getElementById('t').getBoundingClientRect();"
        " return [r.width, r.height]; })()"
    )
    try:
        await page.click("#t", timeout=5000)
        await page.wait_for_url("**/echo", timeout=5000)
    except Exception as e:
        await close(ctx, new, page)
        return "missing", f"{first_lines(e, 1)}; link box={rect}"
    await close(ctx, new, page)
    return "works", f"link box={rect}"


async def c_click_link_in_text(browser: Browser, base: str) -> Result:
    return await _click_case(browser, base, '<p>Some text <a id="t" href="/echo">a link</a>.</p>')


async def c_click_link_bare(browser: Browser, base: str) -> Result:
    return await _click_case(browser, base, '<a id="t" href="/echo">a link</a>')


async def c_click_link_beside_img(browser: Browser, base: str) -> Result:
    markup = '<p><img src="/blank.png" alt=""> <a id="t" href="/echo">a link</a></p>'
    return await _click_case(browser, base, markup)


async def c_click_link_beside_input(browser: Browser, base: str) -> Result:
    return await _click_case(browser, base, '<p><input> <a id="t" href="/echo">a link</a></p>')


async def c_click_link_beside_button(browser: Browser, base: str) -> Result:
    markup = '<p><button>x</button> <a id="t" href="/echo">a link</a></p>'
    return await _click_case(browser, base, markup)


async def c_click_link_img_in_own_block(browser: Browser, base: str) -> Result:
    markup = '<div><p><img src="/blank.png" alt=""></p> <a id="t" href="/echo">a link</a></div>'
    return await _click_case(browser, base, markup)


async def c_go_back(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.goto(base + "/")
    await page.goto(base + "/second")
    await page.go_back()
    back = page.url.removeprefix(base)
    await page.go_forward()
    fwd = page.url.removeprefix(base)
    await close(ctx, new, page)
    return (
        ("works", "") if (back, fwd) == ("/", "/second") else ("partial", f"back={back} fwd={fwd}")
    )


async def c_storage_state_cookies(browser: Browser, base: str) -> Result:
    """Restore a storage_state that holds cookies only (no localStorage origins)."""
    state: Any = {
        "cookies": [
            {
                "name": "restored",
                "value": "yes",
                "domain": "127.0.0.1",
                "path": "/",
                "expires": -1,
                "httpOnly": False,
                "secure": False,
                "sameSite": "Lax",
            }
        ],
        "origins": [],
    }
    ctx = await browser.new_context(storage_state=state)
    page = await ctx.new_page()
    await page.goto(base + "/second")
    seen = (await echo(page, base))["cookies"].get("restored")
    await ctx.close()
    return ("works", "") if seen == "yes" else ("partial", f"cookie={seen!r}")


async def c_fill_type(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.goto(base + "/second")
    await page.evaluate("document.body.insertAdjacentHTML('beforeend', '<input id=q>')")
    await page.fill("#q", "hello")
    await page.press("#q", "End")
    await page.keyboard.type("!")
    v = await page.input_value("#q")
    await close(ctx, new, page)
    return ("works", "") if v == "hello!" else ("partial", f"value={v!r}")


async def c_init_script(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    await ctx.add_init_script("window.__probe = 'init'")
    page = await ctx.new_page()
    await page.goto(base + "/second")
    v = await page.evaluate("window.__probe")
    await close(ctx, new, page)
    return ("works", "") if v == "init" else ("partial", f"window.__probe={v!r}")


async def c_viewport(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    await page.set_viewport_size({"width": 1234, "height": 777})
    await page.goto(base + "/second")
    wh = await page.evaluate("[innerWidth, innerHeight]")
    await close(ctx, new, page)
    return ("works", "") if wh == [1234, 777] else ("partial", f"inner={wh}")


async def c_console(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()
    msgs: list[str] = []
    page.on("console", lambda m: msgs.append(m.text))
    await page.goto(base + "/second")
    await page.evaluate("console.log('probe-log')")
    await page.wait_for_timeout(200)
    await close(ctx, new, page)
    return ("works", "") if "probe-log" in msgs else ("partial", f"msgs={msgs}")


async def c_frames(browser: Browser, base: str) -> Result:
    ctx, new = await fresh(browser)
    page = await ctx.new_page()

    async def handler(route: Any) -> None:
        await route.fulfill(
            content_type="text/html", body=f'<iframe src="{base}/second"></iframe><p>outer</p>'
        )

    await page.route("**/framed", handler)
    await page.goto(base + "/framed", wait_until="load")
    await page.wait_for_timeout(300)
    titles = [await f.title() for f in page.frames]
    await close(ctx, new, page)
    ok = len(titles) == 2 and "probe second" in titles
    return ("works" if ok else "partial"), f"frames={titles}"


CHECKS: dict[str, Check] = {
    "default context": c_default_context,
    "new_context": c_new_context,
    "goto, wait for load": c_goto_load,
    "goto, wait for networkidle": c_networkidle,
    "wait_for_function / selector": c_wait_for_selector,
    "evaluate JS": c_evaluate,
    "page.content() HTML": c_content,
    "cookies: add_cookies sent": c_cookies_add,
    "cookies: read back": c_cookies_read,
    "storage_state save (cookies + localStorage)": c_storage_state_save,
    "storage_state restore with localStorage": c_storage_state_restore,
    "storage_state restore, cookies only": c_storage_state_cookies,
    "cookies: clear": c_clear_cookies,
    "extra request headers": c_extra_headers,
    "user agent override": c_user_agent,
    "response status and headers": c_response_headers,
    "request headers in network events": c_request_headers,
    "screenshot (viewport, full, element)": c_screenshot,
    "route: fulfill XHR": c_route_fulfill,
    "route: fulfill document": c_route_document,
    "route: abort": c_route_abort,
    "route: continue with headers": c_route_continue_headers,
    "response events and body": c_response_body,
    "multiple pages, one context": c_multi_pages,
    "two contexts, cookie isolation": c_context_isolation,
    "click a block element": c_click_block,
    "click a link inside text (<p>)": c_click_link_in_text,
    "click a bare link in <body>": c_click_link_bare,
    "click a link beside an <img> (same parent)": c_click_link_beside_img,
    "click a link beside an <input> (same parent)": c_click_link_beside_input,
    "click a link beside a <button> (same parent)": c_click_link_beside_button,
    "click a link after an <img> in its own block": c_click_link_img_in_own_block,
    "go_back / go_forward": c_go_back,
    "fill, press, keyboard.type": c_fill_type,
    "add_init_script": c_init_script,
    "viewport size": c_viewport,
    "console events": c_console,
    "iframes": c_frames,
}


async def run_checks(browser: Browser, base: str) -> list[dict[str, Any]]:
    out = []
    for name, check in CHECKS.items():
        t0 = time.monotonic()
        try:
            status, detail = await asyncio.wait_for(check(browser, base), CHECK_TIMEOUT_S)
        except Exception as e:
            status, detail = "missing", f"{type(e).__name__}: {first_lines(e)}"[:300]
        out.append(
            {
                "check": name,
                "status": status,
                "detail": detail,
                "s": round(time.monotonic() - t0, 2),
            }
        )
        print(f"{status:8} {name}: {detail}", file=sys.stderr, flush=True)
    return out


def token_check(obs: Obscura | None) -> dict[str, Any]:
    """CDP discovery must refuse a client without the bearer token."""
    name = "CDP token required (401 without it)"
    if obs is None:
        return {"check": name, "status": "n/a", "detail": "launched browser, no CDP server", "s": 0}

    def get(headers: dict[str, str]) -> int:
        url = obs.http_url + "/json/version"  # always http://127.0.0.1
        req = urllib.request.Request(url, headers=headers)  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    without, with_token = get({}), get(obs.headers)
    status = "works" if (without, with_token) == (401, 200) else "partial"
    return {
        "check": name,
        "status": status,
        "detail": f"no token={without} token={with_token}",
        "s": 0,
    }


async def connect(p: Playwright, engine: str, workdir: Path) -> tuple[Browser, Obscura | None]:
    if engine == "chromium":
        return await p.chromium.launch(headless=True), None
    binary = env_binary("OBSCURA_BIN")
    server = Obscura(binary, workdir, stealth=engine == "obscura", allow_private=True)
    server.start()
    browser = await p.chromium.connect_over_cdp(server.http_url, headers=server.headers)
    return browser, server


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", choices=["obscura", "obscura-nostealth", "chromium"], required=True)
    ap.add_argument(
        "--workdir", type=Path, required=True, help="throwaway dir for the obscura child"
    )
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    server, base = fixture_server.start()
    async with async_playwright() as p:
        browser, obs = await connect(p, args.engine, args.workdir)
        try:
            results = [token_check(obs), *await run_checks(browser, base)]
            version = browser.version
        finally:
            try:
                await browser.close()
            except Exception as e:
                print(f"close: {e}", file=sys.stderr)
            if obs:
                obs.stop()
    server.shutdown()
    args.out.write_text(
        json.dumps({"engine": args.engine, "version": version, "checks": results}, indent=1)
    )


if __name__ == "__main__":
    asyncio.run(main())
