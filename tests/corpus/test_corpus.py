"""The regression corpus: schema, fixtures and the dry checker (offline)."""

import copy
import gzip
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
CORPUS_DIR = ROOT / "corpus"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


check = _load("corpus_check", CORPUS_DIR / "check.py")
record = _load("corpus_record", CORPUS_DIR / "record.py")


@pytest.fixture(scope="module")
def corpus() -> dict[str, Any]:
    return check.load_toml()


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
    return check.load_schema()


def _case(corpus: dict[str, Any], case_id: str) -> dict[str, Any]:
    return next(c for c in corpus["case"] if c["id"] == case_id)


def _problems(reports: list[Any], case_id: str) -> list[str]:
    return next(r.problems for r in reports if r.id == case_id)


# --- the corpus as committed ---------------------------------------------


def test_corpus_passes_the_dry_check() -> None:
    reports, general = check.check()
    assert general == []
    failing = {r.id: r.problems for r in reports if r.state == "fail"}
    assert failing == {}


def test_corpus_size_and_kinds(corpus: dict[str, Any]) -> None:
    cases = corpus["case"]
    assert 30 <= len(cases) <= 50
    kinds = {c["kind"] for c in cases}
    for kind in (
        "plain-article",
        "script-shell",
        "amazon-product",
        "aliexpress-product",
        "reddit-thread",
        "mediawiki",
        "pmc",
        "pdf",
        "docx",
        "arxiv-pdf",
        "login-only",
        "bot-block",
        "large-page",
    ):
        assert kind in kinds, kind


def test_every_case_is_ready_or_live_only() -> None:
    reports, _ = check.check()
    assert {r.state for r in reports} <= {"ready", "live-only"}
    live = {r.id for r in reports if r.state == "live-only"}
    assert all((CORPUS_DIR / "fixtures" / i).exists() is False for i in live)


def test_plan_cases_are_present(corpus: dict[str, Any]) -> None:
    urls = {c["url"] for c in corpus["case"]}
    for url in (
        "https://www.amazon.co.uk/dp/B0GC4RH7HT",
        "https://www.amazon.co.uk/dp/B06XW46R2R",
        "https://www.amazon.co.uk/dp/B09B8X9RGM",
        "https://arxiv.org/pdf/1706.03762",
        "https://en.wikipedia.org/wiki/Web_scraping?action=raw",
        "https://docs.python.org/3/library/asyncio-task.html",
        "https://quotes.toscrape.com/js/",
        "https://news.ycombinator.com/",
        "https://device.report/manual/15704063",
    ):
        assert url in urls, url


def test_every_case_must_stay_free(corpus: dict[str, Any]) -> None:
    assert corpus["run"]["free_steps_only"] is True
    for case in corpus["case"]:
        assert case["expect"]["cost"] == "free"
        assert "paid" not in case["expect"].get("winners", [])


def test_aliexpress_cases_never_carry_a_fixture(corpus: dict[str, Any]) -> None:
    ali = [c for c in corpus["case"] if c["kind"] == "aliexpress-product"]
    assert ali
    for case in ali:
        assert case.get("live_only") is True
        assert "fixture" not in case
        assert not (CORPUS_DIR / "fixtures" / case["id"]).exists()


def test_amazon_variant_assertions(corpus: dict[str, Any]) -> None:
    one = _case(corpus, "amazon-variants-1d")["expect"]["blocks"]
    two = _case(corpus, "amazon-variants-2d")["expect"]["blocks"]
    v1 = next(b for b in one if b["type"] == "variants")
    v2 = next(b for b in two if b["type"] == "variants")
    assert (v1["min_rows"], v1["max_rows"], v1["priced"]) == (2, 2, True)
    assert v2["min_rows"] >= 30 and v2["priced"] is True


# --- fixture hygiene --------------------------------------------------------


def _manifests() -> list[tuple[Path, dict[str, Any]]]:
    out = []
    for path in sorted((CORPUS_DIR / "fixtures").glob("*/manifest.json")):
        out.append((path.parent, json.loads(path.read_text())))
    return out


