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

For free PDF and Office reads, [build Firecrawl Local](engines/firecrawl-local/README.md#using-it-in-the-stack)
once before sync. Without the local build the docs engine stays off.

`settings` serves the settings and stats site on port 9561 (`FW_SETTINGS_PORT`),
published on 127.0.0.1 only. It has no login yet, so widen it (`FW_SETTINGS_BIND`) only
to the local network, behind a firewall rule for the local subnet, and list the origins
browsers use for it in `FW_SETTINGS_ORIGINS` (for example `http://192.0.2.10:9561`). It
runs as its own uid (`FW_SETTINGS_UID`, default 61561) and reads everything from the
launcher's internal admin API, a unix socket in the `admin` volume that only that uid
may connect to. The admin API has no TCP port.

Logged-in sessions need a 1Password service account token. Pipe it in; it stays in
memory and is gone after a restart:

```
<your secret source> | podman exec -i frankenweb_web_1 fw secrets load
podman exec frankenweb_web_1 fw secrets status --check
```

## The fw command

| Command | What it does |
|---|---|
| `fw engines lock [--local]` | Resolve `engines.toml` (plus `engines.local.toml`) into the aggregate lock and the native locks. |
| `fw engines sync --locked [--activate\|--no-activate]` | Build a generation in the store beside the live one. The first one goes live. Every venv build downloads its wheels fresh (no uv cache), so a sync that builds needs the network: a few hundred MB for the core group. |
| `fw engines use <generation\|previous>` | Flip the live generation. Only the core child restarts; the token stays. |
| `fw engines status`, `verify`, `gc` | Show, check and prune generations. |
| `fw secrets load\|status\|lock` | Token into memory, session state, forget the token. |
| `fw fetch URL [--format markdown json] [--max-chars N] [--server URL]` | One fetch through the core. |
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
`container` and `host`. CI skips them; run them with

```
scripts/host-check.sh --build                       # image: fetch, stats row, token canary
scripts/host-check.sh --host http://<host>:9555     # plus a running deploy
```
