# frankenweb

Own web reading router for agents: a small core that borrows pinned engines from any source.

## Development

```
uv sync --locked
uv run ruff check && uv run ruff format --check
uv run ty check
uv run pytest -n auto
```

CI runs the same on every push and pull request, plus a private-name check over
the tree and every commit since main, and the copy detector once
`tools/provenance/copycheck` exists.
