# Obscura spike (S4.4 check)

Can Obscura serve as an optional `BrowserProvider` over CDP, driven by a pinned
Playwright client? This spike measured that on 2026-12-12. Nothing from it goes
into `src/`.

**Verdict: yes, as an optional engine, off by default, with five known gaps.**
The page API that routes use works through `connect_over_cdp`. That covers
navigation, evaluate, HTML, cookies, routing, response bodies, screenshots and
several pages at once. On the public pages it gave the same body text as
Chromium, and it read both Amazon variant pages fully. It cannot replace the
Chromium step, because of these five gaps:

1. **`networkidle` comes too early.** It fires with `load`, before XHRs started by script.
2. **localStorage does not restore.** A `storage_state` with localStorage fails on
   `Network.setBypassServiceWorker` (-32601).
3. **Header and UA overrides do nothing on the stealth build.**
4. **Some links cannot be clicked.** A link that shares its parent element with an
   `<img>`, `<input>` or `<button>` gets no layout box.
5. **Network events carry no request headers.**

On Thingiverse the stealth build got past Cloudflare, but the site's app never
rendered.

"Stealth" below means the stealth build run with `--stealth`. "Plain" means the
plain build without it. The spike did not separate the build from the flag.

## What was tested

| Item | Value |
|---|---|
| Release | `h4ckf0r0day/obscura` tag `v0.2.9`, commit `96b49561f5682443c560bd602829360d81b7b25f`, published 2026-12-10 |
| Stealth asset | `obscura-x86_64-linux-stealth.tar.gz`, sha256 `4404ed0ca6f96152a1f57aae2dc3dd41e138da16ac5182d03cdec97a2de28d2f` |
| Plain asset | `obscura-x86_64-linux.tar.gz`, sha256 `c96b3997f6a9993b113d3f680d4c0799583dace51bc6329803b34d9ec9c71b25` |
| Check | Both hashes match the release `SHA256SUMS` and the GitHub asset digests |
| Licence | Apache-2.0 (repo licence file and `Cargo.toml` at the tag). In-process use would be allowed; the plan runs it as a server anyway. Third-party licences of code linked into the binary were not checked |
| Contents | Two binaries, `obscura` and `obscura-worker`. They need only glibc and libstdc++. 158 MB unpacked (stealth), 151 MB (plain) |
| Client | Python 3.14, Playwright 1.66.0, `chromium.connect_over_cdp` |
| Control | Chromium headless shell 160.0.8195.19 (Playwright revision 1259), launched by Playwright |

The pin is in `pin.toml`, in the same shape as the planned
`[engines.obscura-stealth]` entry.

## How it was run

- `launch.py` starts `obscura [--stealth] serve --port <free port> --ready-file ... --storage-dir ... --quiet`.
  It gives the child its own `HOME` and XDG dirs in a throwaway work dir.
  Nothing was written to the user's home.
- The CDP token is made in memory (`secrets.token_urlsafe(32)`). It is passed as
  `OBSCURA_CDP_TOKEN` in the child's environment.
  Playwright connects with `headers={"Authorization": "Bearer ..."}`.
- `probe.py` runs 38 Playwright checks plus a CDP token check against a loopback
  test site (`fixture_server.py`).
  A check is "works" only when its effect is seen at the server or in the page.
  It is "missing" when the call fails or returns with no effect at all.
  It is "partial" when only part of the effect shows.
  The same probe runs against Chromium as a control.
- `compare.py` fetches 11 public corpus URLs: one pass per engine, spaced by the
  corpus `pace_s`. It uses no sessions, no AliExpress and no retries.
  Amazon was fetched only by the stealth build and Chromium.
  With `--keep-html` it saves every page outside the repo, so numbers can be
  counted again without a refetch.
- `compare.py --only thingiverse-benchy --engines obscura-stealth --wait-text 3DBenchy`
  is the Thingiverse follow-up. It waits up to 20 s for the text in the body.
- `fingerprint.py` records what each engine shows to a site. It removes host
  values itself (`redact()`).
- `report.py --write` fills every table below from `results/*.json`. Only the
  "evidence" column is written by hand. A test checks that this file holds
  exactly what `report.py` builds.

