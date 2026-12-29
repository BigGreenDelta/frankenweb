# firecrawl-local engine

Firecrawl Local 0.1.1 is the optional local fallback for PDF and DOCX after
Docling. Other Office formats go directly to this reader.
It is built from its crates.io crate with `cargo install --locked` and runs as a
separate process on a loopback HTTP port.

**Licence boundary.** Firecrawl Local is AGPL-3.0. frankenweb never imports, links
or vendors it. This folder builds the unmodified crate; the core talks to the
binary over HTTP only.

## Files

| File | What it does |
|---|---|
| `Containerfile` | Three stages: `builder`, `binary`, `runtime` (the default). |
| `entrypoint.sh` | The only supported launcher. Refuses a `FIRECRAWL_API_KEY`, gives the binary a fixed environment with the cloud off, starts `serve` on 127.0.0.1. |
| `healthcheck.sh` | Healthy only when `/health` is Firecrawl Local and `OPTIONS /v2/search` answers `501 CLOUD_ONLY`. |
| `build.sh` | Builds the image, copies the store layout out (binary, entrypoint, health check), prints build time, image size and binary sha256. |

The Containerfile uses no BuildKit-only syntax (`ADD --checksum`, `COPY --chmod`,
`RUN --mount`), so podman, buildah and the legacy docker builder all build it.

Tests: `tests/engines/test_firecrawl_local_*.py`.

## Pins

| What | Pin |
|---|---|
| Crate | `firecrawl-local` 0.1.1 from crates.io |
| Crate sha256 | `5a0f837d8b3687aab45c6d4ad5c2dddf21849c883501e24145df4c32787be964` (the crates.io index `cksum`; checked with `sha256sum -c` before unpacking) |
| Cargo.lock in the crate, sha256 | `85fad694d1bbdf08fa2ebe1371a9b8072c017243da4eaeef688aa6e509168162` (checked before the build) |
| Builder image | `docker.io/library/rust` 1.100.1-slim-trixie, `sha256:391b75c3f92c9be38199a8c5b93a4e05394f1b33e288aac99f327706f918a578` |
| Runtime image | `docker.io/library/debian` trixie-20261123-slim, `sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0` |

Why the crate and not a git commit: the published crate carries a vendored copy
of shared code that the repository only produces with a packaging script, and its
`.cargo_vcs_info.json` marks the source commit
(`7c16513e6ada9df5d9a6cfa6a1a1cfda3c841f9d`) as dirty. The crate is the exact
released artefact.

`aws-lc-sys` is forced to its cc builder (`AWS_LC_SYS_CMAKE_BUILDER=0`,
`AWS_LC_SYS_USE_SYSTEM=0`), so the build needs no cmake and never links a
system AWS-LC.

The runtime stage installs no packages. It takes the CA bundle from the pinned
builder image (rustls reads the system store for HTTPS targets). The binary
needs only `libc`, `libm` and `libgcc_s`, which the Debian slim image has.

## Serve flags, verified against the 0.1.1 source

The plan listed these as unverified. From `src/main.rs` and `src/serve.rs` of
the crate, and `firecrawl-local --browser never serve --help`:

- `--browser <auto|never|always>` is a **global** flag (before or after the
  subcommand); env `FIRECRAWL_LOCAL_BROWSER`; default `auto`. `off` also means never.
- `serve --host <IP>`: default `127.0.0.1`. A non-loopback host refuses to start
  without `--token`.
- `serve --port <N>` / `-p`: default 3002.
- `serve --token <T>` (env `FIRECRAWL_LOCAL_TOKEN`), `--allowed-host <NAME>`
  (repeatable; Host header allowlist, loopback names always pass),
  `--allow-private` (env `FIRECRAWL_LOCAL_ALLOW_PRIVATE`; lets callers scrape
  private-network targets), `--user-agent <UA>` (env `FIRECRAWL_LOCAL_USER_AGENT`).
- `FIRECRAWL_CLOUD`: `off|false|0|none|no|disabled|disable` is off;
  `search|search-only` passes search on; `auto|on|...` (and unset) falls back to
  the cloud. An unknown value counts as off.

**No argv flag turns the cloud off.** `serve` has no such flag, and with
`FIRECRAWL_CLOUD` unset the binary falls back to the cloud. So the binary is
never started directly, on any route: the entrypoint is the server argv.

```
{bin}/firecrawl-local-entrypoint --port {port}
```

The entrypoint then runs `{bin}/firecrawl-local --browser never serve --host 127.0.0.1 --port {port}`
with the fixed environment below.

