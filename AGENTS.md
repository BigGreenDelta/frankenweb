# AGENTS.md

Rules for anyone, human or agent, who changes this repo.

## What frankenweb is

frankenweb is a web reading router for agents. It serves an MCP server named `web`
with tools such as `crawl`, `crawl_site` and `search`. A small Python core owns the
behaviour: the escalation chain and page judge, site routes, sessions, the spending
guard, the result envelope, the cache, usage statistics and the settings site. Every
fetcher, browser, parser and searcher is a pinned engine that plugs in through a
small typed interface. The core never imports an engine library directly.

The design decisions behind it, in short:

- MIT licence, one copyright line. Defaults are tuned for the maintainer's own setup.
- It ships as a docker-compose stack. A plain `uv run` stays possible for development.
- Engines are declared in `engines.toml` and pinned in `engines.lock`. Each engine
  kind keeps its native lock (uv.lock, mise.lock and so on); the aggregate lock ties
  them together with hashes.
- A generation is the lock in use plus the core wheel. Engines sync into a
  content-addressed store before the router starts. A flip to another generation
  restarts the core child only, and rollback is one command.
- Python engines that resolve together run in-process. An engine with clashing
  dependencies gets its own venv and runs as a supervised subprocess. Binaries run
  as supervised loopback servers.
- Every call is recorded in a local usage statistics database.

## Python and tooling

- Python 3.14. Use modern syntax: PEP 695 type parameters, lazy annotations (no
  `from __future__ import annotations`), and type hints everywhere.
- uv only: `uv sync --locked`, `uv run ...`. No bare `python` or `pip`.
- Before every push, all of these must pass:

  ```
  uv run ruff check
  uv run ruff format --check
  uv run ty check
  uv run pytest -n auto
  ```

- Tests come with every change. Checks that need a container or the real host carry
  the pytest marker `container` or `host`; hosted CI skips them.
  `scripts/host-check.sh [--build] [--host URL]` runs them on a machine with podman
  or docker.
- Commit after every task, not only at the end.

## Branches and pull requests

- `main` is protected. Changes land only through pull requests, squash merged.
- Required checks: `lint`, `types`, `tests`, `private-name check` and
  `copy detector`. The branch must be up to date with `main`.

## Clean rewrite

frankenweb is a clean rewrite. Code from DasDigitaleMomentum/searxNcrawl is not
copied into this repo; it is used only as a pinned engine (searxncrawl in
engines.toml). Lines written by the maintainer in the BigGreenDelta/searxNcrawl
fork may be reused, as listed in docs/provenance/provenance.json.
tools/provenance/copycheck enforces this in CI.

## Private names

The CI private-name check (`scripts/check_private_names.py`) must pass. Never add
the names of private projects anywhere: code, tests, fixtures, docs, commit messages
or branch names. Use neutral names such as `MyGame` instead. Host details (addresses,
host names, deploy steps) do not belong in this repo either.

## Engines

To add an engine:

1. Add an `[engines.<id>]` table to `engines.toml` with its `kind`, entry point,
   capabilities and cost.
2. Pin it to one exact release: an exact version for a package (the native lock
   adds its hash), a full 40-character commit SHA for a git source, or a
   `sha256:` digest for an image. Never a branch, a tag that can move, or `latest`.
3. Record its SPDX `licence`. AGPL and GPL engines (LGPL excepted) never run
   in-process: no import, no linking, no vendored copy. They run only as a separate
   process or service (server, service or remote mode). A pypi group is one venv, so
   a copyleft pypi engine shares its group only with server or service engines;
   otherwise it gets a group of its own.
4. Set its update rule: `strict` (never moves without the maintainer), `patch` or
   `minor` (may go live when the corpus is green).
5. Lock it with `uv run fw engines lock` and commit `engines.lock` with the native
   locks. `tests/test_repo_lock.py` fails when the lock and the config drift apart.

`engines.local.toml` and `engines.local.lock` hold one user's overrides. They merge
in memory only, are gitignored, and never go into this repo.

## Output contract

- Every engine result becomes one result envelope with one schema.
- Every reading tool takes a required `format`: `markdown`, `json`, or both as a
  list when the caller explicitly asks. There is no default.
- No `outputSchema` and no `structuredContent` on the tools. The envelope's JSON
  Schema is published as an MCP resource.
- `max_chars`, `sections` and `cursor` pagination cut the answer down. A small first
  page also works as a cheap shallow look at a site.
- Rendering happens after the cache: another format, another page or other fields
  read the cached envelope without a refetch. `fresh=true` bypasses the cache.

## Secrets and statistics

- Secrets never touch disk. They live in memory only and travel through stdin, a
  pipe or a memfd, never argv, environment files, compose files, logs or the cache.
- Every call writes one row to the usage statistics: domain only, never full URLs,
  page content, queries or cookies.