def test_fixtures_keep_only_allowlisted_headers() -> None:
    for _, manifest in _manifests():
        for ex in manifest["exchanges"]:
            assert set(ex["headers"]) <= set(record.KEEP_HEADERS), manifest["id"]
            assert "set-cookie" not in ex["headers"]


def _bodies() -> list[tuple[str, str, str]]:
    """(case id, body file, text) for every text body of every fixture."""
    out = []
    for folder, manifest in _manifests():
        for ex in manifest["exchanges"]:
            text = record.decode_text(check.body_bytes(folder, ex))
            if text is not None:
                out.append((manifest["id"], ex["body"], text))
    return out


def test_amazon_fixtures_hold_no_delivery_area() -> None:
    amazon = [b for b in _bodies() if b[0] in ("amazon-variants-1d", "amazon-variants-2d")]
    amazon += [b for b in _bodies() if b[0] == "amazon-frame-only"]
    assert len(amazon) >= 9
    for case_id, name, text in amazon:
        assert record.glow_leftovers(text) == [], (case_id, name)
        for pattern in record._ZIP_VALUES:
            assert all(m.group(1) == "" for m in pattern.finditer(text)), (case_id, name)
        for line in text.split("Delivering to ")[1:]:
            assert line.startswith("United Kingdom"), (case_id, name)


def test_no_fixture_holds_a_session_id_or_token() -> None:
    bodies = _bodies()
    assert len(bodies) > 30
    for case_id, name, text in bodies:
        assert record.token_leftovers(text) == [], (case_id, name)


def test_amazon_fixtures_were_token_scrubbed() -> None:
    for case_id in ("amazon-variants-1d", "amazon-variants-2d", "amazon-frame-only"):
        manifest = json.loads((CORPUS_DIR / "fixtures" / case_id / "manifest.json").read_text())
        page = manifest["exchanges"][0]
        assert "session-tokens" in page["scrubbed"], case_id
        text = check.body_bytes(CORPUS_DIR / "fixtures" / case_id, page).decode()
        assert record.SID_MARK in text


def test_zip_check_sees_a_second_zipcode() -> None:
    text = '{"zipCode":""} {"zipCode":"SW1A"}'
    assert record.glow_leftovers(text)
    assert record.glow_leftovers("zipCode&quot;:&quot;SW1A&quot;")


def test_no_compiled_python_is_tracked() -> None:
    import subprocess

    files = subprocess.run(
        ["git", "ls-files"], capture_output=True, text=True, check=True, cwd=ROOT
    ).stdout.split()
    assert not [f for f in files if f.endswith((".pyc", ".pyo")) or "__pycache__" in f]


def test_slot_exchanges_are_labelled() -> None:
    folder = CORPUS_DIR / "fixtures" / "amazon-variants-2d"
    manifest = json.loads((folder / "manifest.json").read_text())
    slots = [e for e in manifest["exchanges"] if e.get("role") == "amazon-twister-slots"]
    assert len(slots) >= 4
    assert all("twisterDimensionSlotsDefault" in e["url"] for e in slots)


# --- the schema rejects bad cases ------------------------------------------


def test_schema_rejects_unknown_status(corpus: dict[str, Any], schema: dict[str, Any]) -> None:
    bad = copy.deepcopy(corpus)
    bad["case"][0]["expect"]["status"] = ["fine"]
    assert check.schema_errors(bad, schema)


def test_schema_rejects_paid_cost(corpus: dict[str, Any], schema: dict[str, Any]) -> None:
    bad = copy.deepcopy(corpus)
    bad["case"][0]["expect"]["cost"] = "paid"
    assert check.schema_errors(bad, schema)


def test_schema_live_only_needs_reason_and_no_fixture(
    corpus: dict[str, Any], schema: dict[str, Any]
) -> None:
    bad = copy.deepcopy(corpus)
    bad["case"][0]["live_only"] = True
    errors = check.schema_errors(bad, schema)
    assert errors  # no reason, and it still has a fixture
    bad["case"][0]["live_only_reason"] = "a reason long enough"
    del bad["case"][0]["fixture"]
    assert check.schema_errors(bad, schema) == []


