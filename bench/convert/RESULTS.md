# Converter bake-off (S2.4)

Which HTML to Markdown path should the core use for every HTML result (plan 8.1)?
This bench runs each candidate over the offline corpus fixtures and scores the
Markdown against the corpus assertions plus structure and boilerplate checks.
Nothing here is wired into `src/`.

The tables were re-scored after review. The scorer now parses the Markdown as
CommonMark with GFM tables, and markdownify no longer keeps script and style
text. The recommendation did not change. html-to-markdown's lead over
markdownify grew.

## Current reader

The [built-in reader](../../src/frankenweb/engines/reader.py) selects HTML for
html-to-markdown. Trafilatura remains in this benchmark as a historical comparison.
It is no longer a dependency of the router. The current
[core tests](../../tests/bench/test_core_pipeline.py) require all 27 corpus
assertions, at least 96% mean link retention and the original structure checks.
They also identify four controls that stay in the output. The listing page
keeps its links in one pass.

## Original recommendation

1. **Converter: html-to-markdown 4.0.3 (MIT).** With the same input it scores
   at least as well as every other converter, and better on structure:
   - Same trafilatura HTML: tables 3/5 against markdownify's 1/5, lists 4/4
     against 2/4, links kept 52% against 27%. markdownify writes trafilatura's
     multi-line inline code as fences, and those fences swallow the tables,
     lists and links that follow.
   - Same readability-lxml HTML: tables 3/5 against 2/5 for both markdownify
     and html2text. Links kept: 32% against 26% for markdownify; html2text also
     keeps 32%.
   - Whole page, no main-content step: html-to-markdown takes 1.4 ms a page,
     markdownify 14 ms. markdownify flattens Hacker News's nested tables into
     rows with more cells than the header. GFM drops the extra cells, so every
     story link is lost (25/27).
   - With `base_url` set it resolves relative and `#fragment` links itself, so
     B2 is fixed inside the converter. markdownify leaves bare `#fragment`
     links (B2 fails on the whole-page row).
   - It ships an abi3 wheel with a Rust core that runs on Python 3.14.
   - html2text is GPL-3.0-or-later, so the core could only run it out of
     process.
2. **The original default was Trafilatura (Apache-2.0)** with
   `output_format="html"` feeding html-to-markdown (`trafilatura+h2m`). That
   keeps one converter for every engine. It scores the same as trafilatura's
   own Markdown (25/27, 9/10 pages green) and costs about 8 ms a page.
3. **What the original core needed around it** (S2.4 normaliser, renderer and judge):
   - **Title.** The Markdown format must carry the page title, as plan 8.3 has
     it in the front matter. Without it trafilatura passes 24/27, and the
     example-domain smoke case fails: the recorded page has no heading, only
     `<title>Example Domain</title>`. The same holds for every extractor
     except whole-page markdownify, which writes the `<title>` text into the
     body. The corpus case was later corrected to require a phrase from the
     body paragraph, which every extractor keeps, so body-only scores below
     are one higher than when this was written.
   - **Nested `<pre>`.** trafilatura's HTML output nests `<pre><pre>`, so any
     converter fences its code twice. Flatten nested `<pre>` before converting.
   - **Listing pages.** On hn-front trafilatura keeps the text but drops every
     link, so `links >= 30` and `story-count` fail with or without the title.
     Overall it keeps about half of a page's main-content links. A judge rule
     could fall back to the `h2m-aggressive` pass when the output keeps far
     fewer links than the page has. That pass went 27/27 with 96% of links
     kept at 1.3 ms a page, but it lets page chrome through (11/23 clean).
4. **Mozilla Readability stays the S7.1 candidate.** It has the best structure
   here: 5/5 tables, 23/23 boilerplate-free, 73% of links kept. But:
   - It dropped 5 of the 6 `##` headings of the Wikipedia article. The section
     text stays, but the outline flattens and the corpus string "Legal issues"
     is gone.
   - It needs node and jsdom.
   - It is 3 times slower than trafilatura on normal pages and 5 times slower
     on the 1 to 3 MB Amazon pages (about 600 ms).

   These numbers are its baseline for S7.1.
