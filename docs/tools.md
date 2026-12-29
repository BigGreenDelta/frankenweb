# MCP tools

Connect via Streamable HTTP on `/mcp`, with the [client bearer](access.md).
Read the web and login skills via MCP resources.

| Tool | What it does |
|---|---|
| `crawl` | Read known URLs, 1 to 100 at once. |
| `crawl_site` | Follow one site's links within a depth and page limit. |
| `search` | Find ranked pages through SearXNG, and read them too if asked. |
| `reddit_posts` | List a community or search posts. |
| `reddit_thread` | Read a post with its comments. |
| `plate_search` | Compare UK number plate dealers and the DVLA for a word. |
| `plate_ideas` | Suggest UK plates that spell a word. No web requests. |
| `read_payload` | Read one attachment or data item a page offered. |
| `site_sessions` | Show and refresh saved logins. |
| `aliexpress_fetch_log`, `firecrawl_local_log` | Count recent reads by status. |

## Formats

Use `crawl`, `crawl_site`, `search`, `reddit_posts`, `reddit_thread`, `plate_search`
and `read_payload` with a required `format` of `markdown`, `json` or both as a list. Remove
`output_format`. Both views arrive as separate text blocks, Markdown first.
The JSON schema is at `frankenweb://schema/envelope`. Multi-page batches use
its Results definition. The other tools are `site_sessions`,
`aliexpress_fetch_log`, `firecrawl_local_log` and `plate_ideas`. The log tools return
counts by status.

`plate_ideas` makes no web requests: it turns seed words into
legal UK number plate spellings (platespeak such as 5=S, 0=O, 13=B, in each
format's fixed spacing), flags whether each fits a car first registered on a
given date, and gives the search term to run on plate dealer and DVLA searches.

## Shorter answers and paging

Use `fields`, `sections` and `max_chars` to limit a page. Pass its
`next_cursor` as `cursor` to continue. Keep the content options and use
`crawl` with one URL for a page from a batch. `fresh` refreshes an initial
page. A cursor always reads its original cache entry.

`max_chars` limits Markdown content after the front matter, including Blocks
and extracted evidence. Use `next_cursor` to read the rest. In JSON, the same
limit applies to the `markdown` field, and oversized extracted evidence can be
read by fetching the cached page with a larger limit. `max_response_bytes` caps
the combined UTF-8 output blocks for a single result.

## Repeated text

On both crawl tools,
`dedup_mode` defaults to `exact`. It removes repeated Markdown paragraphs
of at least 40 characters after folding whitespace, preserving headings
and code. Unlike the legacy router, which removed identical sections
even when short, `exact` keeps both copies of a repeated 39-character
paragraph. Use `off` to keep every paragraph. Both views use the same
cached page. Keep the mode unchanged when following a cursor.

A batch preserves repeated URLs. Site traversal visits each URL once and skips
discovered attachments and known file types such as PDF and ZIP.

## Limits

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

What `timeout` covers differs by tool: see [documents](documents.md#execution).

## Long jobs

Clients supporting the Tasks extension on protocol 2026-07-28 can poll or
cancel site crawls and large batches. Tasks expire after two hours or on
Core restart. Private results require a current session. Older clients use
inline calls with progress tokens. Only a client elicitation response can
answer a spending question.
