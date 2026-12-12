"""The bench runner: worker protocol, report rendering, RESULTS.md update."""

import importlib.util
import json
from pathlib import Path

import pipelines
import pytest
import worker
from score import score_page, summarise

import bench


def fake_convert(html: str, url: str) -> str:
    return f"# {url}\n\n{len(html)} chars"


def broken_convert(html: str, url: str) -> str:
    raise ValueError("no main content")


@pytest.fixture
def fake_pipelines(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {
        "fake": (pipelines.Pipeline("fake", "none", "fake", ("pytest",), "MIT"), fake_convert),
        "broken": (pipelines.Pipeline("broken", "none", "broken", (), "MIT"), broken_convert),
    }
    monkeypatch.setattr(worker, "PIPELINES", table)
    monkeypatch.setattr(bench, "PIPELINES", table)


def test_worker_runs_a_pipeline(fake_pipelines: None) -> None:
    got = worker.run("fake", ("example-domain", "books-product"), repeat=2)
    assert set(got) == {"example-domain", "books-product"}
    res = got["example-domain"]
    assert res["out"].startswith("# https://example.com/")
    assert len(res["seconds"]) == 2 and res["error"] == ""


def test_worker_reports_a_failing_pipeline(fake_pipelines: None) -> None:
    res = worker.run("broken", ("example-domain",), repeat=1)["example-domain"]
    assert res["error"] == "ValueError: no main content"
    assert res["out"] == "" and res["seconds"] == []


def test_registry_is_complete() -> None:
    for name, (p, fn) in pipelines.PIPELINES.items():
        assert p.name == name and p.licence and p.packages
        assert fn is not None or name in ("defuddle", "mozilla-readability+h2m")
    with pytest.raises(KeyError):
        pipelines.run_js_pipeline("nope", [], 1)


def test_versions_reads_installed_and_missing() -> None:
    p = pipelines.Pipeline("x", "m", "c", ("pytest", "no-such-package-here"), "MIT")
    text = bench.versions(p)
    assert text.startswith("pytest ") and "no-such-package-here ?" in text


def test_render_and_write_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fixtures import load_pages

    page = load_pages(("example-domain",))[0]
    p = pipelines.Pipeline("fake", "none", "fake", ("pytest",), "MIT")
    scores = [score_page(page, "This domain is for use in documentation examples.")]
    summary = summarise("fake", scores, {"example-domain": 0.0012})
    rows = [(p, summary, "pytest 1")]
    table = bench.render_table(rows)
    assert "| fake | 1/1 | 1/1 | 1/1 |" in table and "| 1.2 |" in table
    assert "| example-domain | 1/1 · 0/0 |" in bench.render_pages(rows, {"fake": scores})
    assert "pytest 1" in bench.render_versions(rows)

    md = tmp_path / "RESULTS.md"
    md.write_text(f"intro\n{bench.START}\nold\n{bench.END}\noutro\n", encoding="utf-8")
    monkeypatch.setattr(bench, "RESULTS_MD", md)
    bench.write_results_md("new table\n")
    assert (
        md.read_text(encoding="utf-8") == f"intro\n{bench.START}\nnew table\n{bench.END}\noutro\n"
    )
    md.write_text("no markers\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        bench.write_results_md("x")


def test_committed_results_match_the_registry() -> None:
    data = json.loads((bench.HERE / "results.json").read_text(encoding="utf-8"))
    assert set(data["pipelines"]) == set(pipelines.PIPELINES)
    # The committed scores come from the current scorer, expectations and corpus.
    assert data["scorer_sha256"] == bench.scorer_digest(), "re-run bench.py --write"
    text = bench.RESULTS_MD.read_text(encoding="utf-8")
    for name in pipelines.PIPELINES:
        assert f"| {name} |" in text


@pytest.mark.skipif(
    importlib.util.find_spec("trafilatura") is None,
    reason="candidate libraries live in bench/convert's own environment",
)
def test_trafilatura_pipeline_smoke() -> None:
    got = worker.run("trafilatura", ("books-product",), repeat=1)["books-product"]
    assert "A Light in the Attic" in got["out"]


@pytest.mark.skipif(
    importlib.util.find_spec("markdownify") is None,
    reason="candidate libraries live in bench/convert's own environment",
)
def test_markdownify_drops_script_and_style_text() -> None:
    html = (
        "<style>.x{color:red}</style><script>var y=1;</script><noscript>no js</noscript><p>kept</p>"
    )
    md = pipelines.mdify(html)
    assert "kept" in md
    assert "color" not in md and "var y" not in md and "no js" not in md
