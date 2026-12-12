# Provenance tools

Two small uv scripts that keep the clean rewrite clean (plan section 10.2).

## provenance.py: which fork lines are his

Walks the old searxNcrawl fork with `git blame -w -C -C -C` and sorts every line:

- **his**: written by a commit in `upstream main..fork` (his fork commits)
- **upstream**: written by any other commit, including lines pasted into fork-added files

```sh
uv run tools/provenance/provenance.py --fork ../searxNcrawl
```

- `--upstream` takes the upstream URL (default: DasDigitaleMomentum/searxNcrawl on GitHub)
  or a local clone of it. Its `main` branch sets the fork point.
- `--ref` picks the fork ref (default `main`). Rerun with the branch or the new `main`
  after a fork branch merges.
- The fork checkout is only read. The script fetches the fork and upstream into a bare
  repo under `~/.cache/frankenweb/provenance` (`--work-dir`), so the checkout's branch,
  remotes and refs never change.
- The blame runs on all cores (`--jobs`, default `nproc`).

Outputs, in `docs/provenance/`:

- `provenance.json`: per file the counts, the verdict, his line blocks with the commit
  that wrote each one, the upstream line ranges and the files they were copied from.
  Also the MCP tool description text per tool, and the list of his commits.
- `PROVENANCE.md`: the same as tables, one row per file.

Neither output holds line text, author names or local paths: only paths, line numbers and
commit ids. The script asserts that his + upstream lines add up per file and in total.

Verdicts:

- **move**: every substantive line is his; port the file as is.
- **rewrite**: port only his lines; rewrite the rest from a behaviour description.
- **skip**: nothing of his (all upstream), or a generated file (lockfiles, licence,
  changelog; see `OVERRIDES` in the script).

The committed report covers fork `origin/main` at `4f17c91`, which includes the Amazon
variant prices (#19) and the Firecrawl Local tier (#20). Rerun with `--ref` when the fork
gains more commits; S2 ports from the commit named in the report.

## copycheck: no upstream runs in frankenweb

```sh
tools/provenance/copycheck                    # upstream pins from copycheck.toml
tools/provenance/copycheck --upstream DIR     # a local upstream tree
```

- Flags every run of `min_lines` (default 6) or more consecutive substantive lines that
  also appears in an upstream file. Exit 0 green, 1 red, 2 usage or fetch error.
- Whitespace is collapsed, so re-indented copies still match. Blank, punctuation-only,
  very short and plain import lines are left out of the windows.
- Licence texts, lockfiles and images are excluded (`copycheck.toml`).
- Upstream sources: full commit ids in `copycheck.toml`, fetched once into
  `~/.cache/frankenweb/copycheck`. Add a pin when the `searxncrawl` engine pin moves.
- The plan names jscpd for this guard. This stdlib script does the same line-window match
  without a Node toolchain in the Python CI.

Tests: `tests/provenance/`. They build synthetic repos in a temp dir and run offline. Two
tests check the real upstream and run only when `COPYCHECK_UPSTREAM` names one or more
upstream source directories (`:` separated).
