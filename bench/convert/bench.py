"""Converter bake-off: every candidate pipeline over the offline corpus pages.

    uv run --project bench/convert bench/convert/bench.py           # print the tables
    uv run --project bench/convert bench/convert/bench.py --write   # and update RESULTS.md
    uv run --project bench/convert bench/convert/bench.py --only trafilatura defuddle

No network. Pipelines run one after another, each in its own worker process,
so timings do not compete for the CPU. The Markdown each pipeline produced
goes to bench/convert/out/<pipeline>/<page>.md (gitignored) for reading.
"""

import argparse
import hashlib
import json
import math
import re
import statistics
import subprocess
import sys
from dataclasses import asdict
from importlib import metadata
from pathlib import Path

from fixtures import load_pages
from pipelines import PIPELINES, PageResult, Pipeline
from score import PageScore, Summary, score_page, summarise

HERE = Path(__file__).resolve().parent
RESULTS_MD = HERE / "RESULTS.md"
RESULTS_JSON = HERE / "results.json"
OUT_DIR = HERE / "out"
NPM_LOCK = HERE / "js" / "package-lock.json"
START, END = "<!-- bench:table:start -->", "<!-- bench:table:end -->"
# The digest covers scoring and fixture-loading code plus the expectations.
# It excludes fixture bodies, conversion pipelines and installed packages.
SCORER_FILES = (
    HERE / "score.py",
    HERE / "fixtures.py",
    HERE / "expect.toml",
    HERE.parents[1] / "corpus" / "corpus.toml",
)


def scorer_digest() -> str:
    h = hashlib.sha256()
    for path in SCORER_FILES:
        h.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def versions(p: Pipeline) -> str:
    npm: dict = {}
    if NPM_LOCK.exists():
        npm = json.loads(NPM_LOCK.read_text(encoding="utf-8")).get("packages", {})
    out = []
    for pkg in p.packages:
        try:
            out.append(f"{pkg} {metadata.version(pkg)}")
        except metadata.PackageNotFoundError:
            entry = npm.get(f"node_modules/{pkg}")
            out.append(f"{pkg} {entry['version']}" if entry else f"{pkg} ?")
    return ", ".join(out)


def run_worker(name: str, repeat: int) -> dict[str, PageResult]:
    proc = subprocess.run(
        [sys.executable, str(HERE / "worker.py"), name, "--repeat", str(repeat)],
        capture_output=True,
        text=True,
        check=False,
        timeout=3600,
        cwd=HERE,
    )
    if proc.returncode != 0:
        msg = proc.stderr.strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
        raise RuntimeError(msg[0][:300])
    return json.loads(proc.stdout)


def fmt_ms(v: float) -> str:
    if math.isnan(v):
        return "-"
    return f"{v:.0f}" if v >= 10 else f"{v:.1f}"


def frac(pair: tuple[int, int]) -> str:
    return f"{pair[0]}/{pair[1]}"


def render_table(rows: list[tuple[Pipeline, Summary, str]]) -> str:
    head = (
        "| Pipeline | Corpus assertions | Body only | Pages green | Tables | Lists | Code "
        "| Links kept | No boilerplate | B2 | ms/page | Amazon ok | Amazon ms/page | Licence |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n"
    )
    lines = []
    for p, s, _ in rows:
        b2 = s.groups["b2"]
        lines.append(
            f"| {p.name} | {s.corpus_passed}/{s.corpus_total} "
            f"| {s.corpus_strict}/{s.corpus_total} | {s.pages_ok}/{s.pages} "
            f"| {frac(s.groups['tables'])} | {frac(s.groups['lists'])} | {frac(s.groups['code'])} "
            f"| {s.links_kept:.0%} | {frac(s.groups['boilerplate'])} "
            f"| {'pass' if b2[0] == b2[1] and b2[1] else 'fail'} "
            f"| {fmt_ms(s.ms_page)} | {s.stress_ok}/{s.stress_pages} | {fmt_ms(s.ms_stress)} "
            f"| {p.licence} |"
        )
    return head + "\n".join(lines) + "\n"