## Capability table

From `results/probe-*.json`. "evidence" names the CDP method behind a status,
from `DEBUG=pw:protocol` logs. The probe does not record anything marked "(by hand)".

<!-- report:probe -->
| check | chromium | obscura-stealth | obscura-plain | evidence |
|---|---|---|---|---|
| `CDP token required (401 without it)` | n/a | works | works | `GET /json/version`: 401 without the bearer token, 200 with it. (by hand) The WebSocket upgrade checks the same header (`server.rs` at the tag) |
| `default context` | missing | works | works | A browser launched by Playwright has none; not a gap |
| `new_context` | works | works | works |  |
| `goto, wait for load` | works | works | works |  |
| `goto, wait for networkidle` | works | partial | partial | `Page.lifecycleEvent` `networkIdle` comes in the same millisecond as `load`, before the page's 300 ms XHR |
| `wait_for_function / selector` | works | works | works | The working replacement for `networkidle` |
| `evaluate JS` | works | works | works |  |
| `page.content() HTML` | works | works | works | Live DOM, read after a wait on the DOM |
| `cookies: add_cookies sent` | works | works | works |  |
| `cookies: read back` | works | works | works |  |
| `storage_state save (cookies + localStorage)` | works | works | works |  |
| `storage_state restore with localStorage` | works | missing | missing | `Network.setBypassServiceWorker` replies -32601 "Unknown Network method"; Playwright aborts the restore |
| `storage_state restore, cookies only` | works | works | works | `Storage.setCookies`. localStorage can be put back with `add_init_script` instead |
| `cookies: clear` | works | works | works |  |
| `extra request headers` | works | missing | partial | Stealth: `Network.setExtraHTTPHeaders` replies `{}` and no header is sent. Plain: sent on navigation, not on `fetch()`. Workaround: `route.continue_(headers=)` |
| `user agent override` | works | missing | works | Stealth: `Emulation.setUserAgentOverride` replies `{}`; the profile UA stays |
| `response status and headers` | works | works | works |  |
| `request headers in network events` | works | missing | missing | `Network.requestWillBeSent` carries `"headers": {}`. The server still gets the full set |
| `screenshot (viewport, full, element)` | works | works | works | `Page.captureScreenshot`; the PNG is decoded and has real pixels |
| `route: fulfill XHR` | works | works | works | `Fetch.enable`, `Fetch.fulfillRequest` |
| `route: fulfill document` | works | works | works |  |
| `route: abort` | works | works | works | `Fetch.failRequest`; `requestfailed` fires for the image |
| `route: continue with headers` | works | works | works | `Fetch.continueRequest`. The way to add headers on the stealth build |
| `response events and body` | works | works | works | `Network.getResponseBody`. The Thingiverse route needs it |
| `multiple pages, one context` | works | works | works |  |
| `two contexts, cookie isolation` | works | works | works |  |
| `click a block element` | works | works | works |  |
| `click a link inside text (<p>)` | works | works | works |  |
| `click a bare link in <body>` | works | works | works |  |
| `click a link beside an <img> (same parent)` | works | missing | missing | The link gets a zero box (`getBoundingClientRect()` all 0), so `click` waits for visible until the timeout. (by hand) `force=True` fails with "Element is outside of the viewport" and `dispatch_event("click")` does not follow the link. Use `goto(href)` |
| `click a link beside an <input> (same parent)` | works | missing | missing | As beside an `<img>` |
| `click a link beside a <button> (same parent)` | works | missing | missing | As beside an `<img>` |
| `click a link after an <img> in its own block` | works | works | works | With the `<img>` in its own block, the link has a box again |
| `go_back / go_forward` | works | works | works |  |
| `fill, press, keyboard.type` | works | works | works | `Input.insertText`, `Input.dispatchKeyEvent` |
| `add_init_script` | works | works | works | `Page.addScriptToEvaluateOnNewDocument` |
| `viewport size` | works | works | works | `Emulation.setDeviceMetricsOverride` |
| `console events` | works | works | works | `Runtime.consoleAPICalled` |
| `iframes` | works | works | works |  |
<!-- /report:probe -->

