# Obscura spike (S4.4 check)

Can Obscura serve as an optional `BrowserProvider` over CDP, driven by a pinned
Playwright client? This spike measured that on 2026-12-12. Nothing from it goes
into `src/`.

**Verdict: yes, as an optional engine, off by default, with five known gaps.**
The page API that routes use works through `connect_over_cdp`: navigation,
evaluate, HTML, cookies, routing, response bodies, screenshots and several pages
at once. On the public pages it gave the same text as Chromium, and it read both
Amazon variant pages fully. It cannot replace the Chromium step: the waits,
some clicks and the header overrides below behave differently. On Thingiverse
the stealth build got past Cloudflare, but the site's app never rendered.

"Stealth" below means the stealth build run with `--stealth`; "plain" means the
plain build without it. The spike did not separate the build from the flag.

## What was tested

| Item | Value |
|---|---|
| Release | `h4ckf0r0day/obscura` tag `v0.2.9`, commit `96b49561f5682443c560bd602829360d81b7b25f`, published 2026-12-10 |
| Stealth asset | `obscura-x86_64-linux-stealth.tar.gz`, sha256 `4404ed0ca6f96152a1f57aae2dc3dd41e138da16ac5182d03cdec97a2de28d2f` |
| Plain asset | `obscura-x86_64-linux.tar.gz`, sha256 `c96b3997f6a9993b113d3f680d4c0799583dace51bc6329803b34d9ec9c71b25` |
| Check | Both hashes match the release `SHA256SUMS` and the GitHub asset digests |
| Licence | Apache-2.0 (repo licence file). In-process use would be allowed; the plan runs it as a server anyway |
| Contents | Two static-ish binaries, `obscura` and `obscura-worker`; they need only glibc and libstdc++. 158 MB unpacked (stealth), 151 MB (plain) |
| Client | Python 3.14, Playwright 1.66.0, `chromium.connect_over_cdp` |
| Control | Chromium headless shell 160.0.8195.19 (Playwright revision 1259), launched by Playwright |

The pin is in `pin.toml`, in the same shape as the planned
`[engines.obscura-stealth]` entry.

## How it was run

- `launch.py` starts `obscura [--stealth] serve --port <free port> --ready-file ... --storage-dir ... --quiet`.
  It gives the child its own `HOME` and XDG dirs in a throwaway work dir.
  Nothing was written to the user's home.
- The CDP token is made in memory (`secrets.token_urlsafe(32)`) and passed as
  `OBSCURA_CDP_TOKEN` in the child's environment.
  Playwright connects with `headers={"Authorization": "Bearer ..."}`.
- `probe.py` runs 31 checks against a loopback test site (`fixture_server.py`).
  A check counts as "works" only when its effect is seen at the server or in the page.
  The same probe runs against Chromium as a control.
  `DEBUG=pw:protocol` logs gave the failing CDP methods.
- `compare.py` fetches 11 public corpus URLs: one pass per engine, spaced by the corpus `pace_s`.
  One stealth-only follow-up fetch of Thingiverse used a 20 s wait for the page text
  (`results/thingiverse-stealth.json`).
  There were no sessions, no AliExpress and no retries.
  Amazon was fetched only by the stealth build and Chromium.
- `fingerprint.py` records what each engine shows to a site.
- `report.py` prints the tables below from `results/*.json`.

## Capability table

Status is from `results/probe-*.json`. "Failing CDP method" names the call whose
reply or effect is wrong.