def test_schema_needs_a_fixture_when_not_live_only(
    corpus: dict[str, Any], schema: dict[str, Any]
) -> None:
    bad = copy.deepcopy(corpus)
    del bad["case"][0]["fixture"]
    assert check.schema_errors(bad, schema)


def test_schema_rejects_unknown_field(corpus: dict[str, Any], schema: dict[str, Any]) -> None:
    bad = copy.deepcopy(corpus)
    bad["case"][0]["expect"]["must_contian"] = ["typo"]
    assert check.schema_errors(bad, schema)


# --- the checker catches broken fixtures and assertions --------------------


def _copy_fixtures(tmp_path: Path, *ids: str) -> Path:
    root = tmp_path / "fixtures"
    for case_id in ids:
        shutil.copytree(CORPUS_DIR / "fixtures" / case_id, root / case_id)
    return root


def _only(corpus: dict[str, Any], *ids: str) -> dict[str, Any]:
    small = copy.deepcopy(corpus)
    small["case"] = [c for c in small["case"] if c["id"] in ids]
    for c in small["case"]:
        c["smoke"] = True
    return small


def test_checker_catches_a_must_contain_typo(corpus: dict[str, Any], tmp_path: Path) -> None:
    small = _only(corpus, "example-domain", "quotes-static", "wikipedia-raw")
    _case(small, "example-domain")["expect"]["must_contain"] = ["Exampel Domain"]
    root = _copy_fixtures(tmp_path, "example-domain", "quotes-static", "wikipedia-raw")
    reports, general = check.check(small, root=root)
    assert general == []
    assert any("Exampel Domain" in p for p in _problems(reports, "example-domain"))


def test_checker_ignores_title_text(corpus: dict[str, Any], tmp_path: Path) -> None:
    ids = ("example-domain", "quotes-static", "wikipedia-raw")
    small = _only(corpus, *ids)
    # The recorded page names itself only in <title>; the body never has it.
    _case(small, "example-domain")["expect"]["must_contain"] = ["Example Domain"]
    root = _copy_fixtures(tmp_path, *ids)
    reports, _ = check.check(small, root=root)
    assert any("Example Domain" in p for p in _problems(reports, "example-domain"))
    reports, _ = check.check(_only(corpus, *ids), root=root)
    assert _problems(reports, "example-domain") == []


def test_checker_catches_a_changed_body(corpus: dict[str, Any], tmp_path: Path) -> None:
    ids = ("example-domain", "quotes-static", "wikipedia-raw")
    root = _copy_fixtures(tmp_path, *ids)
    body = root / "example-domain" / "00.html"
    body.write_bytes(body.read_bytes() + b"<!-- edited -->")
    reports, _ = check.check(_only(corpus, *ids), root=root)
    assert any("sha256" in p for p in _problems(reports, "example-domain"))


def test_checker_catches_a_corrupt_gzip(corpus: dict[str, Any], tmp_path: Path) -> None:
    ids = ("hn-front", "rfc9110-text", "example-domain")
    root = _copy_fixtures(tmp_path, *ids)
    gz = next((root / "rfc9110-text").glob("*.gz"))
    gz.write_bytes(gzip.compress(b"short", mtime=0))
    reports, _ = check.check(_only(corpus, *ids), root=root)
    assert _problems(reports, "rfc9110-text")


def test_checker_reports_a_missing_fixture(corpus: dict[str, Any], tmp_path: Path) -> None:
    ids = ("example-domain", "quotes-static", "wikipedia-raw")
    root = _copy_fixtures(tmp_path, "example-domain", "quotes-static")
    reports, _ = check.check(_only(corpus, *ids), root=root)
    assert any("no fixture" in p for p in _problems(reports, "wikipedia-raw"))


def test_checker_reports_an_orphan_folder(corpus: dict[str, Any], tmp_path: Path) -> None:
    ids = ("example-domain", "quotes-static", "wikipedia-raw")
    root = _copy_fixtures(tmp_path, *ids, "hn-front")
    _, general = check.check(_only(corpus, *ids), root=root)
    assert any("hn-front" in p for p in general)


