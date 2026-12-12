# Converter bake-off

<!-- bench:table:start -->
| Pipeline | Corpus assertions | Pages green | Tables | Lists | Code | Links kept | No boilerplate | B2 | ms/page | Amazon ok | Amazon ms/page | Licence |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| trafilatura | 25/27 | 9/10 | 3/5 | 4/4 | 3/3 | 52% | 21/23 | pass | 8.1 | 3/3 | 116 | Apache-2.0 |
| trafilatura+h2m | 25/27 | 9/10 | 3/5 | 4/4 | 1/3 | 52% | 21/23 | pass | 7.9 | 3/3 | 117 | Apache-2.0 + MIT |
| readability-lxml+markdownify | 19/27 | 6/10 | 2/5 | 2/4 | 3/3 | 32% | 23/23 | pass | 13 | 0/3 | 112 | Apache-2.0 + MIT |
| readability-lxml+h2m | 19/27 | 6/10 | 2/5 | 2/4 | 3/3 | 32% | 23/23 | pass | 12 | 0/3 | 109 | Apache-2.0 + MIT |
| readability-lxml+html2text | 19/27 | 6/10 | 0/5 | 2/4 | 3/3 | 32% | 23/23 | pass | 12 | 0/3 | 109 | Apache-2.0 + GPL-3.0-or-later |
| mozilla-readability+h2m | 26/27 | 9/10 | 4/5 | 4/4 | 3/3 | 73% | 23/23 | pass | 24 | 2/3 | 573 | Apache-2.0 + MIT + MIT |
| defuddle | 25/27 | 9/10 | 4/5 | 3/4 | 3/3 | 50% | 21/23 | fail | 61 | 3/3 | 695 | MIT + MIT |
| resiliparse+h2m | 26/27 | 9/10 | 0/5 | 4/4 | 3/3 | 65% | 18/23 | pass | 1.2 | 3/3 | 24 | Apache-2.0 + MIT |
| h2m-aggressive | 27/27 | 10/10 | 4/5 | 4/4 | 3/3 | 96% | 11/23 | pass | 1.3 | 3/3 | 30 | MIT |
| htomd | 24/27 | 8/10 | 2/5 | 4/4 | 3/3 | 69% | 21/23 | pass | 5.8 | 3/3 | 51 | MIT |
| crawl4ai | 27/27 | 10/10 | 4/5 | 3/4 | 2/3 | 81% | 19/23 | pass | 36 | 3/3 | 443 | Apache-2.0 (bundles a GPL-3.0 html2text fork) |
| markdownify (whole page) | 27/27 | 10/10 | 4/5 | 4/4 | 3/3 | 97% | 0/23 | fail | 13 | 3/3 | 135 | MIT |

Per page, corpus assertions passed · bench checks passed:

| Page | trafilatura | trafilatura+h2m | readability-lxml+markdownify | readability-lxml+h2m | readability-lxml+html2text | mozilla-readability+h2m | defuddle | resiliparse+h2m | h2m-aggressive | htomd | crawl4ai | markdownify (whole page) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| example-domain | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 | 1/1 · 0/0 |
| wikipedia-article | 4/4 · 5/5 | 4/4 · 5/5 | 3/4 · 4/5 | 3/4 · 4/5 | 3/4 · 4/5 | 3/4 · 5/5 | 4/4 · 5/5 | 4/4 · 4/5 | 4/4 · 4/5 | 4/4 · 5/5 | 4/4 · 5/5 | 4/4 · 1/5 |
| govuk-guidance | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 3/4 | 2/2 · 3/4 | 2/2 · 4/4 | 2/2 · 4/4 | 2/2 · 1/4 |
| arxiv-abstract | 3/3 · 3/4 | 3/3 · 3/4 | 3/3 · 3/4 | 3/3 · 3/4 | 3/3 · 3/4 | 3/3 · 4/4 | 3/3 · 2/4 | 3/3 · 2/4 | 3/3 · 1/4 | 1/3 · 3/4 | 3/3 · 2/4 | 3/3 · 1/4 |
| mdn-reference | 2/2 · 6/6 | 2/2 · 4/6 | 2/2 · 5/6 | 2/2 · 5/6 | 2/2 · 5/6 | 2/2 · 6/6 | 2/2 · 6/6 | 2/2 · 5/6 | 2/2 · 5/6 | 2/2 · 6/6 | 2/2 · 6/6 | 2/2 · 3/6 |
| quotes-static | 3/3 · 2/2 | 3/3 · 2/2 | 0/3 · 2/2 | 0/3 · 2/2 | 0/3 · 2/2 | 3/3 · 2/2 | 1/3 · 2/2 | 2/3 · 2/2 | 3/3 · 2/2 | 3/3 · 2/2 | 3/3 · 2/2 | 3/3 · 0/2 |
| books-product | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 0/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 0/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 | 2/2 · 1/1 |
| python-docs-asyncio-task | 3/3 · 6/7 | 3/3 · 6/7 | 2/3 · 5/7 | 2/3 · 5/7 | 2/3 · 5/7 | 3/3 · 6/7 | 3/3 · 4/7 | 3/3 · 6/7 | 3/3 · 4/7 | 2/3 · 6/7 | 3/3 · 4/7 | 3/3 · 2/7 |
| hn-front | 2/4 · 0/2 | 2/4 · 0/2 | 1/4 · 2/2 | 1/4 · 2/2 | 1/4 · 2/2 | 4/4 · 2/2 | 4/4 · 2/2 | 4/4 · 0/2 | 4/4 · 0/2 | 4/4 · 0/2 | 4/4 · 0/2 | 4/4 · 0/2 |
| python-docs-stdtypes | 3/3 · 5/5 | 3/3 · 5/5 | 3/3 · 5/5 | 3/3 · 5/5 | 3/3 · 4/5 | 3/3 · 5/5 | 3/3 · 5/5 | 3/3 · 4/5 | 3/3 · 3/5 | 3/3 · 4/5 | 3/3 · 5/5 | 3/3 · 2/5 |

Versions:

| Pipeline | Main content | Converter | Versions | Note |
|---|---|---|---|---|
| trafilatura | trafilatura | trafilatura | trafilatura 2.4.0 | today's http tier settings (favor_recall, links, tables) |
| trafilatura+h2m | trafilatura (html out) | html-to-markdown | trafilatura 2.4.0, html-to-markdown 4.0.3 |  |
| readability-lxml+markdownify | readability-lxml | markdownify | readability-lxml 0.9, markdownify 1.2.4 |  |
| readability-lxml+h2m | readability-lxml | html-to-markdown | readability-lxml 0.9, html-to-markdown 4.0.3 |  |
| readability-lxml+html2text | readability-lxml | html2text | readability-lxml 0.9, html2text 2025.4.15 | GPL: out of process only |
| mozilla-readability+h2m | Mozilla Readability (node) | html-to-markdown | @mozilla/readability 0.6.0, jsdom 31.0.1, html-to-markdown 4.0.3 | JavaScript: needs a node worker |
| defuddle | Defuddle (node) | Defuddle | defuddle 0.19.13, jsdom 31.0.1 | JavaScript: needs a node worker |
| resiliparse+h2m | resiliparse main_content | html-to-markdown | resiliparse 2.1.0, html-to-markdown 4.0.3 |  |
| h2m-aggressive | html-to-markdown preprocessing | html-to-markdown | html-to-markdown 4.0.3 |  |
| htomd | htomd | htomd | htomd 0.1.1 |  |
| crawl4ai | Crawl4AI pruning filter | Crawl4AI (html2text fork) | crawl4ai 0.9.6 | today's browser tier |
| markdownify (whole page) | none | markdownify | markdownify 1.2.4 | baseline: no main-content step |
<!-- bench:table:end -->
