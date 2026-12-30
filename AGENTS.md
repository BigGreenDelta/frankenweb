# AGENTS.md

Rules for anyone, human or agent, who changes this repo.

## Ground rules

The router gives the page as it is. It does not decide what matters to the
reader or hide text based on a guess about its meaning. It reports a problem
only when it is a fact, such as a timeout, a server error or text cut at the
limit. It never reports a guess that something may be missing.
Add a check, status or warning only when the owner asked for it. Reviewers
must reject a pull request that adds any others.

- Read [Product](docs/PRODUCT.md) before deciding what belongs in the router.
- Read [Design](docs/DESIGN.md) before changing tools, engines, routing, output or settings.
- Read [Security](docs/SECURITY.md) before changing access, sessions, storage, spending or deployment.

Keep the MIT licence and single copyright line. It ships as a Compose stack.
Keep plain `uv run` working for development.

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
  the pytest marker `container` or `host`. The default test job skips both.
  The image and containers workflows run selected container tests.
  Use `scripts/host-check.sh --build` for the router image and add `--host URL`
  with the bearer on stdin to check a running deployment.
- Commit after every task, not only at the end.

## Branches and pull requests

- `main` is protected. Changes land only through pull requests, squash merged.
- Required checks: `lint`, `types`, `tests`, `private-name check` and
  `copy detector`. The branch must be up to date with `main`.

## Changelog and versions

A merge can publish a release: see [Releasing](docs/releasing.md).

- A change that people who run the image would notice adds a line to `CHANGELOG.md`, in
  plain words, with a link to its PR. Docs, tests, CI and refactoring do not.
- The top version has no release yet: add the line there. It has one: add a new version
  above it and set the same number in `src/frankenweb/__init__.py`. The last number goes
  up for fixes, the middle one for something new.
- Never add to a released version, and never create tags, releases or packages by hand.
- The image is public. Nothing goes into it that may not be passed on.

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