5. **Not recommended:**
   - readability-lxml: 6/10 pages green; it returns nothing for hn-front and
     only 3 of 10 quotes.
   - Crawl4AI, with the browser tier's filter settings: all corpus assertions
     pass, but `skip_internal_links` drops every `#fragment` link instead of
     fixing it (B2). It keeps 3 of 5 tables and 60% of links, lets more
     chrome through (19/23) and takes 37 ms a page. Its package carries a
     modified copy of html2text (`crawl4ai/html2text/`), and upstream
     html2text is GPL-3.0-or-later. It brings 97 dependencies.
   - Defuddle: leaves bare `#fragment` links (B2) and is the slowest at 61 ms.
   - resiliparse: the fastest main-content step (1.2 ms). Its minimal HTML has
     no tables, so every table is lost.
   - htomd: returned nothing for the arXiv abstract.

## Historical core results (S2.4)

The original core selected HTML with Trafilatura 2.4.0, flattened nested
`<pre>` tags, converted with html-to-markdown 4.0.3 and included the title in
front matter. It retried hn-front with `h2m-aggressive` because it lost all
84 link targets. The table records that earlier measurement.

| Pipeline | Corpus assertions | Body only | Pages green | Tables | Lists | Code | Links kept | No boilerplate | B2 | Amazon ok | ms/page |
|---|---|---|---|---|---|---|---|---|---|---|---|
| core (S2.4) | 27/27 | 27/27 | 10/10 | 3/5 | 4/4 | 3/3 | 65% | 21/23 | pass | 3/3 | 17.5 |
| trafilatura+h2m | 25/27 | 25/27 | 9/10 | 3/5 | 4/4 | 3/3 | 52% | 21/23 | pass | 3/3 | 7.7 |

The timings are medians over ten pages. Both paths ran in one process,
taking the fastest of 15 runs after warm-up. The measurement excludes HTTP,
worker startup, IPC and judging. The plain pair took 61 to 158 ms on the
three Amazon stress pages. The full path took 97 to 218 ms.

The original core scanned real HTML tags for the title, base and up to 5,000 anchors.
A second scan extracted bounded links, tables and images from the selected
HTML. With these checks the median grew from 8.7 to 17.5 ms. The mean
per-page link retention on the eight pages with links was 64.85%. Pooled
across them, the core kept 1,059 of 1,332 distinct targets.

## Method

- **Pages.** The 10 corpus cases whose fixture is the full HTML page
  (`replay = "full"`) make the score. The 3 Amazon product pages (1.2 to 2.7 MB,
  `replay = "route-data"`) only count for speed and for their title and length,
  because a site route reads them in the router.
- **Corpus assertions** are judged on the Markdown, as the gate does:
  `min_chars`, `must_contain`, `must_not_contain`, links `min_items`,
  `quote-count` and `story-count`.
  - In "Corpus assertions", a `must_contain` string also passes when it is
    only in the page `<title>`, because the Markdown format opens with front
    matter that carries the title (plan 8.3).
  - "Body only" counts without that.
  - Assertions about the envelope rather than the text are not a converter's
    job and are left out: status, winners, cost, typed blocks other than
    links, pagination, sections.
  - B2 (`fragment-links-keep-path`) gets its own column.
- **Bench checks** (`expect.toml`): strings that must sit in a Markdown table
  row, a list item or a code block, and page chrome that must not appear.
  Tests check every string against the fixture. Content strings lie inside a
  `<table>`, `<li>` or `<pre>` of the page's main element. Chrome strings lie
  outside that element.
- **Stale results:** `results.json` stores a digest of `score.py`,
  `fixtures.py`, `expect.toml` and `corpus.toml`. A test compares it.
  Changing the scorer or expectations without a re-run fails CI.
  The digest does not cover `pipelines.py`, fixture bodies or package
  versions. Rerun by hand after changing a converter or refreshing fixtures.
- **Markdown structure** comes from a CommonMark parse with GFM tables
  (markdown-it-py). Tables, list items, code blocks and links inside a code
  block do not count. Lists and tables inside a block quote do. A table row
  keeps only as many cells as its header, as GFM renders it.
- **Links kept:** the share of links inside the page's main element that reach
  the Markdown, after both sides are resolved against the page URL. The
  average is over the 10 pages.
- **Speed:** one untimed warm-up, then 5 timed runs per page, one pipeline at a
  time in its own process. The table shows the median page. JavaScript
  timings include parsing the page with jsdom. CPython 3.14.10, node 26, one
  x86_64 desktop. Compare the numbers with each other, not with other machines.