The default context shows "missing" for Chromium only because a launched browser
has none.

The click rows show the real trigger of gap 4: a link fails when it shares its
parent with an `<img>`, `<input>` or `<button>`. A link in text, a bare link in
`<body>` and a link after an `<img>` that sits in its own block all work. Other
inline-block elements were not tried.

## Live numbers

Body text is `metrics.html_text` on `page.content()`, the same for every engine.
The `<title>` is not part of it: `must_contain` must not pass on a title alone.
"load s" is `goto(wait_until="load")`. "total s" adds:

- a `networkidle` wait (15 s cap);
- a ready selector on the quotes pages (20 s cap);
- a fixed 1.5 s settle.

There was one pass each, so treat the times as rough.

<!-- report:summary -->
| engine | pages | median load s | sum load s | all text found | highest RSS after a page, MB |
|---|---|---|---|---|---|
| chromium | 11 | 0.63 | 8.1 | 9 | - |
| obscura-stealth | 11 | 1.02 | 24.9 | 9 | 169 |
| obscura-plain | 9 | 0.97 | 6.8 | 7 | 113 |
<!-- /report:summary -->

<!-- report:live -->
| case | engine | HTTP | body text chars | load s | total s | missing | notes |
|---|---|---|---|---|---|---|---|
| example-domain | chromium | 200 | 911 | 0.14 | 2.14 | Example Domain | - |
| example-domain | obscura-stealth | 200 | 911 | 0.09 | 2.11 | Example Domain | - |
| example-domain | obscura-plain | 200 | 911 | 0.07 | 2.09 | Example Domain | - |
| wikipedia-article | chromium | 200 | 40470 | 0.24 | 2.56 | - | - |
| wikipedia-article | obscura-stealth | 200 | 31172 | 0.81 | 2.84 | - | - |
| wikipedia-article | obscura-plain | 200 | 31172 | 0.75 | 2.77 | - | - |
| python-docs-asyncio-task | chromium | 200 | 46498 | 0.15 | 2.16 | - | - |
| python-docs-asyncio-task | obscura-stealth | 200 | 46498 | 0.23 | 2.25 | - | - |
| python-docs-asyncio-task | obscura-plain | 200 | 46498 | 0.3 | 2.32 | - | - |
| hn-front | chromium | 200 | 3599 | 0.81 | 2.83 | - | - |
| hn-front | obscura-stealth | 200 | 3599 | 1.13 | 3.14 | - | - |
| hn-front | obscura-plain | 200 | 3599 | 1.11 | 3.13 | - | - |
| books-product | chromium | 200 | 1476 | 0.72 | 2.73 | - | - |
| books-product | obscura-stealth | 200 | 1476 | 1.02 | 3.04 | - | - |
| books-product | obscura-plain | 200 | 1476 | 1.07 | 3.09 | - | - |
| quotes-js | chromium | 200 | 1485 | 0.77 | 2.79 | - | quotes=10 |
| quotes-js | obscura-stealth | 200 | 1485 | 1.02 | 3.05 | - | quotes=10 |
| quotes-js | obscura-plain | 200 | 1485 | 1.01 | 3.04 | - | quotes=10 |
| quotes-js-delayed | chromium | 200 | 1485 | 0.63 | 12.48 | - | quotes=10 |
| quotes-js-delayed | obscura-stealth | 200 | 1485 | 1.09 | 12.97 | - | quotes=10 |
| quotes-js-delayed | obscura-plain | 200 | 1485 | 0.97 | 12.84 | - | quotes=10 |
| thingiverse-benchy | chromium | 403 | 332 | 0.26 | 16.79 | 3DBenchy | block=cloudflare; idle timeout; xhr=www.thingiverse.com:1,challenges.cloudflare.com:3 |
| thingiverse-benchy | obscura-stealth | 200 | 0 | 0.48 | 2.5 | 3DBenchy | - |
| thingiverse-benchy | obscura-plain | 403 | 332 | 0.15 | 2.43 | 3DBenchy | block=cloudflare; xhr=www.thingiverse.com:1,challenges.cloudflare.com:1 |
| pmc-article-page | chromium | 203 | 51472 | 0.15 | 3.09 | - | xhr=pmc.ncbi.nlm.nih.gov:1,cdn.ncbi.nlm.nih.gov:1 |
| pmc-article-page | obscura-stealth | 203 | 51472 | 0.16 | 2.29 | - | xhr=pmc.ncbi.nlm.nih.gov:1,cdn.ncbi.nlm.nih.gov:1 |
| pmc-article-page | obscura-plain | 200 | 51472 | 1.39 | 3.42 | - | xhr=cdn.ncbi.nlm.nih.gov:1 |
| amazon-variants-1d | chromium | 200 | 19847 | 2.18 | 18.83 | - | variants=2; idle timeout; xhr=www.amazon.co.uk:5,m.media-amazon.com:5 |
| amazon-variants-1d | obscura-stealth | 200 | 22564 | 7.46 | 11.58 | - | variants=2; xhr=m.media-amazon.com:1,www.amazon.co.uk:1 |
| amazon-variants-2d | chromium | 200 | 47575 | 2.07 | 18.8 | - | variants=36; idle timeout; xhr=www.amazon.co.uk:7,m.media-amazon.com:8 |
| amazon-variants-2d | obscura-stealth | 200 | 46780 | 11.43 | 18.36 | - | variants=36; xhr=m.media-amazon.com:1,www.amazon.co.uk:1 |
<!-- /report:live -->