## What the entrypoint enforces

- `FIRECRAWL_API_KEY` present, even empty: exit 64, nothing starts.
- It runs the file `firecrawl-local` next to itself. No variable can point it at
  another program.
- It sets `PATH` first and calls `/usr/bin/env` by absolute path, so a caller's
  `PATH` cannot swap in another `env`.
- The binary gets exactly this environment, whatever the caller set:

  | Variable | Value |
  |---|---|
  | `PATH` | `/usr/local/bin:/usr/bin:/bin` |
  | `HOME`, `FIRECRAWL_LOCAL_HOME` | `/nonexistent/firecrawl-local` |
  | `FIRECRAWL_CLI_CREDENTIALS` | `/nonexistent/firecrawl-local/no-login.json` |
  | `FIRECRAWL_CLOUD` | `off` |
  | `FIRECRAWL_LOCAL_BROWSER` | `never` |
  | `TMPDIR`, `LANG`, `SSL_CERT_FILE` | `/tmp`, `C.UTF-8`, `/etc/ssl/certs/ca-certificates.crt` |

  The home path does not exist: no saved login can be read and no install ID
  can be written. A caller's cloud mode, API URL, token, proxies, `HOME` and
  `LD_PRELOAD` never reach the binary.
- It listens on `127.0.0.1`. The port is `--port <N>`, else
  `FIRECRAWL_LOCAL_PORT`, else 3002. The image has no `EXPOSE`.
- The only other accepted argument is `--allow-private` (used by the tests).
  Anything else: exit 64.
- In the image it runs as uid 10001 (`firecrawl`).

## Health check

`firecrawl-local-healthcheck [port]` (bash `/dev/tcp`, no curl in the image):

1. `GET /health` answers 200 with `"engine":"firecrawl-local"`.
2. `OPTIONS /v2/search` answers 501 with `"code":"CLOUD_ONLY"`. Firecrawl Local
   gives that answer only with the cloud hand-off off. With `auto` or `search`
   it answers 403 `CROSS_SITE_REQUEST` and forwards nothing.

The image declares it as `HEALTHCHECK`. Podman keeps that only with
`--format docker` (`build.sh` passes it); compose can run the same command.

## Using it in the stack

Build once per recipe on a trusted machine. From the project root, set the
builder output to the directory that compose mounts read-only at sync time: `local/`
in the folder with `compose.yaml`, which is `deploy/local/` when you run from the clone.

```
FW_BINARY_OUT=deploy/local/firecrawl-local bash engines/firecrawl-local/build.sh
```

For a development store put the same directory under `FW_LOCAL`. Use the
usual locked sync and generation selection. An absent directory leaves
Docling available on its own. A partial build, changed checksum or stale recipe
fails sync. The build directory is trusted like the local configuration.
Checksums detect drift and do not authenticate an untrusted build.

Sync copies the binary and the locked entrypoint into the generation.
The core supervises `{bin}/firecrawl-local-entrypoint --port {port}` with
a port it chooses, the worker privilege drop and no inherited environment.
It checks the version and both HTTP probes through the adapter.
Private targets stay disabled. The standalone image is for independent
testing. Set the port with `FIRECRAWL_LOCAL_PORT` in the container so
its health check uses the same port.

There is no OCR. Version 0.1.1 can flag a text-only page as scanned and
join its lines. The adapter accepts a flagged single page with several
readable words or a two-word heading. It rejects empty output, page numbers
and signs of missing text. This is a heuristic. A heading can survive when
the rest of a scan is missing, and very short fragments may be genuine.
The default document chain ends locally in either case.

## Measured

Container numbers come from the `containers` workflow (`.github/workflows/containers.yml`)
on GitHub-hosted `ubuntu-24.04` runners with podman, cold cache.