def test_checker_reports_an_unlisted_file(corpus: dict[str, Any], tmp_path: Path) -> None:
    ids = ("example-domain", "quotes-static", "wikipedia-raw")
    root = _copy_fixtures(tmp_path, *ids)
    (root / "quotes-static" / "stray.html").write_text("x")
    reports, _ = check.check(_only(corpus, *ids), root=root)
    assert any("stray.html" in p for p in _problems(reports, "quotes-static"))


def test_checker_needs_smoke_cases(corpus: dict[str, Any], tmp_path: Path) -> None:
    small = _only(corpus, "example-domain")
    root = _copy_fixtures(tmp_path, "example-domain")
    _, general = check.check(small, root=root)
    assert any("smoke" in p for p in general)


def test_checker_reads_docx_text() -> None:
    body = (CORPUS_DIR / "fixtures" / "govuk-docx" / "00.docx").read_bytes()
    text = check.visible_text(body, check.DOCX)
    assert text is not None and "Identify the hazards" in text
    assert check.visible_text(b"%PDF-1.4", "application/pdf") is None


def test_main_prints_one_line_per_case(capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main([]) == 0
    out = capsys.readouterr().out.splitlines()
    corpus = check.load_toml()
    assert len([line for line in out if line.split()[0] in ("ready", "live-only")]) == len(
        corpus["case"]
    )
    assert out[-1].endswith("0 failing, 0 corpus problem(s)")


def test_main_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main(["--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert {c["state"] for c in data["cases"]} == {"ready", "live-only"}


# --- the recorder's scrubber -----------------------------------------------


def test_amazon_scrubber_blanks_the_delivery_area() -> None:
    page = (
        '<span id="glow-ingress-line2" class="nav-line-2">Testtown ZZ9</span>'
        '<div id="contextualIngressPtLabel_deliveryShortLine">'
        "Delivering to Testtown ZZ9 \N{EN DASH} Update location</div>"
        '<script>{"zipCode":"ZZ9","countryCode":"GB"}</script>'
        "zipCode&quot;:&quot;ZZ9&quot;"
    )
    out = record._amazon_glow(page)
    assert "Testtown" not in out and "ZZ9" not in out
    assert "Delivering to United Kingdom" in out
    assert '"zipCode":""' in out


# --- one negative test per checker rule, through check() --------------------

BASE = ("example-domain", "quotes-static", "wikipedia-raw")


def _setup(corpus: dict[str, Any], tmp_path: Path, *extra: str) -> tuple[dict[str, Any], Path]:
    ids = BASE + extra
    live = {c["id"] for c in corpus["case"] if c.get("live_only")}
    return _only(corpus, *ids), _copy_fixtures(tmp_path, *[i for i in ids if i not in live])


def _edit_manifest(root: Path, case_id: str, edit: Any) -> None:
    path = root / case_id / "manifest.json"
    manifest = json.loads(path.read_text())
    edit(manifest)
    path.write_text(json.dumps(manifest))


def _run(small: dict[str, Any], root: Path, case_id: str) -> tuple[list[str], list[str]]:
    reports, general = check.check(small, root=root)
    return _problems(reports, case_id), general


def test_rule_corpus_schema(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    small["case"][0]["kind"] = "no-such-kind"
    reports, general = check.check(small, root=root)
    assert reports == [] and general


def test_rule_manifest_schema(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    _edit_manifest(root, "quotes-static", lambda m: m["exchanges"][0].pop("sha256"))
    problems, _ = _run(small, root, "quotes-static")
    assert any(p.startswith("manifest ") for p in problems)


def test_rule_manifest_id(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    _edit_manifest(root, "quotes-static", lambda m: m.update(id="other"))
    problems, _ = _run(small, root, "quotes-static")
    assert any("manifest id" in p for p in problems)


def test_rule_manifest_source(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    _edit_manifest(root, "quotes-static", lambda m: m.update(source="router-json"))
    problems, _ = _run(small, root, "quotes-static")
    assert any("source" in p for p in problems)


def test_rule_recorded_requests(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    _edit_manifest(root, "quotes-static", lambda m: m["exchanges"][0].update(url="https://x/"))
    problems, _ = _run(small, root, "quotes-static")
    assert any("recorded requests" in p for p in problems)


def test_rule_missing_body(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    (root / "quotes-static" / "00.html").unlink()
    problems, _ = _run(small, root, "quotes-static")
    assert any("is missing" in p for p in problems)


def test_rule_file_cap(
    corpus: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small, root = _setup(corpus, tmp_path)
    monkeypatch.setattr(check, "MAX_FILE_BYTES", 100)
    problems, _ = _run(small, root, "quotes-static")
    assert any("cap" in p for p in problems)


def test_rule_total_cap(
    corpus: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small, root = _setup(corpus, tmp_path)
    monkeypatch.setattr(check, "MAX_TOTAL_BYTES", 1000)
    _, general = check.check(small, root=root)
    assert any("total cap" in p for p in general)


def test_rule_byte_count(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    _edit_manifest(root, "quotes-static", lambda m: m["exchanges"][0].update(bytes=1))
    problems, _ = _run(small, root, "quotes-static")
    assert any("manifest says 1" in p for p in problems)


def test_rule_ok_case_needs_2xx(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    _edit_manifest(root, "quotes-static", lambda m: m["exchanges"][0].update(status=500))
    problems, _ = _run(small, root, "quotes-static")
    assert any("HTTP 500" in p for p in problems)


def test_rule_final_url_contains(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path, "github-login-wall")
    assert _run(small, root, "github-login-wall")[0] == []
    # a kept redirect is judged by its Location, not by the request URL
    _case(small, "github-login-wall")["expect"]["final_url_contains"] = "/settings"
    problems, _ = _run(small, root, "github-login-wall")
    assert any("final_url_contains" in p for p in problems)


def test_rule_duplicate_url(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    twin = copy.deepcopy(_case(small, "quotes-static"))
    twin["id"] = "quotes-static-twin"
    small["case"].append(twin)
    _, general = check.check(small, root=root)
    assert any("share url" in p for p in general)


def test_rule_duplicate_id(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    twin = copy.deepcopy(_case(small, "example-domain"))
    twin["id"], twin["url"] = "quotes-static", "https://example.org/"
    small["case"].append(twin)
    _, general = check.check(small, root=root)
    assert any("duplicate case id" in p for p in general)


def test_rule_smoke_not_live_only(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path, "reddit-listing")
    _case(small, "reddit-listing")["smoke"] = True
    _, general = check.check(small, root=root)
    assert any("smoke case must not be live-only" in p for p in general)


def test_rule_live_only_folder(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path, "aliexpress-item-a")
    (root / "aliexpress-item-a").mkdir()
    (root / "aliexpress-item-a" / "00.html").write_text("x")
    reports, _ = check.check(small, root=root)
    report = next(r for r in reports if r.id == "aliexpress-item-a")
    assert report.state == "fail"


def test_rule_octet_stream_text_is_checked(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path, "pmc-s3-text")
    assert _run(small, root, "pmc-s3-text")[0] == []
    _case(small, "pmc-s3-text")["expect"]["must_contain"] = ["ZZZ-not-in-fixture"]
    problems, _ = _run(small, root, "pmc-s3-text")
    assert any("ZZZ-not-in-fixture" in p for p in problems)


def test_rule_binary_body_is_marked_unverified(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path, "w3c-dummy-pdf")
    reports, _ = check.check(small, root=root)
    report = next(r for r in reports if r.id == "w3c-dummy-pdf")
    assert report.state == "ready" and "must_contain unverified" in report.detail


def test_rule_owner_session_cannot_have_a_fixture(
    corpus: dict[str, Any], schema: dict[str, Any]
) -> None:
    bad = copy.deepcopy(corpus)
    _case(bad, "amazon-variants-1d")["session"] = "amazon"
    assert check.schema_errors(bad, schema)


def test_rule_min_rows_over_max_rows(corpus: dict[str, Any], tmp_path: Path) -> None:
    small, root = _setup(corpus, tmp_path)
    _case(small, "quotes-static")["expect"]["blocks"] = [
        {"type": "table", "min_rows": 5, "max_rows": 2}
    ]
    _, general = check.check(small, root=root)
    assert any("min_rows > max_rows" in p for p in general)