def render_pages(
    rows: list[tuple[Pipeline, Summary, str]], scores: dict[str, list[PageScore]]
) -> str:
    """Per page: corpus assertions passed, then bench checks passed, per pipeline."""
    names = [p.name for p, _, _ in rows]
    page_ids = [s.id for s in scores[names[0]] if not s.stress]
    out = "| Page | " + " | ".join(names) + " |\n|---|" + "---|" * len(names) + "\n"
    for pid in page_ids:
        cells = []
        for n in names:
            ps = next(s for s in scores[n] if s.id == pid)
            corpus = ps.group("corpus")
            bench = [c for c in ps.checks if c.group != "corpus"]
            cells.append(
                f"{sum(c.passed for c in corpus)}/{len(corpus)} · "
                f"{sum(c.passed for c in bench)}/{len(bench)}"
            )
        out += f"| {pid} | " + " | ".join(cells) + " |\n"
    return out


def render_versions(rows: list[tuple[Pipeline, Summary, str]]) -> str:
    out = "| Pipeline | Main content | Converter | Versions | Note |\n|---|---|---|---|---|\n"
    for p, _, ver in rows:
        out += f"| {p.name} | {p.main} | {p.converter} | {ver} | {p.note} |\n"
    return out


def write_results_md(block: str) -> None:
    text = RESULTS_MD.read_text(encoding="utf-8")
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
    if not pattern.search(text):
        raise SystemExit(f"{RESULTS_MD} has no {START} ... {END} block")
    RESULTS_MD.write_text(pattern.sub(lambda _: f"{START}\n{block}{END}", text), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", nargs="*", choices=sorted(PIPELINES), help="run these pipelines only")
    ap.add_argument("--repeat", type=int, default=5, help="timed runs per page (default 5)")
    ap.add_argument("--write", action="store_true", help="update RESULTS.md and results.json")
    args = ap.parse_args(argv)

    pages = {p.id: p for p in load_pages()}
    names = args.only or list(PIPELINES)
    rows: list[tuple[Pipeline, Summary, str]] = []
    scores: dict[str, list[PageScore]] = {}
    details: dict[str, dict] = {}
    for name in names:
        p, _ = PIPELINES[name]
        print(f"running {name} ...", file=sys.stderr, flush=True)
        try:
            got = run_worker(name, args.repeat)
        except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            failed: PageResult = {"out": "", "seconds": [], "error": f"worker: {exc}"}
            got = dict.fromkeys(pages, failed)
        folder = OUT_DIR / re.sub(r"[^\w.+-]+", "_", name)
        folder.mkdir(parents=True, exist_ok=True)
        page_scores = []
        timings: dict[str, float] = {}
        for pid, page in pages.items():
            missing: PageResult = {"out": "", "seconds": [], "error": "no result"}
            res = got.get(pid, missing)
            (folder / f"{pid}.md").write_text(res["out"], encoding="utf-8")
            page_scores.append(score_page(page, res["out"], res.get("error", "")))
            if res["seconds"]:
                timings[pid] = statistics.median(res["seconds"])
        summary = summarise(name, page_scores, timings)
        rows.append((p, summary, versions(p)))
        scores[name] = page_scores
        details[name] = {
            "summary": asdict(summary),
            "versions": versions(p),
            "pages": [{**asdict(s), "seconds": timings.get(s.id)} for s in page_scores],
        }

    block = (
        render_table(rows)
        + "\nPer page, corpus assertions passed · bench checks passed:\n\n"
        + render_pages(rows, scores)
        + "\nVersions:\n\n"
        + render_versions(rows)
    )
    print(block)
    if args.write:
        write_results_md(block)
        meta = {
            "python": sys.version.split()[0],
            "repeat": args.repeat,
            "scorer_sha256": scorer_digest(),
            "pipelines": details,
        }
        RESULTS_JSON.write_text(json.dumps(meta, indent=1, default=str) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