Thingiverse follow-up (stealth only, 20 s wait for "3DBenchy" in the body):

<!-- report:followup -->
| case | engine | HTTP | body text chars | load s | total s | missing | notes |
|---|---|---|---|---|---|---|---|
| thingiverse-benchy | obscura-stealth | 200 | 0 | 0.47 | 22.57 | 3DBenchy | wait text found=False |
<!-- /report:followup -->

What the numbers say:

- **Same body text as Chromium** on every page that loaded, with two exceptions
  that come from the site:
  - Wikipedia showed Chromium a fundraising banner (about 9 000 chars) that it
    shows at random. Without it, the text is the same.
  - Amazon served the two engines different extras: other product carousels
    (sponsored products against "customers also viewed"), and a cookie banner
    for Chromium on the 2d page. The variant data matched exactly.
- **example.com** names itself only in its `<title>` now, so "Example Domain" is
  missing from the body text on all three engines. That is the site, not an engine.
- **Script shells render.** `quotes-js` and `quotes-js-delayed` gave all 10 quotes
  on both builds. The wait was a selector, not `networkidle`.
- **Amazon variants read fully.** The stealth build got 2 rows (1d) and 36 rows (2d),
  the same as Chromium and the recorded fixtures. There was no soft block on either
  engine. The stealth build's `load` came about 3 to 6 times later (7.5 s and
  11.4 s, against about 2.1 s for Chromium). Its total time was still lower or the
  same, because Chromium hit the 15 s `networkidle` cap.
- **PMC:** all three got the article text (51472 chars). Chromium and the stealth
  build got HTTP 203, the status of the proof-of-work page, yet ended with the
  article. So they most likely solved the challenge in the page (inferred, not
  traced). The plain build got a 200 at once.
- **Thingiverse: no engine got the content.** Chromium and the plain build got a 403
  and called `challenges.cloudflare.com`: a Cloudflare challenge. The stealth build
  got a 200 with no challenge markers. This was the same 41 KB app shell that plain
  HTTP gets (the corpus fixture), so it passed Cloudflare. Even with a 20 s wait, the
  site's Next.js app did not render. It made no XHR or fetch call and raised no page
  errors. The body stayed empty, and only the `<title>` names the thing. Why the
  app does not start on Obscura is not known. The Thingiverse route reads the site's
  own API calls, so it cannot move to Obscura.
- **Speed:** a cold start to the ready file takes about 0.01 s (5 runs per build,
  polled every 5 ms). Idle RSS is about 25 MB (stealth) and 22 MB (plain). The
  highest RSS read after a page (with the context closed) was 169 MB (stealth,
  Amazon). `rss_mb` adds the main process and its direct children; no
  `obscura-worker` process appeared in these runs. Median `load` was 1.02 s for
  the stealth build, against Chromium's 0.63 s. Obscura is not faster per page
  here. It is lighter to start and to keep.