| Need | Stealth | Plain | Failing CDP method, or what happens |
|---|---|---|---|
| Connect with token (`/json/version` + WS) | works | works | Without the bearer token: HTTP 401 on discovery and on the WebSocket |
| Default context (`browser.contexts[0]`) | works | works | |
| `new_context()` | works | works | `Target.createBrowserContext` |
| `goto`, wait for `load` | works | works | |
| `goto`, wait for `networkidle` | partial | partial | `Page.lifecycleEvent` `networkIdle` fires with the document, before XHRs started by script. On the probe page it returned after 0.5 s; the XHR content landed at 1.8 s |
| `wait_for_function`, `wait_for_selector`, `locator.wait_for` | works | works | The working replacement for `networkidle` |
| `evaluate`, `evaluate_handle`, promises | works | works | |
| `page.content()` HTML | works* | works* | Returns the live DOM. The probe marked it partial only because `networkidle` came early |
| `add_cookies`, sent on navigation and `fetch` | works | works | `Storage.setCookies` |
| Read cookies (Set-Cookie and `document.cookie`) | works | works | `Storage.getCookies` |
| `storage_state()` save (cookies + localStorage) | works | works | |
| `new_context(storage_state=...)` with cookies only | works | works | |
| `new_context(storage_state=...)` with localStorage origins | missing | missing | `Network.setBypassServiceWorker` returns -32601 "Unknown Network method"; Playwright aborts the restore |
| `clear_cookies` | works | works | `Storage.clearCookies` |
| Extra request headers (`set_extra_http_headers`) | missing | partial | Stealth: `Network.setExtraHTTPHeaders` returns OK but nothing is sent. Plain: applied to navigations, not to `fetch()` from the page |
| User agent override (`new_context(user_agent=)`) | missing | works | Stealth: `Emulation.setUserAgentOverride` returns OK; the stealth profile UA is still sent and shown in `navigator.userAgent` |
| Response status and headers | works | works | Request headers in events are empty: `Network.requestWillBeSent` carries `"headers": {}` |
| Screenshots: viewport, full page, element | works | works | `Page.captureScreenshot`; real pixels (the probe decodes the PNG) |
| Interception: `route.fulfill` on XHR and on the document | works | works | `Fetch.enable`, `Fetch.fulfillRequest` |
| Interception: `route.abort` | works | works | `Fetch.failRequest` |
| Interception: `route.continue_(headers=)` | works | works | `Fetch.continueRequest`. This is the way to add headers on the stealth build |
| Response events and `response.body()` (XHR) | works | works | `Network.getResponseBody`. The Thingiverse route depends on this |
| Several pages in one context, concurrent `goto` | works | works | |
| Two contexts, cookie isolation | works | works | |
| Click a block element (button, div) | works | works | `Input.dispatchMouseEvent` |
| Click an inline element inside a block (`<a>` in a `<p>`) | works | works | Has a layout box; `click` follows the link |
| Click an inline element that is a direct child of `<body>` | missing | missing | Inline content outside any block box gets a zero box (`getBoundingClientRect()` is all 0, `getClientRects()` is empty; the same for a bare `<span>`). Playwright waits for "visible" forever, `force=True` fails with "Element is outside of the viewport", and `dispatch_event("click")` does not follow the link. Use `goto(href)` |
| `go_back`, `go_forward` | works | works | |
| `fill`, `press`, `keyboard.type` | works | works | `Input.insertText`, `Input.dispatchKeyEvent` |
| `add_init_script` | works | works | `Page.addScriptToEvaluateOnNewDocument` |
| Viewport size | works | works | `Emulation.setDeviceMetricsOverride` |
| Console events | works | works | `Runtime.consoleAPICalled` |
| iframes | works | works | |

Chromium passed every check. It showed "missing" for the default context only
because a launched browser has none. The probe file names the second click row
"click an inline link"; its link sits directly in `<body>`. The row above it was
checked by hand on the same test site.

## Live numbers

Text length is the same reducer (`metrics.html_text`) run on `page.content()`
for every engine. The reducer kept `<title>` only from the `example-domain` rerun
on; the other rows were counted without it. Every engine on a row was counted
the same way, so the comparison holds, but today's reducer gives slightly
higher numbers (the HTML was not kept). "load s" is `goto(wait_until="load")`. "total s" adds a
`networkidle` wait (15 s cap), a ready selector for the quotes pages (20 s cap)
and a fixed 1.5 s settle. One pass each, so treat times as rough.

| engine | pages | median load s | sum load s | all text found | highest RSS after a page, MB |
|---|---|---|---|---|---|
| chromium | 11 | 0.75 | 8.9 | 10 | - |
| obscura-stealth | 11 | 0.97 | 25.7 | 10 | 174 |
| obscura-plain | 9 | 0.92 | 6.9 | 8 | 110 |

