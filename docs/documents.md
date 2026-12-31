# Local documents

The default documents chain contains only `docs`. The first engine for a
PDF or DOCX is `docling`. The optional second engine is `firecrawl-local`.
Other Office formats still use the local URL reader.

## Install and verify

1. Use the repository's locked sync. The core group installs
   `docling-slim[format-pdf,format-docx]` and the locked PDF and Word
   dependencies in the generation environment. The package provides
   Docling's DocumentConverter. It needs no separate Python, GPU, model
   cache or conversion service.
2. To include the fallback, [prepare the locked local build](../engines/firecrawl-local/README.md#using-it-in-the-stack)
   before sync. Its binary digest remains part of the generation identity.
3. Check `fw engines status`. Require the expected current generation,
   `live_verify.ok` and `health.docling.ok`. The parser probe starts the
   same isolated interpreter as a conversion, checks the installed version
   and initializes both pipelines on every probe. A single successful
   conversion cannot establish readiness. Check `health.firecrawl-local.ok`
   independently when that build is installed. A healthy router or a
   successful fallback alone does not verify the primary.
4. For a functional check, request fresh reads of a known PDF and DOCX.
   Check the result's `engine.id` is `docling`, `engine.step` is `docs`,
   the expected text and table cells are present and credits are zero.
   A cached answer may name a previous reader.

## Execution

The router reuses document bytes discovered by the HTTP step, including
extensionless PDFs labelled as text. A discovery without raw bytes
stops the read. For a direct document URL, a free local HTTP engine
downloads the bytes using the docs proxy if set, otherwise the HTTP
proxy. Only the input bytes and a format reach the converter. No URL or
cookies go to the child. It runs once per document with an isolated
interpreter, a small explicit environment and no model downloads. In
the container it drops to the worker identity. Non-root development
requires the same explicit `FW_UNSAFE_SAME_UID_OP=1` opt-in as other
workers. Conversions share a bounded pool of `DOCLING_WORKERS` slots
(1 to 16, default 1). The readiness probe starts a fresh
child in a slot of its own, so it never waits for a conversion and a
conversion never waits for it. Each conversion can also run one
short-lived table reader under the same per-process memory limit.
The document deadline is the request's `timeout`, counted from the
start of the URL's chain. For a URL that names a document, it covers
pacing, download, queueing, conversion and any local retry. A URL
without a document suffix is an ordinary page until its reply: its HTTP
or VPN step, pacing included, keeps the step timeout and falls through
to the next step as for any page. When that reply turns out a document,
the time already spent counts. A discovery that used up the deadline
ends with "document deadline" before any parser starts, with no second
download and no other reader. A transfer that times out after a
successful final response with a body (200, 203 or 206, for example)
ends the same way when its media type or its first bytes name a
document. Either is enough. The media type is read without its
parameters, so `text/html; name="viewer.pdf"` stays a page. A redirect,
an error status or a 204 is a plain timeout. Exact registered aliases
count as their type: `image/pdf`, `application/nappdf` and
`application/x-msword`. So does `text/pdf`, an exact compatibility
value that is not a registered alias. A site route's own page fetch, such as the
product page of a shop route, that runs to the route's limit ends on
its own transfer timeout up to 0.1 s past that limit, and the route
waits at most 0.2 s for it, so its headers and first bytes are still
read. With that evidence the request ends there, with no second fetch.
Without it the route has timed out as before and the chain runs. The
cut bytes are never parsed, and no other step, paid step or spending
guard is asked.
Cancellation stops and reaps every child. A conversion keeps its slot
until its child is drained and reaped, even when it is cancelled again
during that cleanup. The same holds for the probe and while a child is
still being created: a cancellation then waits for the child to start,
kills and reaps it, and only then releases the slot.

Timeout scope by tool:

- `crawl`: `timeout` is the step timeout of each fetch step of a URL,
  given after pacing, and the document deadline. It is not a wall limit
  for the URL: pacing and later steps add time.
- `crawl_site`: `timeout` limits the whole crawl, and each page also
  takes it as its step timeout. A cursor continuation reads one page
  with no crawl limit.
- Caller cancellation is separate from both and stops the read at once.

The default of one conversion fits a host whose free memory is not
known. Raise it only after checking memory, CPU quota and PID headroom
with representative PDF and OCR overlap, counting every active
instance (a staged Core has its own pool and probe). The launcher
passes `DOCLING_WORKERS` to the live and the staged Core. With Compose,
set it in the `web` service `environment` of
[`local/compose.override.yaml`](running.md#local-overrides), or in the shell that runs
`compose up` (`DOCLING_WORKERS=3`).

An unreadable or incomplete conversion may use Firecrawl Local once.
Its local API fetches the original URL again. A good conversion ends
the chain immediately. A blocked download, missing file, size refusal,
worker launch refusal, private session, timeout or cancellation stops
recovery. A URL reader cannot replay a proxied request, including a
document discovered over a VPN.
The returned engine and version identify the reader that succeeded.
The usage record lists the attempted engines.

## Limits

- Input and output each have a 20,000,000 byte limit. The child has a
  2 GiB address-space limit and accepts PDFs up to 250 pages. DOCX
  packages have limits of 5,000 entries, 100,000,000 expanded bytes and
  100,000 grid positions per table.
- Native PDF extraction uses the document's text layer in parser order.
  Only the PDF's own bookmarks can add headings. The reader does not
  infer multi-column reading order.
- On pages with repeated horizontal and vertical rules, pdfplumber
  locates cells. The reader checks each cell against PDFium and replaces
  only the matching native lines, leaving intervening notes intact.
  Shared labels and units repeat across their rows or columns. An
  uncertain header leaves all rows in the body under empty headings.
  Rotated pages stay in plain text. This optional step has up to five
  seconds within the document deadline. On timeout, completed pages keep
  their tables and unfinished pages keep their original text.
- A short page can be valid. Empty and page-number-only pages need
  recovery. With `ocr=true`, RapidOCR reads those pages using CPU models
  shipped in the pinned wheel. Without OCR, a missing page prevents a
  successful primary result. Partial text on a scan may be ambiguous.
- Word conversion preserves table positions. A merged cell contributes
  text at its origin. Single populated rows get blank column headings.
  Empty template rows, merge formatting, fonts and editable fields are
  outside the text and table contract.

## Offline tests

Run `uv run pytest -n auto tests/test_docling.py tests/test_document_order.py tests/engines/test_firecrawl_local_runtime.py`.
Set `FIRECRAWL_LOCAL_TEST_BIN` to a trusted local binary to include the
two-reader comparison. The tests serve the recorded inputs on loopback.
Only the fixture server tests allow private targets. The larger live-only
paper has no recorded body.