## Stealth build notes

From `results/fingerprint.json`. `fingerprint.py` replaces the launched
Chromium's host-derived fields, and any engine value equal to the host's own,
with "(host value, not recorded)".

<!-- report:fingerprint -->
| signal | chromium | obscura-stealth | obscura-plain |
|---|---|---|---|
| User-Agent header | Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/160.0.8195.19 Safari/537.36 | Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36 | Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 |
| sec-ch-ua | "Chromium";v="160", "HeadlessChrome";v="160", "Not)A;Brand";v="99" | "Not:A-Brand";v="99", "Google Chrome";v="145", "Chromium";v="145" | "Google Chrome";v="143", "Chromium";v="143", "Not A(Brand";v="24" |
| sec-ch-ua-platform | "Linux" | "Windows" | "Windows" |
| accept-language | - | en-US,en;q=0.9 | en-US,en;q=0.9 |
| navigator webdriver | true | false | false |
| navigator platform | "Linux x86_64" | "Win32" | "Win32" |
| navigator windowChrome | "undefined" | "object" | "object" |
| navigator plugins | 0 | 5 | 5 |
| navigator hardwareConcurrency | "(host value, not recorded)" | 8 | 8 |
| navigator deviceMemory | "(host value, not recorded)" | 4 | 4 |
| navigator languages | "(host value, not recorded)" | ["en-US", "en"] | ["en-US", "en"] |
| navigator timezone | "(host value, not recorded)" | "Europe/Berlin" | "Europe/Berlin" |
| navigator webgl | "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero) (0x0000C0DE)), SwiftShader driver)" | null | null |
| HTTP version to the TLS echo | h2 | h2 | HTTP/1.1 |
| JA4 | t13d1516h2_8daaf6152771_806a8c22fdea | t13d1516h2_8daaf6152771_d8a2da3f94cd | t13d1011h1_61a7ad8aa9b6_3fcd1a44f3e3 |
| JA3 hash | f6a014b307348f8841e46bb3c2eca8cc | 2b733042e38a7b0e3d91a14e8fcd1bce | 0b8be45e22224f9ece50d5d0334be47c |
| HTTP/2 Akamai hash | 52d84b11737d980aef856699f885ca86 | 52d84b11737d980aef856699f885ca86 | - |
<!-- /report:fingerprint -->

- **The stealth build is a full identity:** Chrome 145 on Windows. Its headers,
  client hints, navigator, TLS and HTTP/2 agree with each other. Its cipher list
  and HTTP/2 settings match real Chrome. The JA4 extension hash differs from
  Chrome 160's, which is plausible for an older Chrome.
- **The plain build is easy to spot.** Its UA says Chrome, but it speaks HTTP/1.1
  with a non-Chrome TLS hello.
- **Some profile values change between runs.** `hardwareConcurrency` was 16
  (stealth) and 2 (plain) in the first run of the day, and 8 for both in this one.
- **The stealth build sets its own headers and UA.** Playwright's UA and
  `extra_http_headers` options do nothing there. Where a route needs a header (for
  example `Accept-Language`), it must add it with `route.continue_(headers=)`.
  `--platform` and `--user-agent` on the command line are the other knobs.
- **Gaps a careful site could see:**
  - no WebGL;
  - a fixed timezone that need not match the exit IP;
  - links with no layout box next to images, inputs and buttons.
- **It passed Cloudflare on Thingiverse** where headless Chromium and the plain
  build got a challenge.

## Fit with the plan

Against `BrowserProvider.run_page(url, opts, action(Page))` and the planned caps:

- **`run_page` shape:** fits. The provider connects with the pinned Playwright
  client, opens `new_context()` and a page, runs the route's action, and closes the
  context. A route moves to Obscura only if its action avoids the gaps above. The plan
  already says this: Page API only, and the corpus must show the same result.
- **`js_render`:** yes, with one change. On this engine the provider must not wait
  for `networkidle`. It must wait for a selector or a text-stability check.
- **`stealth`:** yes for TLS, HTTP/2 and navigator consistency. It passed Cloudflare
  on Thingiverse where Chromium did not (one site). There, passing the gate was not
  enough: the site's app did not render.