| case | engine | HTTP | text chars | load s | total s | missing | notes |
|---|---|---|---|---|---|---|---|
| example-domain | chromium | 200 | 926 | 0.12 | 2.12 | - | - |
| example-domain | obscura-stealth | 200 | 926 | 0.09 | 2.1 | - | - |
| example-domain | obscura-plain | 200 | 926 | 0.06 | 2.07 | - | - |
| wikipedia-article | chromium | 200 | 31172 | 0.26 | 2.35 | - | - |
| wikipedia-article | obscura-stealth | 200 | 31172 | 0.74 | 2.77 | - | - |
| wikipedia-article | obscura-plain | 200 | 31172 | 0.74 | 2.76 | - | - |
| python-docs-asyncio-task | chromium | 200 | 46498 | 0.13 | 2.15 | - | - |
| python-docs-asyncio-task | obscura-stealth | 200 | 46498 | 0.16 | 2.19 | - | - |
| python-docs-asyncio-task | obscura-plain | 200 | 46498 | 0.49 | 2.51 | - | - |
| hn-front | chromium | 200 | 3534 | 0.87 | 2.89 | - | - |
| hn-front | obscura-stealth | 200 | 3534 | 1.09 | 3.11 | - | - |
| hn-front | obscura-plain | 200 | 3534 | 1.09 | 3.11 | - | - |
| books-product | chromium | 200 | 1476 | 0.8 | 2.82 | - | - |
| books-product | obscura-stealth | 200 | 1476 | 3.83 | 20.37 | - | idle timeout |
| books-product | obscura-plain | 200 | 1476 | 1.19 | 3.2 | - | - |
| quotes-js | chromium | 200 | 1485 | 0.84 | 2.86 | - | quotes=10 |
| quotes-js | obscura-stealth | 200 | 1485 | 1.07 | 3.1 | - | quotes=10 |
| quotes-js | obscura-plain | 200 | 1485 | 0.92 | 2.95 | - | quotes=10 |
| quotes-js-delayed | chromium | 200 | 1485 | 0.75 | 12.61 | - | quotes=10 |
| quotes-js-delayed | obscura-stealth | 200 | 1485 | 0.97 | 12.84 | - | quotes=10 |
| quotes-js-delayed | obscura-plain | 200 | 1485 | 0.98 | 12.86 | - | quotes=10 |
| thingiverse-benchy | chromium | 403 | 332 | 0.27 | 16.81 | 3DBenchy | block=cloudflare; idle timeout; xhr=www.thingiverse.com:1,challenges.cloudflare.com:3 |
| thingiverse-benchy | obscura-stealth | 200 | 0 | 0.67 | 2.67 | 3DBenchy | block=cloudflare |
| thingiverse-benchy | obscura-plain | 403 | 332 | 0.17 | 2.5 | 3DBenchy | block=cloudflare; xhr=www.thingiverse.com:1,challenges.cloudflare.com:1 |
| pmc-article-page | chromium | 203 | 51472 | 0.14 | 2.85 | - | xhr=pmc.ncbi.nlm.nih.gov:1,cdn.ncbi.nlm.nih.gov:1 |
| pmc-article-page | obscura-stealth | 203 | 51472 | 0.15 | 2.28 | - | xhr=pmc.ncbi.nlm.nih.gov:1,cdn.ncbi.nlm.nih.gov:1 |
| pmc-article-page | obscura-plain | 200 | 51472 | 1.22 | 3.33 | - | xhr=cdn.ncbi.nlm.nih.gov:1 |
| amazon-variants-1d | chromium | 200 | 24281 | 2.32 | 19.05 | - | variants=2; idle timeout; xhr=www.amazon.co.uk:6,m.media-amazon.com:7 |
| amazon-variants-1d | obscura-stealth | 200 | 24353 | 7.05 | 11.15 | - | variants=2; xhr=m.media-amazon.com:1,www.amazon.co.uk:2 |
| amazon-variants-2d | chromium | 200 | 48113 | 2.38 | 19.11 | - | variants=36; idle timeout; xhr=www.amazon.co.uk:8,m.media-amazon.com:8 |
| amazon-variants-2d | obscura-stealth | 200 | 48838 | 9.92 | 18.26 | - | variants=36; xhr=m.media-amazon.com:1,www.amazon.co.uk:2 |

What the numbers say:

- **Same text as Chromium** on every page that loaded: the same character count
  on 8 cases, and within 2 % on the two Amazon pages.
- **Script shells render.** `quotes-js` and `quotes-js-delayed` gave all 10 quotes
  on both builds, once the wait was a selector, not `networkidle`.
