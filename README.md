<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
    <img src="docs/assets/hero-light.svg" alt="frankenweb: a web page with a monster face, stitched from four coloured patches" width="820">
  </picture>
</p>

<p align="center">
  <b>A web reader for AI agents, stitched together from other people's best engines.</b><br>
  The cheap way first, your VPN when a site slams the door, and an honest answer when something is missing.
</p>

<p align="center">
  <a href="https://github.com/BigGreenDelta/frankenweb/actions/workflows/ci.yml"><img src="https://github.com/BigGreenDelta/frankenweb/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <a href="https://github.com/BigGreenDelta/frankenweb/releases/latest"><img src="https://img.shields.io/github/v/release/BigGreenDelta/frankenweb" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/BigGreenDelta/frankenweb" alt="Licence: MIT"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2FBigGreenDelta%2Ffrankenweb%2Fmain%2Fpyproject.toml" alt="Python version"></a>
</p>

## What it is

Agents are bad at the web. They fetch a page, get a cookie banner, a login wall or an empty
app shell, and then summarise it with great confidence.

Frankenweb is an MCP server you run yourself that sits between your agent and the web. It
routes each URL to a fetcher, a browser, a document parser or a reader written for that site,
then checks whether the result is the real page. Your agent gets clean Markdown or JSON and a
status it can trust: `ok`, `partial`, `blocked` or `error`.

The name is accurate. The parts belong to other people. The stitches are ours.

## See it work

Your agent wants the files and print settings of a 3D model. Plain `curl` gets a 403
and "Enable JavaScript and cookies to continue". Frankenweb has a reader for this site
(real answers, December 2026, trimmed):

```json
{"urls": ["https://www.printables.com/model/3161-3d-benchy"], "format": "markdown"}
```

```markdown
---
title: "3D BENCHY"
status: "ok"
engine: {"id": "scrapling-http", "version": "0.5.1", "step": "route:printables", ...}
tokens_est: 647
cost: {"class": "free", "wall_s": 0.636, "credits": 0.0}
warnings: []
...
---

# 3D BENCHY

Rating: 4.94 (4248) | Likes: 23286 | Downloads: 624310 | Makes: 9203 | Comments: 9919
...
| File | Printer | Material | Layer height | Nozzle | Weight | ...
| --- | --- | --- | --- | --- | --- | ...
| BonkersBenchy_PLA_8m.bgcode | Prusa MK4S | PLA | 0.28 mm | 0.40 mm | 6 g | ...
```

Now ask the Python docs for something they do not have, with
`"intent": {"kind": "resource", "required": ["files", "downloads"]}`. You get the page, and
the truth:

```yaml
status: "partial"
warnings: ["Recovery stopped: no eligible action for required evidence",
           "Required evidence unresolved: files (missing), downloads (missing)"]
```

## What it can do

- **Read pages** as Markdown, JSON or both. Every answer names the engine that read it.
  The built-in HTML reader keeps dates, captions, lists of links and comments.
  A long discussion can make the answer much longer.
- **Keep answers short.** Ask for one section, only the tables or the first 2,000
  characters, then continue from a cursor. Repeated reads come from a cache.