- **`browser_session`:** cookie sessions only. Cookie injection and read-back work. A
  full `storage_state` with localStorage does not restore. The provider can restore
  cookies with `add_cookies` and localStorage with `add_init_script`.

For the supervisor (S1):

- **Token:** Obscura reads `OBSCURA_CDP_TOKEN` only from its environment (at least 32
  bytes). It has no stdin or fd option. The secrets rule says secrets travel through
  stdin, a pipe or a memfd. The child's environment is readable only by the same
  user through `/proc/<pid>/environ`, but it is not one of the allowed channels.
  This needs a decision: accept an env var for a per-start token, or ask upstream
  for a `--cdp-token-fd`.
- **Health:** `GET /json/version` with the bearer header returns `Browser: Chrome/145.0.0.0`.
  Without the header it returns 401. That fits `health = { kind = "cdp-version" }`
  if the health check sends the header.
- **Readiness:** use `--ready-file`. It is written after V8 starts and holds JSON with
  `pid`, `host`, `port` and `websocket_path`, so the supervisor needs no port polling.
- **Flags to pass:** `--storage-dir <store dir>`, `--quiet`, and a loopback `--host`
  (the default). `--allow-private-network` is only for tests. By default Obscura
  blocks loopback and RFC 1918 targets, which is the right default for a router.

## Recommendation

1. Add `obscura-stealth` as an optional `BrowserProvider` with `enabled = false`, pinned as in `pin.toml`.
2. Give it its own wait strategy, without `networkidle`.
3. Keep these out of any route action that targets it:
   - clicks on links that share a parent with an `<img>`, `<input>` or `<button>` (use `goto(href)` instead);
   - header and UA options;
   - localStorage restore.
4. Do not move the Thingiverse or AliExpress routes to it.
   - Thingiverse: it passed Cloudflare, but the app did not render.
   - AliExpress: not tried (no sessions in this spike).
5. Use it as the S7.3 "second opinion" after a script-shell http page. It starts in
   about 0.01 s, uses about 25 MB idle, and matched Chromium's body text on every
   page that loaded.

## Reproduce

Everything runs from the repo root. `W` is a throwaway work dir outside the home folder.

```sh
# release binaries (check against pin.toml)
gh release download v0.2.9 -R h4ckf0r0day/obscura -D "$W/dl" \
  -p obscura-x86_64-linux-stealth.tar.gz -p obscura-x86_64-linux.tar.gz -p SHA256SUMS
# Chromium for the control run
PLAYWRIGHT_BROWSERS_PATH="$W/pw" uv run playwright install chromium-headless-shell

export PLAYWRIGHT_BROWSERS_PATH="$W/pw"
R=spikes/obscura/results
OBSCURA_BIN=<stealth obscura> uv run spikes/obscura/probe.py --engine obscura --workdir "$W/p" --out $R/probe-obscura-stealth.json
OBSCURA_BIN=<plain obscura> uv run spikes/obscura/probe.py --engine obscura-nostealth --workdir "$W/p2" --out $R/probe-obscura-plain.json
uv run spikes/obscura/probe.py --engine chromium --workdir "$W/p3" --out $R/probe-chromium.json
export OBSCURA_BIN=<stealth obscura> OBSCURA_PLAIN_BIN=<plain obscura>
uv run spikes/obscura/compare.py --workdir "$W/l" --keep-html "$W/html" --out $R/live.json
uv run spikes/obscura/compare.py --workdir "$W/l2" --only thingiverse-benchy \
  --engines obscura-stealth --wait-text 3DBenchy --out $R/thingiverse-stealth.json
uv run spikes/obscura/fingerprint.py --workdir "$W/f" --out $R/fingerprint.json
uv run spikes/obscura/report.py --write
```

`compare.py` fetches live pages. Follow the corpus `[run]` policy: at most 2 runs
a day, and stop on an Amazon soft block. These results come from the second full
run of 2026-12-12. `tests/spikes/test_obscura.py` covers the offline parts. With
`OBSCURA_BIN` set, `-m host` also runs the probe.
