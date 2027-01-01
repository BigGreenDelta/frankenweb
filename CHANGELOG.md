# Changelog

What changed for people who run Frankenweb, newest version first. How versions are
made: [docs/releasing.md](docs/releasing.md).

## 0.10.4

### Fixed

- The browser can read short article links when a page reloads itself after HTTP 401
  and the server redirects it to the full article address.
  ([#223](https://github.com/BigGreenDelta/frankenweb/pull/223))

## 0.10.3

### Fixed

- Plain text and HTML pages keep ordinary text containing `//` and `@`,
  including XPath expressions and code comments.
  ([#221](https://github.com/BigGreenDelta/frankenweb/pull/221))

## 0.10.2

### Fixed

- The stealth browser can read pages that load data late, including GitLab project
  READMEs. If the browser cannot compare the updated page, it keeps the first snapshot.
  ([#219](https://github.com/BigGreenDelta/frankenweb/pull/219))

## 0.10.1

### Fixed

- The browser waits for pending page data so it can read project READMEs that load late.
  The reader keeps page text behind open dialogs and joins issue numbers, handles
  and versions split across inline tags.
  ([#218](https://github.com/BigGreenDelta/frankenweb/pull/218))

## 0.10.0

### Changed

- The built-in page reader keeps dates, captions, lists of links and comments.
  Answers can be longer, especially on pages with long discussions.
  If `chains.local.toml` sets `main_content = "trafilatura"`, remove that line before the update.
  ([#217](https://github.com/BigGreenDelta/frankenweb/pull/217))

## 0.9.0

### New

- PDFs can now show tables with visible grid lines as Markdown, keeping
  empty cells and shared labels. Unclear tables stay in plain text.
  ([#211](https://github.com/BigGreenDelta/frankenweb/pull/211))

## 0.8.6

### Fixed

- Public pages that reload themselves after HTTP 401 return the new page and its status.
  ([#215](https://github.com/BigGreenDelta/frankenweb/pull/215))

## 0.8.5

### Fixed

- Pages such as Youla listings show the main content first and the popup
  notice after it.
  ([#213](https://github.com/BigGreenDelta/frankenweb/pull/213))
- Product cards keep names and prices together without the hidden widget data
  on pages such as Yandex Market.
  ([#213](https://github.com/BigGreenDelta/frankenweb/pull/213))

## 0.8.4

### Fixed

- Section headings stay in the text when an empty link points to the section.
  ([#214](https://github.com/BigGreenDelta/frankenweb/pull/214))
- Lists keep linked story titles with their dates and separate the date from its label.
  ([#214](https://github.com/BigGreenDelta/frankenweb/pull/214))

## 0.8.3

### Fixed

- Product pages show the selected offer's price and stock.
  ([#210](https://github.com/BigGreenDelta/frankenweb/pull/210))
- Articles keep dates and picture captions. Inline code stays in its sentence.
  ([#210](https://github.com/BigGreenDelta/frankenweb/pull/210))

## 0.8.2

### Fixed

- Empty searches name the engines SearXNG says failed.
  ([#209](https://github.com/BigGreenDelta/frankenweb/pull/209))
- An unavailable eBay item no longer looks like an access block.
  ([#209](https://github.com/BigGreenDelta/frankenweb/pull/209))
- The HTTP reader tries a page's own Markdown when the HTML is a shell or too short.
  ([#209](https://github.com/BigGreenDelta/frankenweb/pull/209))

## 0.8.1

### Fixed

- The general reader keeps short text in rows, including scores, prices and specs,
  with or without icons.
  ([#207](https://github.com/BigGreenDelta/frankenweb/pull/207))

## 0.8.0

### New

- Reviews and buying guides now show each score from the page's structured data
  on its own line, with the product, scale and publisher when given.
  ([#205](https://github.com/BigGreenDelta/frankenweb/pull/205))
- Customer averages include the number of ratings when given. On single-product
  pages, `product_facts` also gives the review score and customer average separately.
  A missing scale defaults to 5 under schema.org.
  ([#205](https://github.com/BigGreenDelta/frankenweb/pull/205))

## 0.7.1

### Changed

- Pages with a subscription notice now return the page text, including the notice.
  ([#206](https://github.com/BigGreenDelta/frankenweb/pull/206))

## 0.7.0

### New

- An RTINGS review page that a browser has filled in now reads as the review: scores, test
  results as tables, and the text, without menus, prices and sign-up boxes. The page's own line
  about the free reviews left becomes a warning. This is the reader only: Frankenweb does not
  open these pages in a browser yet, so by default the answer is still `partial`, "the review
  is filled in by script and was not read".
  ([#204](https://github.com/BigGreenDelta/frankenweb/pull/204))

### Fixed

- An RTINGS page with visitors' comments but an empty review is `partial` too, not `ok`.
  ([#204](https://github.com/BigGreenDelta/frankenweb/pull/204))

## 0.6.1

### Fixed

- Amazon UK search rows give the full product title. Many had the brand alone, such as "Dyson".
  ([#201](https://github.com/BigGreenDelta/frankenweb/pull/201))
- A list of reviews with a "Subscribe to read" badge on each link is read again, not
  `blocked` as "membership required".
  ([#201](https://github.com/BigGreenDelta/frankenweb/pull/201))

## 0.6.0

### New

- A PriceSpy UK product page reads as a table of every shop's offer, with price, delivery,
  condition, stock and link, not two shops out of thirteen.
  ([#199](https://github.com/BigGreenDelta/frankenweb/pull/199))
- A shop page that states its product's price and stock in its metadata now gives both, on any
  site. John Lewis product pages are one example. A discontinued product says so.
  ([#199](https://github.com/BigGreenDelta/frankenweb/pull/199))
- A list page that keeps its products and prices in its metadata now gives them as a table.
  Dyson UK model lists also show the old price and the sold-out models.
  ([#199](https://github.com/BigGreenDelta/frankenweb/pull/199))

### Fixed

- A Dyson UK page whose product list is loaded later is partial, with a warning that the list
  is missing, not a good result without prices. Dyson UK pages are read with a plain request
  only, and a refused read is reported as blocked.
  ([#199](https://github.com/BigGreenDelta/frankenweb/pull/199))
- Half an emoji, or a number that is not a number, in a page's data no longer makes the read
  fail with an internal error, on any site.
  ([#199](https://github.com/BigGreenDelta/frankenweb/pull/199))

## 0.5.2

### Fixed

- An Amazon product page with no offer of its own no longer puts script text in the
  availability field. It says there is no price, and that offers from other sellers exist
  when the page shows that button. Script, style and template text never becomes a product
  fact. ([#198](https://github.com/BigGreenDelta/frankenweb/pull/198))
- A shown membership notice with next to nothing else on the page is now `blocked` with
  "membership required", not a short `ok` page. The router does not get around it.
  ([#198](https://github.com/BigGreenDelta/frankenweb/pull/198))
- An RTINGS review page read without running its script holds only the menu. It is now
  `partial` with a warning that the review was not read, not `ok`.
  ([#198](https://github.com/BigGreenDelta/frankenweb/pull/198))
- A Gumtree section address that is not there says "Page not found" again, or goes to the
  other steps, instead of "Gumtree search page unavailable".
  ([#198](https://github.com/BigGreenDelta/frankenweb/pull/198))

## 0.5.1

### Fixed

- Gumtree: a UK-wide category list such as `for-sale/home-garden` reads as a table, a job shows
  its pay, a car priced without VAT says so, and a broken character or number on a page no
  longer makes the read fail.
  ([#195](https://github.com/BigGreenDelta/frankenweb/pull/195))

## 0.5.0

### New

- A Gumtree search page now reads as a table of all its ads, with price, place, age, link and
  a mark on featured ads, plus the number of ads and the next page. A page whose ads cannot
  be found is an error, not a good result with one cut-off ad.
  ([#194](https://github.com/BigGreenDelta/frankenweb/pull/194))

## 0.4.2

### Fixed

- Checking the engine files, at every start and every `fw engines use`, uses all CPU cores
  and takes about half the time.
  ([#192](https://github.com/BigGreenDelta/frankenweb/pull/192))
- `fw engines use` with the router stopped no longer checks the engine files itself. The
  router checks them when it starts, as before, so an update is offline for less time.
  ([#192](https://github.com/BigGreenDelta/frankenweb/pull/192))

## 0.4.1

### Fixed

- An Amazon UK used offer no longer gives the text of a help link as its seller. The seller
  stays empty when the page does not name one.
  ([#191](https://github.com/BigGreenDelta/frankenweb/pull/191))
- Amazon delivery texts no longer have a space before a full stop or comma.
  ([#191](https://github.com/BigGreenDelta/frankenweb/pull/191))

## 0.4.0

### New

- You no longer have to clone the repository: each release has `compose.yaml` attached.
  Put it in a folder of its own and start it, as in the
  [quick start](https://github.com/BigGreenDelta/frankenweb/blob/main/README.md#quick-start).
  ([#189](https://github.com/BigGreenDelta/frankenweb/pull/189))

## 0.3.2

### Fixed

- Some Amazon UK products are read again, with your own prices when you are signed in. The
  plain request said it came from Google, and Amazon answered it with a landing page
  instead of the product.
  ([#190](https://github.com/BigGreenDelta/frankenweb/pull/190))

## 0.3.1

### Fixed

- A `fw engines use` or a restart during the first start, while the 1Password program was
  still downloading, started the core twice.
  ([#186](https://github.com/BigGreenDelta/frankenweb/pull/186))
- Two `fw engines use` or restart commands at almost the same moment could leave the core
  stopped or supervised twice.
  ([#186](https://github.com/BigGreenDelta/frankenweb/pull/186))
- A very slow download of the 1Password program could run far past its two-minute limit.
  ([#186](https://github.com/BigGreenDelta/frankenweb/pull/186))

## 0.3.0

### Changed

- `deploy/compose.yaml` starts the newest published image by default, so you no longer have
  to build one. If you run your own build without `FW_IMAGE`, set
  `FW_IMAGE=localhost/frankenweb:dev` in `deploy/.env` now. To update, follow
  [Update](https://github.com/BigGreenDelta/frankenweb/blob/main/docs/running.md#update),
  which also covers a fixed version and your own build: a new image alone keeps running the
  old core.
  ([#187](https://github.com/BigGreenDelta/frankenweb/pull/187))

## 0.2.1

### Fixed

- When you ask for certain fields with `intent`, what a site's own reader found now counts.
  Before, a Printables page with files, likes and downloads on it was reported as `partial`
  with all of them missing. ([#181](https://github.com/BigGreenDelta/frankenweb/pull/181))

## 0.2.0

The first public release, with a ready container image.

Frankenweb is an MCP server you run yourself. It sits between your AI agent and the web,
picks a way to read each page, checks that the result is the real page, and says so when
something is missing.

What it can do today:

- Read pages as Markdown or JSON, with a plain HTTP fetch first and a stealth browser
  when that is not enough.
- Try a page that is blocked or fails to load once more through the proxy of your VPN, if
  you give it one.
- Read PDF and Word files on your own CPU, with OCR for scans.
- Read some sites with their own reader, among them Amazon UK, AliExpress, eBay, Reddit,
  Printables, MakerWorld and Thingiverse. Some of these need a login or an API key.
- Search through your own SearXNG, follow the links of a site, and read long pages in
  parts.
- Use your saved logins from 1Password without writing them to its disk.
- Show engines, health, calls and costs on a small settings site.

It runs on Linux x64 with Podman or Docker. It is a homelab project for one person and
their agents, so keep its ports private.

Changes before this version are in the
[commit history](https://github.com/BigGreenDelta/frankenweb/commits/main).

### New

- A ready image for everyone at `ghcr.io/biggreendelta/frankenweb`, so you no longer have
  to build it. ([#184](https://github.com/BigGreenDelta/frankenweb/pull/184))

### Changed

- The image no longer contains the 1Password program `op`. If you set
  `FW_OP_CONNECT_HOST`, the router downloads it once, on its first start, and checks it
  against a fixed checksum. Without 1Password it is never downloaded.
  ([#184](https://github.com/BigGreenDelta/frankenweb/pull/184))
