# frankenweb

Own web reading router for agents: a small core that borrows pinned engines from any source.

## Run it

```
cd deploy
podman compose up -d        # or docker compose
```

`engines-sync` fills the store for the lock in use, then `web` starts the launcher on
port 9555, published on 127.0.0.1 only (`FW_BIND` widens it; do that only behind
something that authenticates callers, since `/v0/fetch` fetches any URL). Put one user's overrides in `deploy/local/` (`engines.local.toml`,
`engines.local.lock`, `compose.override.yaml`); that folder is gitignored.

Docling reads PDFs and DOCX files on the CPU. Locked sync installs it with the
core. [Firecrawl Local](engines/firecrawl-local/README.md#using-it-in-the-stack)
is an optional free fallback and handles other Office formats. See
[document conversion](docs/documents.md) for checks and limits.

`settings` serves the settings and stats site on port 9561 (`FW_SETTINGS_PORT`),
published on 127.0.0.1 only. It has no login yet, so widen it (`FW_SETTINGS_BIND`) only
to the local network, behind a firewall rule for the local subnet, and list the origins
browsers use for it in `FW_SETTINGS_ORIGINS` (for example `http://192.0.2.10:9561`). It
runs as its own uid (`FW_SETTINGS_UID`, default 61561) and reads everything from the
launcher's internal admin API, a unix socket in the `admin` volume that only that uid
may connect to. The admin API has no TCP port.

The public port starts locked, including `/health`. Pipe a high-entropy
client bearer from a secret source into the running web container.

```
<client secret source> | podman compose exec -T web fw secrets load-mcp
<client secret source> | podman compose exec -T web fw mcp-check --server http://127.0.0.1:9555/mcp
```

The launcher retains a verifier in memory, sends it only to the live Core and
keeps it on generation changes. A first load is pinned only after the Core
acknowledges applying it. On a channel failure the public listener locks
and the supervisor starts a new Core. Retry once the Core is ready. Restart
the launcher to rotate the bearer. Load it again after a launcher restart.
Activate a generation with bearer support before starting this launcher.
An earlier Core will reject its command line. The private Core socket still
provides a startup health check. Never publish the socket.

Clients send the bearer on every request except `GET /v0/download`. That
request uses the separate HTTP Basic credential in the link returned by
`read_payload`. The credential expires after 10 minutes.

Forward the original Authorization header through a trusted TLS proxy.
Set `FW_MCP_ALLOWED_HOSTS` to any extra
MCP Host values as a comma-separated list of exact names with ports where
needed. Forwarded IP headers grant no access.

Logged-in sessions are read from a 1Password Connect server, never through a
service account. Set `FW_OP_CONNECT_HOST` on the `web` service to the server's
`https://` URL (anything else turns Connect off) and pipe the Connect token into
the launcher after a restart:

```
<your secret source> | podman exec -i frankenweb_web_1 fw secrets load
podman exec frankenweb_web_1 fw secrets status --check
```

`op read` and `op item get --format json` run op in Connect mode; the session
inventory and `status --check` use the Connect REST API (`/v1/vaults`, then the
vault's items). Every call has a 10-second limit, and a failed call fails at once
with the reason: there is no other account to fall back to. A route that needs a
session it cannot read (AliExpress) stops with that reason instead of loading the
page logged out. Connect can lag a login saved moments ago by a few seconds.
`fw secrets status` shows `connect` (`off`, `missing`, `loaded`); `--quiet` exits
3 when locked and 4 when Connect is `off`.

`fw secrets load` takes the Connect token alone and refuses a service account token.

Do not go back to #151 or older with `fw engines use`: those generations read
secrets the old way and every logged-in read fails. Roll forward instead;
current and previous are safe.

The session inventory is read as soon as the token loads. A failed read is
logged as `session inventory unavailable: <reason>` (an HTTP status or an error
type, never a body) and retried after 30, 60 and 120 seconds, then every 5
minutes until it works. A request for a site whose session is still unknown also
reads it again, at most once a minute, so no manual `site_sessions refresh=true`
is needed after Connect comes back. A good read logs
`session inventory read: <n> saved sites`.

## The web MCP server

Connect via Streamable HTTP on `/mcp`.

Set `FW_SETTINGS_URL` for the `web` service to advertise the settings page URL
that desktop clients can reach, for example `http://192.0.2.10:9561`.
Use an absolute HTTP(S) URL without credentials, a query, or a fragment.
Leave it unset to omit the link. The URL is independent of the settings
site's bind address and allowed origins.

Try asking your desktop agent, "Open the frankenweb settings page in my browser."
The link is in MCP server metadata and initialize instructions. Clients that
only see tools can read it in the `crawl` description via `tools/list`.
Clients without browser controls can show the link for you to open.

Use `crawl`, `crawl_site`, `search`, `reddit_posts`, `reddit_thread`, `plate_search`
and `read_payload` with a required `format` of `markdown`, `json` or both as a list. Remove
`output_format`. Both views arrive as separate text blocks, Markdown first.
The JSON schema is at `frankenweb://schema/envelope`. Multi-page batches use
its Results definition. The other tools are `site_sessions`,
`aliexpress_fetch_log`, `firecrawl_local_log` and `plate_ideas`. The log tools return
counts by status. `plate_ideas` makes no web requests: it turns seed words into
legal UK number plate spellings (platespeak such as 5=S, 0=O, 13=B, in each
format's fixed spacing), flags whether each fits a car first registered on a
given date, and gives the search term to run on plate dealer and DVLA searches.
Read the web and login skills via MCP resources.

Use `fields`, `sections` and `max_chars` to limit a page. Pass its
`next_cursor` as `cursor` to continue. Keep the content options and use
`crawl` with one URL for a page from a batch. `fresh` refreshes an initial
page. A cursor always reads its original cache entry. On both crawl tools,
`dedup_mode` defaults to `exact`. It removes repeated Markdown paragraphs
of at least 40 characters after folding whitespace, preserving headings
and code. Unlike the legacy router, which removed identical sections
even when short, `exact` keeps both copies of a repeated 39-character
paragraph. Use `off` to keep every paragraph. Both views use the same
cached page. Keep the mode unchanged when following a cursor. A batch
preserves repeated URLs. Site traversal visits each URL once and skips
discovered attachments and known file types such as PDF and ZIP.

On `crawl`, `crawl_site` and HTTP `POST /v0/fetch`, pass an `intent` object
to require particular evidence. For example, use
`{"kind":"resource","required":["files","likes","collects","downloads"]}`.
The result reports the page type and each field's state and sources. Unresolved
required fields produce a partial result when the reader has usable content.
`max_chars` limits Markdown content after the front matter, including Blocks
and extracted evidence. Use `next_cursor` to read the rest. In JSON, the same
limit applies to the `markdown` field, and oversized extracted evidence can be
read by fetching the cached page with a larger limit. `max_response_bytes` caps
the combined UTF-8 output blocks for a single result.

The reader checks the HTML and eligible responses from the current page load
before trying recovery. An unresolved required field with a loading signal can
advance from HTTP to one configured free local browser attempt. The browser
checks its initial snapshot before waiting for matching content. The original
read deadline and byte budget cover recovery. Recovery stops after that attempt,
or sooner on a confirmed login or CAPTCHA, unavailable evidence or a limit.
The result reports the unresolved fields and why recovery stopped. Optional
gaps require no recovery. Attachment reads require explicit payload selection.

There are no extraction hints enabled by default. A local `[[site]]` entry in
`chains.local.toml` can name the primary file container for pages whose markup
does not identify its file links to the shared reader:

```toml
[[site]]
match = "catalog.example/items/*"
files_container = "part-list"
```

Use a unique HTML ID in the page's primary content. The hint applies when files
are required and the shared readers have no file evidence. The container must
hold actual named file records or explicitly declare that it is busy. A stale
ID leaves shared extraction in place. Local site entries take precedence, so
include the existing chain, browser, session or route options when replacing a rule.

When a read includes **Available on request**, pass its `result` and one item
`id` to MCP `read_payload` or HTTP `POST /v0/read_payload`, with an explicit
`format`. Use the same MCP session or stateless caller identity. Clients sharing
a bearer can supply a distinct `X-FW-Payload-Scope` header on both requests.
The list includes up to five entries and reports omissions. IDs expire within five
minutes or the parent cache TTL, whichever comes first. The inventory lives in
process memory and is available on cached reads in the scope that captured it.

An observed payload reads locally. A metadata-only selection explains what is
available. A linked selection may make one bounded, same-origin transfer through
an eligible HTTP engine. The spending guard still applies. The transfer requires
a public response and rejects redirects. PDFs with verified signatures can use
an available local document parser. Unknown formats return metadata, and archive
contents stay opaque. Payload responses include their origin and parser.

The catalog retains the existing argument types and defaults. The server
applies limits before it schedules a job. Use nonempty text up to 4096
characters, at most 100 URLs or filter entries, and these runtime limits.

- Crawl timeouts and page counts must be positive. Page waits must be
  0 to 30000 ms. Concurrency is clamped to 1 to 16 and site depth to 0 to 10.
  Unrecognized deduplication modes use `exact`.
- Search clamps the requested result count to 1 to 50. It can return fewer
  when results are scarce.
  `max_retries` counts total attempts, clamped to 1 to 10. Page numbers
  below 1 use the first page. Values above 100 and safe search levels
  outside 0 to 2 are rejected.
- Reddit listings use 1 to 100 posts and fall back to `hot` and `week`
  for unknown sort or time values. Thread requests use 1 to 25000 comments,
  depth 1 to 50 and 1 to 20000 characters per comment.
- Both log windows must be 1 to 90 days.

Clients supporting the Tasks extension on protocol 2026-07-28 can poll or
cancel site crawls and large batches. Tasks expire after two hours or on
Core restart. Private results require a current session. Older clients use
inline calls with progress tokens. Only a client elicitation response can
answer a spending question.

Set the nonsecret `SEARXNG_URL` to the service base URL with JSON search
enabled. Search uses that free remote service. You.com is unavailable.
The optional searxncrawl worker runs in a separate environment when enabled.
It can also fetch pages if selected in the local browser step.

### Desktop sessions

With Playwright Chromium, a memory-backed temporary filesystem and desktop
1Password access, use `uv run site-login vaults` and
`uv run site-login items --vault VAULT` to choose the destination. Run
`uv run site-login --site SITE --vault VAULT --item ITEM` to sign in manually
and create or update a concealed field. For automatic discovery, save to
`web-sessions` with the site's default item title (such as `Amazon session`)
and field `storage_state`. Leave `SITE_SESSIONS` unset or set it to `auto`.
The router lists the vault after startup when the token is available. On
failure it retries after 30, 60 and 120 seconds, then every five minutes
until the inventory read succeeds.
After saving a login, call `site_sessions` with `{"refresh": true, "site": "amazon"}`
using the site you saved. An accepted refresh lists the vault and clears
the in-memory sessions. It verifies the named site with one read if found.
Omit `site` to list the vault without reading any cookies. Crawls keep a
read session in memory until refresh, token change, or rejection by the site.
Explicit refreshes are limited to one every 60 seconds. The tool reports
`retry_after_s` when the cooldown applies. A plain status call makes no
1Password requests. The MCP `storage_state` argument takes a session name only.

For custom references, use `SITE_SESSIONS` with a comma-separated list of
`site=op://...` pairs or set the reference in local chain configuration.

For CPC and Farnell UK, set `FW_ELEMENT14_REF` to the secret reference for
the element14 Product Search API key. The core reads the key through its
existing secret pipe. Never put the key itself in the environment. Use
`/search?st=fuse&page=2&pageSize=25` to request another page. The
[API terms](https://partner.element14.com/terms) prohibit caching results.

Use `/web:login ebay` for eBay UK and US. Save the login as `eBay session`
in the `web-sessions` vault. In the capture browser, sign in on both sites
before pressing Enter in the terminal.

Use `/web:login makerworld` and save the login as `MakerWorld session` in
`web-sessions`. Add the printed reference to the router's `chains.local.toml`
as `[session.makerworld]` with its `ref` set to that value.

`uv run crawl-capture --help` lists the export options. Select the site
with `--site` or an HTTPS `--start-url`. Use `--output op://VAULT/ITEM/FIELD`
or a dedicated pipe such as `--output fd:3`. Files are refused. Export keeps
only live cookies within the site scope. CDP attachment requires a local
browser endpoint and an explicit context choice if more than one is open.

## The fw command

| Command | What it does |
|---|---|
| `fw engines lock [--local]` | Resolve `engines.toml` (plus `engines.local.toml`) into the aggregate lock and the native locks. |
| `fw engines sync --locked [--activate\|--no-activate]` | Build a generation in the store beside the live one. The first one goes live. Every venv build downloads its wheels fresh (no uv cache), so a sync that builds needs the network: a few hundred MB for the core group. |
| `fw engines use <generation\|previous>` | Flip the live generation. Only the core child restarts; the token stays. |
| `fw engines status`, `verify`, `gc` | Show, check and prune generations. |
| `fw secrets load\|status\|lock` | Token into memory, session state, forget the token. |
| `fw secrets load-mcp` | Supply the web client bearer on stdin. |
| `fw mcp-check --server URL [--generation ID] [--search]` | Pipe the bearer on stdin. Verify missing and wrong bearer rejection, health, initialization, tool discovery and generation within 25 seconds. Add `--search` for a fresh free SearXNG result with no retries or page reads. Prints only the generation on success. |
| `fw fetch URL [--format markdown json] [--max-chars N] [--server URL]` | One fetch through the private socket or, with `--server`, HTTPS or numeric loopback HTTP with bearer on stdin. |
| `fw stats [--days N] [--recent N]` | Usage statistics: one row per call, domain only. Rows older than `FW_STATS_RETENTION_DAYS` (default 180) are pruned. |

## Development

```
uv sync --locked
uv run ruff check && uv run ruff format --check
uv run ty check
uv run pytest -n auto
```

CI runs the same on every push and pull request, plus a private-name check over
the tree and every commit since main, and the copy detector.

Checks that need a container runtime or a running deploy carry the pytest markers
`container` and `host`. The default test job skips both. On relevant changes,
the [image workflow](.github/workflows/image.yml) tests the router image and
the [containers workflow](.github/workflows/containers.yml) tests engine images.
Run the router image checks locally and add `--host` to check a running deployment.

```
scripts/host-check.sh --build                       # image: fetch, stats row, token canary
<client secret source> | scripts/host-check.sh --host https://<host>
```