- **Read documents.** PDF and Word files are converted on your own CPU, with OCR for scans.
- **Search** through your own SearXNG, follow a site's links, read Reddit threads.
- **Take another way out.** Some sites turn away a whole country or network. Give it the proxy
  of your VPN, and a page that is blocked or fails to load gets one more try from there.
  Everything else goes out directly. [How to set it](docs/running.md#vpn-exit).
- **Use your logins, carefully.** You sign in yourself. Cookies live in 1Password and in
  memory, never on the router's disk, and never go to a remote engine.
- **Never surprise you with a bill.** No paid engine ships today. The guard for one does: no
  budget means no spending, and going over it needs a yes from you, not from the agent.
- **Swap parts safely.** Installed engines are pinned and locked. A new set is built beside
  the live one, and `fw engines use previous` puts the old one back.
- **Show its work.** A small settings and stats site lists engines, health, calls and costs.

### Sites with their own reader

These know where the facts are. If one fails, most fall back to the general route. It is a very
specific list because it is one person's list. A new site takes a Python module and a rule in
[chains.toml](chains.toml).

| Site | What you get |
|---|---|
| **Amazon UK** | Product facts, every variant with its own price, search results |
| **AliExpress** | Variants with price and stock, specs, text inside seller images, search. Needs [1Password Connect or one setting](docs/sessions.md); sale prices need a login |
| **eBay** UK and US | Listings, variations, search and sold results. Needs an eBay API key; sold results need a login |
| **CeX** | Search with grade, price and stock |
| **Gumtree** | Search results with price, place, age and link. Use the path form, `gumtree.com/uk/srpsearch+dyson+v8` |
| **PriceSpy UK** | Product pages with every shop's offer: price, delivery, condition, stock and link |
| **CPC, Farnell UK** | Price breaks, stock, attributes. Needs an element14 API key |
| **Reddit** | Threads with comments, listings, search. Live listings need a login, otherwise an archive answers |
| **Printables, MakerWorld, Thingiverse** | Model details, files, search. Some downloads need a login, and Thingiverse needs an API token |
| **Autotrader UK, Group 1** | Car specs, price, mileage. Autotrader adds how the price compares with the market, running costs and the vehicle check |
| **Hetzner** | Cloud and dedicated server tables with prices |
| **DVLA and four plate dealers** | UK number plates in one table, with VAT and fees made comparable |

## How a read travels

```mermaid
flowchart TD
    A([Agent asks<br/>for a URL]):::blue --> R[Site reader,<br/>if there is one]:::green
    R -. no luck .-> H[Plain HTTP]:::amber
    H -- PDF or Office --> D[Local document<br/>parser]:::amber
    H -- empty or blocked --> B[Stealth browser]:::coral
    B -. still blocked .-> V[VPN exit<br/>if you set one]:::coral
    R & D & H & B & V --> O([Answer with<br/>an honest status]):::blue
    classDef green fill:#7cc79a,stroke:#12181c,color:#12181c
    classDef amber fill:#f2b84b,stroke:#12181c,color:#12181c
    classDef coral fill:#ef8168,stroke:#12181c,color:#12181c
    classDef blue fill:#86a6f2,stroke:#12181c,color:#12181c
```

After every step a judge asks one question: is this the real page? A login wall with a
polite `200 OK` is not. A short page that is really just short does not earn a browser, and
a 404 ends the trip. Cached pages skip all of this, and requests to one host go one at a time
with a pause between them.

## Quick start

You need Linux x64 and Podman or Docker with Compose. No containers?
[Run it from source](docs/development.md#run-it-from-source).

**1. Start it, read a page.** With Docker, type `docker` for `podman`. The first start
downloads the image, the engines and two browsers, about 3 GB on disk. That takes about a minute
on a fast connection and a few on a slow one.

```bash
mkdir -p frankenweb
cd frankenweb
curl -fLO https://github.com/BigGreenDelta/frankenweb/releases/latest/download/compose.yaml
mkdir -p local
podman compose up -d
for i in {1..60}; do podman compose exec -T web fw fetch https://example.com/ && break; sleep 2; done
```

`core not reachable` means it is still starting, so the last line tries again. If it ends without
a page, look at `podman compose logs web`.

This runs the newest [release](https://github.com/BigGreenDelta/frankenweb/releases), and
`compose.yaml` is the only file it needs. Run later `compose` commands in that folder. You can
also [update it, stay on one version](docs/running.md#update) or
[build the image yourself](docs/running.md#build-the-image-yourself).

**2. Open the door for clients.** That fetch used a private socket. The network
port stays locked until you give it a key. The router keeps only a hash of it in memory, so load
it again after a restart.

```bash
export FW_TOKEN=$(openssl rand -hex 32)
printf %s "$FW_TOKEN" | podman compose exec -T web fw secrets load-mcp
```

**3. Connect an agent.** For Claude Code, in the same terminal:

```bash
claude mcp add --transport http frankenweb http://127.0.0.1:9555/mcp \
  --header 'Authorization: Bearer ${FW_TOKEN}'
claude
```

Any other MCP client works too: Streamable HTTP at `http://127.0.0.1:9555/mcp`, with the
same `Authorization` header. The settings site is at <http://127.0.0.1:9561>.

## What it does not do

- **It does not break bot walls or solve CAPTCHAs.** Its browser looks like a normal one, and
  that is often enough. When a site still says no, you get `blocked`, not a clever trick.
- **It is not a product.** It is a homelab project for one person and their agents: no user
  accounts, no uptime promise, and defaults that follow the owner's habits.
- **It is not a mirror.** It reads the pages you ask for and does not download whole sites.
- **It does not belong on the open internet.** The settings site has no login. Keep both
  ports private.

## Documentation

- **Run it:** [the stack](docs/running.md), [client access](docs/access.md),
  [logins](docs/sessions.md), [the `fw` command](docs/cli.md)
- **Use it:** [MCP tools](docs/tools.md), [intents and payloads](docs/intents-and-payloads.md),
  [documents](docs/documents.md)
- **Change it:** [development](docs/development.md), [design](docs/DESIGN.md),
  [security](docs/SECURITY.md), [contributor rules](AGENTS.md)

## The donors

Frankenweb is mostly good taste in other people's work. Go and star theirs.

| Engine | Its job here | Licence |
|---|---|---|
| [Scrapling](https://github.com/D4Vinci/Scrapling) | Plain HTTP reads | BSD-3-Clause |
| [Patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) | Stealth browser | Apache-2.0 |
| [Playwright](https://github.com/microsoft/playwright-python) | Browser for some site readers | Apache-2.0 |
| [html-to-markdown](https://github.com/xberg-io/html-to-markdown) | HTML to Markdown | MIT |
| [Docling](https://github.com/docling-project/docling) | PDF and Word | MIT |
| [RapidOCR](https://github.com/RapidAI/RapidOCR) | Text in images and scans | Apache-2.0 |
| [SearXNG](https://github.com/searxng/searxng) | Search, on your own instance | AGPL-3.0 |
| [Firecrawl Local](https://github.com/firecrawl/firecrawl) | Optional: other Office files | AGPL-3.0 |

Wired in but off by default: [searxNcrawl](https://github.com/DasDigitaleMomentum/searxNcrawl)
(MIT) and [Obscura](https://github.com/h4ckf0r0day/obscura) (Apache-2.0). AGPL engines only run
as separate programs. Exact versions are in [engines.toml](engines.toml).

## Licence

[MIT](LICENSE) for the stitches. Each part keeps its own.
