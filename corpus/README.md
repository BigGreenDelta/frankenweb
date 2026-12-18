# Regression corpus

A fixed set of URLs with the assertions every engine change must keep. It is
the gate's ground truth (plan sections 11.2 and 11.5): offline in CI against
recorded fixtures, live on the host against a candidate generation.

| File | What it is |
|---|---|
| `corpus.toml` | The cases: one `[[case]]` per URL, with its assertions. |
| `schema.json` | JSON Schema for `corpus.toml` and for each fixture's `manifest.json`. |
| `check.py` | Dry checker. No network. Reports each case as `ready` or `live-only`. |
| `record.py` | Records fixtures for `plain-http` cases. Network, run by hand. |
| `fixtures/<id>/` | One folder per case that is not live-only: `manifest.json` plus bodies. |

```sh
uv run corpus/check.py          # one line per case; exit 1 on any problem
uv run corpus/check.py --json   # the same as JSON, for the runner and the settings site
```

Both scripts run in the project environment: their dependencies (`jsonschema`,
`curl_cffi`) are dev dependencies pinned in `uv.lock`.

Tests for the corpus itself are in `tests/corpus/` and run in CI with the
rest of `tests/`.

## How the gate uses it

1. **Offline, in CI, on every PR.** `tests/corpus/` runs the dry check: the
   schema holds, every non-live case has a fixture and no live-only case has
   one, each fixture matches its manifest (sha256, size cap) and really holds
   its `must_contain` strings. A binary body (a PDF) cannot be searched here:
   the checker says `must_contain unverified` for it, and the document parser
   tests take over. Every text body is also checked for session ids, tokens
   and delivery areas.
   Engine and envelope tests (S2 onwards) replay the fixtures through the
   core with the network off. A replay serves each recorded exchange for its
   URL and nothing else.
2. **Live, on the host (S5.2).** The launcher starts the candidate core on a
   staging port and runs every case through it, then against the live generation.
   Both sides allow free in-process steps, including the Docling adapter,
   and the pinned local document server as a fallback.
   A PDF or Word case must show the loaded Docling version and generation,
   with one successful document attempt. HTTP detection can come first.
   A recovered conversion still fails `winners` for primary coverage.
   The Word recording also checks all nine positions in both Markdown
   and the typed table, including the blank third cell. The producer
   records a mismatch as `blocks` before signing the result.
   Both exclude worker and remote engines. Green means no case regresses on
   status, required text or blocks, and time stays within budget.
3. **After a flip (plan 11.4).** Deploy runs the cases marked `smoke = true`
   (the 3 fastest) and flips back on a failure.

Live runs follow `[run]` in `corpus.toml`: free steps only, at most 2 runs a
day, the per-host pacing in `pace_s`, and an AliExpress slider or an Amazon
soft block stops the run at once. The corpus never retries a blocked page.

## Running the comparison

The launcher reads the bundled case file and syncs the lock selected by the
normal repo and local configuration. It never activates that generation.
Both cores need the private case endpoint and the same case file. The
candidate has a temporary run directory and a loopback port that accepts
only case requests authenticated with a per-run key. The live core takes
those requests on its Unix socket. Neither takes a URL from the caller.

* The settings client calls `POST /v0/corpus/run` with an empty object on
  the admin socket. The response is the report. A concurrent request gets
  HTTP 409 and an exhausted daily allowance gets HTTP 429.
* A weekly caller runs `fw corpus run` once for the entire batch. It prints
  JSON and exits zero only on green.
* A host caller can use `fw corpus run --report report.json --commit <full-sha>`.
  The CLI writes the report atomically and includes a `commit_status` payload.
  The caller owns the association between the tested lock and the commit,
  and any publication. The launcher has no repository credentials.

All callers share two starts per UTC day. A start counts once the live
preflight passes, including a failed sync or candidate startup. Each pair
runs candidate first, then live, with a shared per-domain wait between
calls and each core's normal pacing inside them. A session lock or token
change cancels the run. A case with no session always runs logged out.
Both the generation record and current configuration must identify each
engine as free. A config change during a fetch or reported credits abort the
run. The guard denies the paid step even for a free engine. Signed probes
use a separate session store and release it after each case. Pagination
uses a temporary cache for the public case. No probe writes to the live
page cache.

