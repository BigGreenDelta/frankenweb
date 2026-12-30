# The `fw` command

In the stack, run it inside the container: `podman compose exec -T web fw ...`
from the folder with `compose.yaml`.

| Command | What it does |
|---|---|
| `fw engines lock [--local]` | Resolve `engines.toml` (plus `engines.local.toml`) into the aggregate lock and the native locks. |
| `fw engines sync --locked [--activate\|--no-activate]` | Build a generation in the store beside the live one. The first one goes live. Every venv build downloads its wheels fresh (no uv cache), so a sync that builds needs the network: a few hundred MB for the core group. |
| `fw engines use <generation\|previous>` | Flip the live generation. Its files are checked first, then only the core child restarts; the token stays. With no launcher running it only sets the pointer, and the launcher checks the files before it starts the core. |
| `fw engines status`, `verify`, `gc` | Show, check and prune generations. |
| `fw secrets load\|status\|lock` | Token into memory, session state, forget the token. |
| `fw secrets load-mcp` | Supply the web client bearer on stdin. |
| `fw mcp-check --server URL [--generation ID] [--search]` | Pipe the bearer on stdin. Verify missing and wrong bearer rejection, health, initialization, tool discovery and generation within 25 seconds. Add `--search` for a fresh free SearXNG result with no retries or page reads. Prints only the generation on success. |
| `fw fetch URL [--format markdown json] [--max-chars N] [--server URL]` | One fetch through the private socket or, with `--server`, HTTPS or numeric loopback HTTP with bearer on stdin. |
| `fw stats [--days N] [--recent N]` | Usage statistics: one row per call, domain only. Rows older than `FW_STATS_RETENTION_DAYS` (default 180) are pruned. |

A generation is one built set of the core and its engines. The current one serves
requests, and the previous one stays in the store to go back to.