| Run | `build.sh` total | of which `cargo install` | Image bytes | Binary sha256 (that run only) |
|---|---|---|---|---|
| [48966421248](https://github.com/BigGreenDelta/frankenweb/actions/runs/48966421248) | failed after the build (no total printed) | 5 min 24 s | - | - |
| [48967069992](https://github.com/BigGreenDelta/frankenweb/actions/runs/48967069992) | 406 s | 6 min 19 s | 105,504,166 | `ec52b602...` |
| [48967779414](https://github.com/BigGreenDelta/frankenweb/actions/runs/48967779414) | 428 s | 6 min 36 s | 105,504,165 | `ca726744...` |
| [48968507624](https://github.com/BigGreenDelta/frankenweb/actions/runs/48968507624) | 331 s | 5 min 08 s | 105,504,161 | `9c2b8fb0...` |
| [48969109943](https://github.com/BigGreenDelta/frankenweb/actions/runs/48969109943) | 442 s | 6 min 54 s | 105,504,165 | `d5037212...` |
| [48971650874](https://github.com/BigGreenDelta/frankenweb/actions/runs/48971650874) | 329 s | 5 min 07 s | 105,505,190 | `a26fcc92...` |

- Runtime image: about 105 MB (105.5 million bytes).
- Binary: 23,950,472 bytes in every run (stripped, fat LTO).
- Native build for comparison: 205 s on a 32-thread Linux host, binary
  23,986,608 bytes.

**The build is not bit-reproducible.** Five runs of the same builder stage gave
five binary hashes at the same size: `ec52b602...`, `ca726744...`, `9c2b8fb0...`,
`d5037212...`, `a26fcc92...`. No run kept its binary: the workflow uploads no artifact.

So a binary hash is never a committed pin. What the repo pins are the build
inputs: the crate sha256, the Cargo.lock sha256, both image digests and the
recipe files in this folder. A host that builds the binary may record the hash
of its own copy, but only as a store-integrity check on that host (its store or
`engines.local.lock`), checked when the stored copy is reused. A rebuild gives a
new hash, and that is expected.

Checked by the first image builds: the builder image's CA bundle path, the C
toolchain for `aws-lc-sys`, `zstd-sys` and mimalloc (gcc only, no cmake), and
an HTTPS scrape from the runtime image (status 200 through the CA bundle).

## Locked server

The Cargo kind supports only this reviewed recipe. To opt out completely
set `enabled = false` in the local override and regenerate the local lock.

```toml
[engines.firecrawl-local]
kind = "cargo"
package = "firecrawl-local"
version = "0.1.1"
path = "engines/firecrawl-local"
entry = "frankenweb.engines.firecrawl_local:FirecrawlLocal"
licence = "AGPL-3.0-only"
caps = ["pdf", "office_docs"]
cost = "free"
update = "strict"
run = { mode = "server", protocol = "firecrawl-v2", args = ["{bin}/firecrawl-local-entrypoint", "--port", "{port}"] }
health = { kind = "adapter" }
env_allow = []
enabled = true
```

The aggregate lock records the crate, Cargo.lock, builder and runtime image
pins and the hash of the recipe manifest. The local binary SHA256 contributes
to the generation ID. The generation records both binary and install tree
hashes so a rebuild can coexist with a working previous generation.

## Tests

```
uv run pytest tests/engines                     # recipe, entrypoint and health check (CI)
FIRECRAWL_LOCAL_TEST_BIN=<binary> uv run pytest tests/engines   # + the real binary
uv run pytest -m container tests/engines        # + the image (FW_ENGINE, FW_IMAGE)
```

- `ci.yml` (required) runs the recipe, entrypoint and health-check tests, the
  entrypoint under both dash and bash.
- The `containers` workflow (not required) builds the image, runs the
  real-binary tests with the binary from that image, then the container tests,
  then one HTTPS scrape.

The real-binary and container tests start the server through the entrypoint
with a hostile caller environment: cloud `auto`, a stub "cloud" URL, browser
`always`, a foreign `HOME`, a token and a proxy. Then they check:

- the health check passes;
- the binary's `/proc/<pid>/environ` is exactly the fixed set, and its
  `/proc/<pid>/cmdline` is exactly the expected argv;
- a generated docx and PDF scrape from a loopback server;
- a blocked page (403 plus a bot-check heading) stays local: zero hits on the
  stub cloud;
- a key (even empty) and any argument but `--port` and `--allow-private` are
  refused with exit 64.

A control run starts the binary without the entrypoint, cloud `auto`. Its
health check must fail with 403 and the blocked page must reach the stub cloud.
That proves the probes above can fail.

## Upstream notes

- The Cargo.lock inside the crate holds 4 crates that are yanked on crates.io,
  with no yank message: `pin-project-lite` 0.2.17, `serde` 1.0.229, `serde_core`
  1.0.229 and `serde_derive` 1.0.229. `--locked` builds them anyway (cargo warns).
  RustSec has no advisory for them. Check this again on the next version bump.
- If the image or the binary is ever shared outside this machine, AGPL-3.0
  section 6 needs a source offer. The source is the unmodified crate on crates.io
  (pinned above).
