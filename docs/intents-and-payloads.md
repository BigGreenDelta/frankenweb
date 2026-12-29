# Intents and payloads

- [Ask for particular facts](#ask-for-particular-facts)
- [What recovery does](#what-recovery-does)
- [Extraction hints](#extraction-hints)
- [Attachments: available on request](#attachments-available-on-request)

## Ask for particular facts

On `crawl`, `crawl_site` and HTTP `POST /v0/fetch`, pass an `intent` object
to require particular evidence. For example, use
`{"kind":"resource","required":["files","likes","collects","downloads"]}`.
The result reports the page type and each field's state and sources. Unresolved
required fields produce a partial result when the reader has usable content.

## What recovery does

The reader checks the HTML and eligible responses from the current page load
before trying recovery. An unresolved required field with a loading signal can
advance from HTTP to one configured free local browser attempt. The browser
checks its initial snapshot before waiting for matching content. The original
read deadline and byte budget cover recovery. Recovery stops after that attempt,
or sooner on a confirmed login or CAPTCHA, unavailable evidence or a limit.
The result reports the unresolved fields and why recovery stopped. Optional
gaps require no recovery. Attachment reads require explicit payload selection.

## Extraction hints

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

## Attachments: available on request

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
