# Changing Frankenweb

The Python core owns reading policy. Paths below start in
[src/frankenweb](../src/frankenweb/).

## Tools and engines

- Define MCP inputs in `mcp/catalog.py`. Validate before scheduling work.
  Keep the tool description and the bundled web skill in step with it.
- Put tool behaviour in `mcp/tools.py`. Let `mcp/jobs.py` handle progress,
  cancellation and completion. Keep transport in `mcp/server.py`.
- Use the typed roles in `engines/base.py`. Keep library imports in
  adapters. A browser provider owns the browser and gives a route a
  page for the duration of its action.
- Follow the [engine checklist](../AGENTS.md#engines) for pins and licences.
  The aggregate lock ties together the native locks.
- Run Python engines that resolve with the core in-process when their
  licences allow it. Give an engine with clashing dependencies its own
  venv and run it as a supervised worker process. Run binaries as
  supervised servers that listen on loopback only.
- `store.py` identifies a generation by the effective lock, core wheel
  and local document build hash when enabled. Switching generations
  restarts the core child. See [fw commands](cli.md).

## Choosing a reader

- Put defaults in [chains.toml](../chains.toml). The first matching
  `[[site]]` wins. Local entries come first and replace the whole
  entry, so copy any options you still need.
- Use a route for site-specific extraction. It runs before the chain.
  Allow fallback unless the route has a reason to stop, such as a
  challenge the next reader would also hit.
- Keep the page test in `judge.py` free of I/O. Let `chains.py` decide
  what to try next. Keep thin text as a fallback. Stop on 404 or 410.
  Try free steps first. A short real page alone never warrants paid work.
- Send documents to the [document chain](documents.md).

## HTML to Markdown

The general chain uses the built-in [HTML reader](../src/frankenweb/engines/reader.py).
It looks for a single main region, then a single article. It keeps separate sections,
labelled regions, tab panels and paragraphs in page order. Without a unique main
region or article it reads the body. The [conversion step](../src/frankenweb/envelope/convert.py)
resolves links and passes the selected HTML to html-to-markdown.

A local `[convert]` table can name a free `main_content` engine. If you pinned
`main_content = "trafilatura"` in `chains.local.toml`, remove that line to use the
built-in reader. Trafilatura is now only a candidate in the separate converter benchmark.

## Output and token budget

- Return page results in the shared envelope. Require `format` on reads.
  Offer `markdown`, `json` or both as a list. Return text blocks,
  Markdown first. Publish the schema at `frankenweb://schema/envelope`.
  Omit MCP `outputSchema` and `structuredContent`.
- Cache eligible `ok` and `partial` envelopes before rendering.
  Keep view options out of the cache key. Only an initial read can
  bypass lookup with `fresh=true`. A cursor names one cached version.
- Let callers start small. Use `fields` and `sections` to select content.
  In `envelope/render.py`, `max_chars` limits Markdown content after
  front matter or the JSON markdown field. Use `max_response_bytes`
  to bound the combined output blocks for one result.
- Keep usable evidence with a partial status and warnings. For tool
  errors, give a short reason or a corrective action. Follow
  `mcp/jobs.py` and keep raw exception details out of replies.

## Settings

Reuse the dark palette and status classes in `settings/pages.py`.