- **Settings:**
  - `trafilatura` uses the original HTTP settings:
    `favor_recall`, links, tables, no images.
  - `markdownify` gets the HTML with `script`, `style`, `noscript` and
    `template` elements removed. Its own `strip` option keeps their text.
  - `crawl4ai` uses the browser tier's settings: main-content selectors, the
    pruning filter at 0.45 that keeps `pre` and `code`, and its Markdown
    generator with `skip_internal_links`. When no main selector matches, it
    uses the whole body.

## Results

Generated by `bench.py --write`; do not edit between the markers.

<!-- bench:table:start -->
| Pipeline | Corpus assertions | Body only | Pages green | Tables | Lists | Code | Links kept | No boilerplate | B2 | ms/page | Amazon ok | Amazon ms/page | Licence |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| trafilatura | 25/27 | 25/27 | 9/10 | 3/5 | 4/4 | 3/3 | 51% | 21/23 | pass | 7.8 | 3/3 | 120 | Apache-2.0 |
| trafilatura+h2m | 25/27 | 25/27 | 9/10 | 3/5 | 4/4 | 3/3 | 52% | 21/23 | pass | 8.5 | 3/3 | 111 | Apache-2.0 + MIT |
| trafilatura+markdownify | 25/27 | 25/27 | 9/10 | 1/5 | 2/4 | 3/3 | 27% | 21/23 | pass | 9.7 | 3/3 | 122 | Apache-2.0 + MIT |
| readability-lxml+markdownify | 19/27 | 16/27 | 6/10 | 2/5 | 2/4 | 3/3 | 26% | 23/23 | pass | 13 | 0/3 | 122 | Apache-2.0 + MIT |
| readability-lxml+h2m | 19/27 | 16/27 | 6/10 | 3/5 | 2/4 | 3/3 | 32% | 23/23 | pass | 12 | 0/3 | 114 | Apache-2.0 + MIT |
| readability-lxml+html2text | 19/27 | 16/27 | 6/10 | 2/5 | 2/4 | 3/3 | 32% | 23/23 | pass | 12 | 0/3 | 120 | Apache-2.0 + GPL-3.0-or-later |
| mozilla-readability+h2m | 26/27 | 22/27 | 9/10 | 5/5 | 4/4 | 3/3 | 73% | 23/23 | pass | 25 | 2/3 | 628 | Apache-2.0 + MIT + MIT |
| defuddle | 25/27 | 22/27 | 9/10 | 5/5 | 4/4 | 3/3 | 50% | 21/23 | fail | 64 | 3/3 | 710 | MIT + MIT |
| resiliparse+h2m | 26/27 | 26/27 | 9/10 | 0/5 | 4/4 | 3/3 | 65% | 18/23 | pass | 1.3 | 3/3 | 24 | Apache-2.0 + MIT |
| h2m-aggressive | 27/27 | 27/27 | 10/10 | 5/5 | 4/4 | 3/3 | 96% | 11/23 | pass | 1.3 | 3/3 | 30 | MIT |
| htomd | 24/27 | 23/27 | 8/10 | 2/5 | 4/4 | 3/3 | 69% | 21/23 | pass | 5.9 | 3/3 | 54 | MIT |
| crawl4ai | 27/27 | 27/27 | 10/10 | 3/5 | 3/4 | 3/3 | 60% | 19/23 | fail | 41 | 3/3 | 461 | Apache-2.0 (vendors html2text code, GPL-3.0 upstream) |
| h2m (whole page) | 27/27 | 27/27 | 10/10 | 5/5 | 4/4 | 3/3 | 96% | 0/23 | pass | 1.3 | 3/3 | 30 | MIT |
| markdownify (whole page) | 25/27 | 25/27 | 9/10 | 4/5 | 4/4 | 3/3 | 80% | 0/23 | fail | 14 | 3/3 | 116 | MIT |

Per page, corpus assertions passed · bench checks passed:

| Page | trafilatura | trafilatura+h2m | trafilatura+markdownify | readability-lxml+markdownify | readability-lxml+h2m | readability-lxml+html2text | mozilla-readability+h2m | defuddle | resiliparse+h2m | h2m-aggressive | htomd | crawl4ai | h2m (whole page) | markdownify (whole page) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| example-domain | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 |
| wikipedia-article | 4/4 · 5/5 | 4/4 · 5/5 | 4/4 · 5/5 | 3/4 · 4/5 | 3/4 · 4/5 | 3/4 · 4/5 | 3/4 · 5/5 | 4/4 · 5/5 | 4/4 · 4/5 | 4/4 · 4/5 | 4/4 · 5/5 | 4/4 · 5/5 | 4/4 · 1/5 | 4/4 · 1/5 |
| govuk-guidance | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 3/4 | 2/2 · 3/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 1/4 | 2/2 · 1/4 |
| arxiv-abstract | 3/3 · 3/4 | 3/3 · 3/4 | 3/3 · 3/4 | 3/3 · 3/4 | 3/3 · 3/4 | 3/3 · 3/4 | 3/3 · 4/4 | 3/3 · 2/4 | 3/3 · 2/4 | 3/3 · 1/4 | 1/3 · 3/4 | 3/3 · 1/4 | 3/3 · 1/4 | 3/3 · 1/4 |
| mdn-reference | 2/2 · 6/6 | 2/2 · 6/6 | 2/2 · 5/6 | 2/2 · 5/6 | 2/2 · 5/6 | 2/2 · 5/6 | 2/2 · 6/6 | 2/2 · 6/6 | 2/2 · 5/6 | 2/2 · 5/6 | 2/2 · 6/6 | 2/2 · 6/6 | 2/2 · 3/6 | 2/2 · 3/6 |
| quotes-static | 3/3 · 2/2 | 3/3 · 2/2 | 3/3 · 2/2 | 0/3 · 2/2 | 0/3 · 2/2 | 0/3 · 2/2 | 3/3 · 2/2 | 1/3 · 2/2 | 2/3 · 2/2 | 3/3 · 2/2 | 3/3 · 2/2 | 3/3 · 2/2 | 3/3 · 0/2 | 3/3 · 0/2 |
| books-product | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 0/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 |
| python-docs-asyncio-task | 3/3 · 6/7 | 3/3 · 6/7 | 3/3 · 5/7 | 2/3 · 5/7 | 2/3 · 6/7 | 2/3 · 5/7 | 3/3 · 7/7 | 3/3 · 6/7 | 3/3 · 6/7 | 3/3 · 5/7 | 2/3 · 6/7 | 3/3 · 4/7 | 3/3 · 4/7 | 3/3 · 2/7 |
| hn-front | 2/4 · 0/2 | 2/4 · 0/2 | 2/4 · 0/2 | 1/4 · 2/2 | 1/4 · 2/2 | 1/4 · 2/2 | 4/4 · 2/2 | 4/4 · 2/2 | 4/4 · 0/2 | 4/4 · 0/2 | 4/4 · 0/2 | 4/4 · 0/2 | 4/4 · 0/2 | 2/4 · 0/2 |
| python-docs-stdtypes | 3/3 · 5/5 | 3/3 · 5/5 | 3/3 · 3/5 | 3/3 · 5/5 | 3/3 · 5/5 | 3/3 · 5/5 | 3/3 · 5/5 | 3/3 · 5/5 | 3/3 · 4/5 | 3/3 · 3/5 | 3/3 · 4/5 | 3/3 · 5/5 | 3/3 · 2/5 | 3/3 · 2/5 |

Versions:

| Pipeline | Main content | Converter | Versions | Note |
|---|---|---|---|---|
| trafilatura | trafilatura | trafilatura | trafilatura 2.4.0 | original HTTP settings (favor_recall, links, tables) |
| trafilatura+h2m | trafilatura (html out) | html-to-markdown | trafilatura 2.4.0, html-to-markdown 4.0.3 |  |
| trafilatura+markdownify | trafilatura (html out) | markdownify | trafilatura 2.4.0, markdownify 1.2.4 |  |
| readability-lxml+markdownify | readability-lxml | markdownify | readability-lxml 0.9, markdownify 1.2.4 |  |
| readability-lxml+h2m | readability-lxml | html-to-markdown | readability-lxml 0.9, html-to-markdown 4.0.3 |  |
| readability-lxml+html2text | readability-lxml | html2text | readability-lxml 0.9, html2text 2025.4.15 | GPL: out of process only |
| mozilla-readability+h2m | Mozilla Readability (node) | html-to-markdown | @mozilla/readability 0.6.0, jsdom 31.0.1, html-to-markdown 4.0.3 | JavaScript: needs a node worker |
| defuddle | Defuddle (node) | Defuddle | defuddle 0.19.13, jsdom 31.0.1 | JavaScript: needs a node worker |
| resiliparse+h2m | resiliparse main_content | html-to-markdown | resiliparse 2.1.0, html-to-markdown 4.0.3 |  |
| h2m-aggressive | html-to-markdown preprocessing | html-to-markdown | html-to-markdown 4.0.3 |  |
| htomd | htomd | htomd | htomd 0.1.1 |  |
| crawl4ai | Crawl4AI pruning filter | Crawl4AI (html2text fork) | crawl4ai 0.9.6 | today's browser tier |
| h2m (whole page) | none | html-to-markdown | html-to-markdown 4.0.3 | baseline: no main-content step |
| markdownify (whole page) | none | markdownify | markdownify 1.2.4 | baseline: no main-content step |
<!-- bench:table:end -->