- **Amazon variants read fully.** 2 of 2 rows (1d) and 36 rows (2d), the same as
  Chromium and the recorded fixtures. There was no soft block on either engine.
  The stealth build's `load` came 3 to 4 times later (7.1 s and 9.9 s against 2.3 s).
  Its total time was still the same or lower, because Chromium hit the 15 s
  `networkidle` cap.
- **PMC:** all three got the article text (51472 chars). Chromium and the stealth
  build got HTTP 203, the status of the proof-of-work page, yet ended with the
  article. So they most likely solved the challenge in the page (inferred, not
  traced). The plain build got a 200 at once.
- **Thingiverse: no engine got the content.** Chromium and the plain build got a
  403 and called `challenges.cloudflare.com`: a Cloudflare challenge. The stealth
  build got a 200 with no challenge markers, the same 41 KB app shell that plain
  HTTP gets (the corpus fixture). So it passed Cloudflare. The live table marks that
  row `block=cloudflare` only because the marker at that time also matched
  Cloudflare's `challenge-platform` script, which pages it lets through carry too.
  The marker is now fixed and tested on the fixture. In the follow-up fetch, with a
  20 s wait, the site's Next.js app still did not render. It made no XHR or
  fetch call, there were no page errors, and the body text stayed at the title.
  Why the app does not start on Obscura is not known. The Thingiverse route reads the
  site's own API calls, so it cannot move to Obscura.
- **Speed:** a cold start to the ready file takes 0.05 s. Idle RSS is 25 MB
  (stealth) and 21 MB (plain). The highest RSS read after a page (context closed)
  was 174 MB (stealth, Amazon).
  Median `load` was 0.97 s, against Chromium's 0.75 s. Obscura is not faster per
  page here; it is lighter to start and to keep.
- **One outlier:** `books-product` on the stealth build took 3.8 s to `load` and never
  reached `networkidle`. This was one sample only.

## Stealth build notes

From `results/fingerprint.json`. Host-specific values of the control browser are
not recorded.

| Signal | Chromium (headless shell) | Obscura stealth | Obscura plain |
|---|---|---|---|
| User-Agent | `HeadlessChrome/160` on Linux | Chrome 145 on Windows 10 | Chrome 143 on Windows 10 |
| `sec-ch-ua` brands | include `HeadlessChrome` | `Google Chrome` 145, matches UA | `Google Chrome` 143, matches UA |
| `navigator.webdriver` | true | false | false |
| `navigator.platform` | Linux x86_64 | Win32 | Win32 |
| `window.chrome` | undefined | object | object |
| plugins | 0 | 5 | 5 |
| hardwareConcurrency / deviceMemory | host | 16 / 4 | 2 / 4 |
| Timezone | host | Europe/Berlin, whatever the host | Europe/Berlin |
| WebGL renderer | SwiftShader | none (no WebGL context) | none |
| HTTP version to a TLS echo | h2 | h2 | HTTP/1.1 |
| JA4 | `t13d1516h2_8daaf6152771_806a8c22fdea` | `t13d1516h2_8daaf6152771_d8a2da3f94cd` | `t13d1011h1_61a7ad8aa9b6_3fcd1a44f3e3` |
| HTTP/2 Akamai hash | `52d84b11...` | `52d84b11...` (same as Chrome) | none |

- The stealth build is a full identity: a Chrome 145 on Windows with headers, client hints,
  navigator, TLS and HTTP/2 that agree with each other. Its cipher list and HTTP/2
  settings match real Chrome. The JA4 extension hash differs from Chrome 160's,
  which is plausible for an older Chrome.
- The plain build is easy to spot. Its UA says Chrome, but it speaks HTTP/1.1
  with a non-Chrome TLS hello.
- The stealth build sets its own headers and UA. Playwright's UA and `extra_http_headers`
  options do nothing there. Where a route needs a header (for example
  `Accept-Language`), it must add it with `route.continue_(headers=)`.
  `--platform` and `--user-agent` on the command line are the other knobs.
- Gaps a careful site could see: no WebGL, a fixed timezone that need not match
  the exit IP, and inline elements with no layout box.
- It passed Cloudflare on Thingiverse where headless Chromium and the plain build
  got a challenge.

## Fit with the plan

Against `BrowserProvider.run_page(url, opts, action(Page))` and the planned caps:

