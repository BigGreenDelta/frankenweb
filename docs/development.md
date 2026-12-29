# Development

```
uv sync --locked
uv run ruff check && uv run ruff format --check
uv run ty check
uv run pytest -n auto
```

CI runs the same on every push and pull request, plus a private-name check over
the tree and every commit since main, and the copy detector. Read the
[contributor rules](../AGENTS.md) before a pull request.

## Run it from source

You need Linux x64, [uv](https://docs.astral.sh/uv/) and a clone of this repository, but
no container. The first sync downloads the engines and two
browsers into `~/.local/share/frankenweb`:

```
uv run fw engines sync --locked
uv run fw-launcher --host 127.0.0.1
```

In a second terminal, `uv run fw fetch https://example.com/` reads a page through the
private socket. For MCP clients, load a bearer with `uv run fw secrets load-mcp` as in
[client access](access.md).

Keep `--host 127.0.0.1`: the default binds every interface.

Careful: browsers and document conversion stay off in this mode. The container runs them
as separate users, and from source everything runs as you, so a browser could read the
1Password token while `op` runs. If you load no 1Password token, or accept that risk, start
the launcher with `FW_UNSAFE_SAME_UID_OP=1`.

## Container and host tests

Checks that need a container runtime or a running deploy carry the pytest markers
`container` and `host`. The default test job skips both. On relevant changes,
the [image workflow](../.github/workflows/image.yml) tests the router image and
the [containers workflow](../.github/workflows/containers.yml) tests engine images.
Run the router image checks locally and add `--host` to check a running deployment.

```
scripts/host-check.sh --build                       # image: fetch, stats row, token canary
<client secret source> | scripts/host-check.sh --host https://<host>
```