## Licence and Python 3.14

| Candidate | Licence | Python 3.14 |
|---|---|---|
| trafilatura 2.4.0 | Apache-2.0 | yes, pure Python wheel |
| html-to-markdown 4.0.3 | MIT | yes, Rust core in a cp311-abi3 wheel |
| markdownify 1.2.4 | MIT | yes, pure Python |
| html2text 2025.4.15 | GPL-3.0-or-later | yes, pure Python; GPL means out of process only (AGENTS.md) |
| readability-lxml 0.9 | Apache-2.0 | yes, pure Python (declares `<3.15`) |
| resiliparse 2.1.0 | Apache-2.0 | yes, cp314 wheel |
| htomd 0.1.1 | MIT | yes, pure Python |
| crawl4ai 0.9.6 | Apache-2.0; carries a modified copy of html2text, which is GPL-3.0-or-later upstream | yes, pure Python; 97 dependencies |
| @mozilla/readability 0.6.0 + jsdom 31.0.1 | Apache-2.0, MIT | not Python: node worker |
| defuddle 0.19.13 + jsdom 31.0.1 | MIT | not Python: node worker |

Looked at and left out:

- python-readability 0.1.3 runs Mozilla Readability inside Python through
  pythonmonkey and installs on 3.14. It declares no licence, and it installs a
  top-level package named `readability` that overwrites readability-lxml's.
  Mozilla Readability is measured through node instead.
- readability-python 0.5.0, a port of go-readability, pins `lxml<5`. The last
  lxml 4.x release has no wheel newer than cp312.
- domdown 0.3.11 declares no licence.
- markitdown converts HTML with markdownify after dropping scripts and styles,
  and has no main-content step, so the markdownify rows cover it.
- Model-based extractors (ReaderLM, MinerU-HTML) need a GPU model per page.
  They are out of scope for a converter that runs on every result.

## Limits

- 10 scored pages is a small corpus. One page can move a column a lot.
- The bench checks in `expect.toml` were picked by hand from the fixtures.
  The tests prove each string is where it claims to be. They do not prove the
  set is complete.
- `h2m-aggressive` and the two whole-page rows do no real main-content
  selection. They pass the corpus assertions because those assertions only ask
  for text to be present. The boilerplate column is what tells them apart.

## Run it

```sh
uv sync --project bench/convert  # candidates pinned in bench/convert/uv.lock
(cd bench/convert/js && npm ci --ignore-scripts)    # Mozilla Readability, Defuddle, jsdom
uv run --project bench/convert bench/convert/bench.py           # print the tables
uv run --project bench/convert bench/convert/bench.py --write   # update this file and results.json
```

Without node, the two JavaScript rows show a worker error and the rest still
run. The Markdown of every page lands in `bench/convert/out/` (gitignored).
`results.json` holds every check per page and pipeline, without page text.
The scorer and the fixture checks run in CI from `tests/bench/`; the
candidates themselves do not, because they live in this folder's own uv
project.

| File | What it is |
|---|---|
| `bench.py` | Runs every pipeline, scores it, renders the tables. |
| `worker.py` | Runs one pipeline over the pages in its own process. |
| `pipelines.py` | The candidates: a main-content step plus a converter. |
| `score.py` | Corpus assertions and bench checks on Markdown. Standard library only. |
| `fixtures.py` | Loads the corpus pages. Standard library only. |
| `expect.toml` | Bench-only expectations per page. |
| `js/run.mjs` | Mozilla Readability and Defuddle for node. |
