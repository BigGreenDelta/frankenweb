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

Neither output holds line text, author names or local paths: only paths, line numbers,
commit ids, and the date and subject of each of his commits (the fork is public). The
script asserts that his + upstream lines add up per file and in total.

Verdicts:

- **move**: every substantive line is his; port the file as is.
- **rewrite**: port only his lines; rewrite the rest from a behaviour description.
- **skip**: nothing of his (all upstream), or a generated file (lockfiles, licence,
  changelog; see `OVERRIDES` in the script).

The committed report covers fork `origin/main` at `4f17c91`, which includes the Amazon
variant prices (#19) and the Firecrawl Local tier (#20). Rerun with `--ref` when the fork
gains more commits; S2 ports from the commit named in the report.

Known limit: blame credits a line to the last commit that changed it, so a fork commit
that only swaps quote style, or restores deleted upstream lines, makes those lines look like
his. copycheck catches both once such lines reach frankenweb.

## copycheck: no upstream copies in frankenweb

```sh
tools/provenance/copycheck                    # upstream pins from copycheck.toml
tools/provenance/copycheck --upstream DIR     # a local upstream tree
```

Exit 0 green, 1 red, 2 usage or fetch error. Two detectors:

- **Lines**, every text file: a run of `min_lines` (default 6) consecutive substantive
  lines that also appears in an upstream file. All whitespace is removed and `'` becomes
  `"` before comparing. Blank, punctuation-only, very short, import and comment-only
  lines are left out of the windows.
- **Tokens**, Python files: a run of `min_tokens` (default 50) normalised tokens.
  Comments, docstrings, line breaks, indentation and magic trailing commas are dropped,
  string literals lose their quote style and prefixes, and every identifier except
  builtins becomes one placeholder. So quote swaps, interleaved comments, renames and
  reformatting do not hide a copy.

Measured on the fork: his own lines (every move and rewrite file, upstream lines blanked)
give no token match from 30 tokens up, so 50 keeps a margin. Copies of upstream
`crawler/builder.py` with quotes swapped, a comment every 5th line, an identifier renamed,
`ruff format` at line length 60 with single quotes, Latin-1 or UTF-16 encoding, or a
`.lock` name are all red.

- Text that is not UTF-8 is read as UTF-16 or Latin-1, not skipped.
- `exclude` in `copycheck.toml` (licence texts, lockfiles, images) applies to the upstream
  index only, so a target file cannot hide behind one of those names. `target_exclude`
  is for a proven false positive and stays empty.
- Upstream sources: full commit ids in `copycheck.toml`, fetched once into
  `~/.cache/frankenweb/copycheck`. Add a pin when the `searxncrawl` engine pin moves.
- The plan names jscpd for this guard. This stdlib script does the same window match,
  token based for Python, without a Node toolchain in the Python CI.

Tests: `tests/provenance/`. They build synthetic repos in a temp dir and run offline. Two
tests check the real upstream and run only when `COPYCHECK_UPSTREAM` names one or more
upstream source directories (`:` separated).