- **`run_page` shape:** fits. The provider connects with the pinned Playwright
  client, opens `new_context()` and a page, runs the route's action, and closes the
  context. A route moves to Obscura only if its action avoids the gaps above. The plan
  already says this: Page API only, and the corpus must show the same result.
- **`js_render`:** yes, with one change. The provider must not wait for `networkidle`
  on this engine: it must wait for a selector or a text-stability check.
- **`stealth`:** yes for TLS, HTTP/2 and navigator consistency. It passed Cloudflare on
  Thingiverse where Chromium did not (one fetch). Passing the gate is not enough there:
  the site's app did not render.
- **`browser_session`:** cookie sessions only. Cookie injection and read-back work. A full
  `storage_state` with localStorage does not restore (`Network.setBypassServiceWorker`).
  The provider can restore cookies with `add_cookies` and localStorage with
  `add_init_script`.

For the supervisor (S1):

- **Token:** Obscura reads `OBSCURA_CDP_TOKEN` only from its environment (at least 32
  bytes). It has no stdin or fd option. The secrets rule says secrets travel through
  stdin, a pipe or a memfd. The child's environment is readable only by the same
  user through `/proc/<pid>/environ`, but it is not one of the allowed channels.
  This needs a decision: accept an env var for a per-start token, or ask upstream
  for a `--cdp-token-fd`.
- **Health:** `GET /json/version` with the bearer header returns `Browser: Chrome/145.0.0.0`;
  without the token it returns 401. That fits `health = { kind = "cdp-version" }`
  if the health check sends the header.
- **Readiness:** use `--ready-file`. It is written after V8 starts and holds JSON with
  `pid`, `host`, `port` and `websocket_path`, so the supervisor needs no port polling.
- **Flags to pass:** `--storage-dir <store dir>`, `--quiet`, and a loopback `--host`
  (the default). `--allow-private-network` is only for tests: by default Obscura
  blocks loopback and RFC 1918 targets, which is the right default for a router.

## Recommendation

1. Add `obscura-stealth` as an optional `BrowserProvider`, `enabled = false`, pinned as in `pin.toml`.
2. Give it its own wait strategy, with no `networkidle`. Leave clicks on bare inline
   nodes, header and UA options and localStorage restore out of any route action that
   targets it.
3. Do not move the Thingiverse or AliExpress routes to it. On Thingiverse it passed
   Cloudflare, but the app did not render. AliExpress was not tried (no sessions in
   this spike).
4. Use it as the S7.3 "second opinion" after a script-shell http page. It starts in
   0.05 s, uses about 25 MB idle and matched Chromium's text on every page that loaded.

## Reproduce

Everything runs from the repo root. `W` is a throwaway work dir outside the home folder.

```sh
# release binaries (check against pin.toml)
gh release download v0.2.9 -R h4ckf0r0day/obscura -D "$W/dl" \
  -p obscura-x86_64-linux-stealth.tar.gz -p obscura-x86_64-linux.tar.gz -p SHA256SUMS
# Chromium for the control run
PLAYWRIGHT_BROWSERS_PATH="$W/pw" uv run playwright install chromium-headless-shell

export PLAYWRIGHT_BROWSERS_PATH="$W/pw"
OBSCURA_BIN=<stealth obscura> uv run spikes/obscura/probe.py --engine obscura --workdir "$W/p" --out probe.json
OBSCURA_BIN=<plain obscura> uv run spikes/obscura/probe.py --engine obscura-nostealth --workdir "$W/p2" --out probe-plain.json
uv run spikes/obscura/probe.py --engine chromium --workdir "$W/p3" --out probe-chromium.json
OBSCURA_BIN=<stealth> OBSCURA_PLAIN_BIN=<plain> uv run spikes/obscura/compare.py --workdir "$W/l" --out live.json
OBSCURA_BIN=<stealth> OBSCURA_PLAIN_BIN=<plain> uv run spikes/obscura/fingerprint.py --workdir "$W/f" --out fp.json
uv run spikes/obscura/report.py
```

`compare.py` fetches live pages. Follow the corpus `[run]` policy: at most 2 runs a
day, and stop on an Amazon soft block. `tests/spikes/test_obscura.py` covers the
offline parts. With `OBSCURA_BIN` set, `-m host` also runs the probe.