The report identifies cases by their IDs in this file's sibling
`corpus.toml`. It records both generation IDs, the corpus digest, statuses,
wall times, failed assertions and regressions. It excludes response bodies,
warnings and exception text. Repeated text and block requirements use
zero-based indices in failure codes. A complete run sets `complete` to true.

The update verdict `ok` drives the CLI exit code and proposed commit status.
It requires a complete comparison, no new failed requirements, no status
downgrade and a candidate within the time budget. The default is 120 seconds
per case, with `max_wall_s` for tighter limits. Shared failures stay visible.
The stricter `parity_ok` also requires every assertion to pass on both sides.
For example, a missing document parser on both sides prevents parity even
when the update introduces no regressions. A stopped, unsafe, failed or
incomplete run leaves both verdicts false.

## A case

```toml
[[case]]
id = "amazon-variants-1d"          # stable id, also the fixture folder name
kind = "amazon-product"            # one of the kinds in schema.json
url = "https://www.amazon.co.uk/dp/B0GC4RH7HT"
tool = "crawl"                     # crawl (default), reddit_thread or reddit_posts
args = {}                          # extra tool arguments, if any
session = "none"                   # none (default), aliexpress or amazon
smoke = false                      # part of the post-flip smoke run
note = "why this case exists"
[case.expect]                      # assertions on the result envelope (plan 8.2)
...
[case.fixture]                     # absent for live-only cases
...
```

A live-only case sets `live_only = true` and a `live_only_reason`, and has no
`[case.fixture]` and no folder. Every other case must have both the table and
the folder. A case with `session = "aliexpress"` or `"amazon"` must be
live-only: the schema refuses a fixture for it.

### Assertions (`[case.expect]`)

| Field | Passes when |
|---|---|
| `status` | the envelope status is one of these (`ok`, `partial`, `blocked`, `error`) |
| `min_chars` | the Markdown body has at least this many characters |
| `must_contain` | every string is in the Markdown body |
| `must_not_contain` | no string is in the Markdown body |
| `content_type` | the envelope `content_type` starts with this |
| `final_url_contains` | `final_url` contains this (login walls: the sign-in path) |
| `blocks` | each listed typed block is present and meets its limits (below) |
| `checks` | each named check passes (below) |
| `winners` | the step or route that produced the result is one of these |
| `forbid_steps` | none of these steps ran (`tiers_tried`) |
| `cost` | always `"free"`: no paid step ran and `cost.credits` is 0 |
| `max_wall_s` | `cost.wall_s` stays under this |

`winners` and `forbid_steps` name chain steps (`http`, `browser`, `stealth`,
`vpn`, `docs`, `paid`) or site routes (`route:amazon-variants`,
`route:aliexpress-item`, `route:thingiverse`, `route:reddit-json`), not engine
ids. Which engine plays a step is what the corpus decides, so pinning engine
ids here would defeat the bake-off. The runner maps the envelope's engine id
to its step through `chains.toml`.

Text assertions use titles and headings, never prices or exact counts. Live
thresholds sit at about half of what was observed, so normal page drift does
not turn the gate red. They read the Markdown body only, never the `<title>`,
and match case exactly: a page whose name is only in its `<title>` gets a
phrase from its body, and a small-caps title is written as the PDF text
layer holds it (upper case).

Block limits: `min_count` (blocks of that type), `min_rows`, `max_rows`
(variants and tables), `min_items` (links and images), `priced` (every row,
or the facts block, has a price), `currency` (every price is in it).

Named checks:

| Check | Meaning |
|---|---|
| `fragment-links-keep-path` | `#fragment` links keep the page path (B2) |
| `no-zip-bytes` | a docx never comes back as ZIP bytes passed as text (B1) |
| `raw-passthrough` | MediaWiki `action=raw` text passes through unconverted |
| `parsed-locally` | a document was parsed by the local `docs` step |
| `not-page-frame` | an Amazon page frame without the product never passes as the page |
| `whose-prices-line` | the AliExpress sheet says whose prices it shows; `value` is `logged-in` or `new-shopper` |
| `sku-table` | the AliExpress SKU table has at least `min` rows |
| `description-image-ocr` | at least one AliExpress description image has OCR text. The case requests OCR with `args = { ocr = true }` |
| `comment-depth` | the Reddit comment tree reaches depth `min` |
| `post-count` | a Reddit listing has at least `min` posts |
| `story-count` | a listing page has at least `min` stories |
| `quote-count` | quotes.toscrape pages show at least `min` quotes |
| `file-list` | the Thingiverse sheet lists at least `min` files |
| `counts` | the Thingiverse sheet shows like, collect and download counts |
| `paginates` | with `max_chars` set, the body takes at least `min` cursor pages |
| `sections` | `sections = [value]` returns just that section |

### Fixtures (`[case.fixture]`)

| Field | Meaning |
|---|---|
| `source` | `plain-http` (recorded by `record.py`) or `router-json` (saved router output) |
| `replay` | `full`: the fixture is the page the assertions are about. `shell`: it is only the first answer (a script shell or a challenge), and offline tests check that the judge escalates instead of accepting it; the full assertions are live. `route-data`: it holds the data a site route reads (Amazon page plus its price calls, the Arctic Shift JSON behind a Reddit thread) |
| `requests` | the URLs recorded, when they are not the case URL (Reddit) |
| `follow_redirects` | `false` keeps the redirect itself (login walls) |
| `scrub` | named scrubbers the recorder applies (see Privacy) |

`fixtures/<id>/manifest.json` lists the exchanges in order: request URL, HTTP
status, final URL, kept headers, body file, `identity` or `gzip` storage,
decoded size and sha256 (of the decoded body). Text bodies over 64 KiB are
stored gzip-compressed. One stored file may be at most 1 MiB, all fixtures
together at most 8 MiB; `check.py` enforces both. A larger document goes
live-only, with a small case of the same kind kept offline
(`arxiv-pdf-no-ext` and `arxiv-pdf-small`).

Exchanges with a `role` were added by hand, not by `record.py`. Today that is
`amazon-twister-slots`: the page's own swatch price calls
(`twisterDimensionSlotsDefault`, 8 ASINs each), built from the page's twister
data the way the Amazon route builds them. `record.py --force` refuses a case
that has them, because a re-record would drop them; `--rescrub` keeps them.

## Privacy

This repo is public. Fixtures hold public pages only.

- **AliExpress pages are never recorded.** The router fetches them with the owner's
  logged-in session, so those cases are live-only and hold assertions only.
- **Headers:** only an allowlist is kept (`record.KEEP_HEADERS`); never
  `Set-Cookie`.
- **Own IP:** the recorder learns the requester's public IPv4 address (and
  the IPv6 one when the host has a v6 route) in memory, and replaces it in the
  raw bytes of every body, binary ones included, with `203.0.113.7` (a
  documentation address). Amazon pages embed it. If an address cannot be
  learned, nothing is recorded.
- **Session ids and tokens:** every text body loses Amazon-style session ids
  (`NNN-NNNNNNN-NNNNNNN`, replaced with `000-0000000-0000000`) and the values
  of every key, attribute, input, meta tag or URL parameter named like
  `csrf`, `token`, `session-id` or `bearer`. A guest page still carries
  them. This also blanks harmless example tokens in documentation pages.
- **Amazon delivery area:** a logged-out page names a town and postcode
  district guessed from the IP. The `amazon-glow-location` scrubber replaces
  them with "United Kingdom" and blanks the `zipCode` values.
- **Fail closed:** after scrubbing, the recorder checks the body again. A
  token, a delivery area other than "United Kingdom" or a `zipCode` value
  still there, or a body a named scrubber cannot read, stops the recording
  and nothing is written. `tests/corpus/` runs the same checks over every
  committed fixture.
- **Private names:** CI's private-name check reads every tracked file, binary
  fixtures included. A PDF whose random bytes trip it gets swapped for another
  document of the same kind.

## Adding or re-recording a case

1. Add the `[[case]]` to `corpus.toml`.
2. For a `plain-http` fixture, run `uv run corpus/record.py <id>`
   (`--force` to re-record). It paces requests 3 s apart. After a scrubber
   changes, `uv run corpus/record.py --rescrub` scrubs the stored fixtures
   again without the network (the own-IP step ran at recording time).
3. Run `uv run corpus/check.py`. A `must_contain` string the fixture lacks
   fails here, which catches typos before the live gate does.
4. Run the private-name check over the new files before pushing.

Never record a page fetched with one of the owner's sessions, and never send a case
that should end blocked through the live router by hand: failing every free
step can reach the paid step.
