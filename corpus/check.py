"""Dry check of the regression corpus: no network, nothing is fetched.

    uv run corpus/check.py           # one line per case, exit 1 on any problem
    uv run corpus/check.py --json    # the same as JSON

Runs in the project environment (jsonschema is a dev dependency). It
validates corpus.toml against schema.json, checks every case that is not
live-only has a fixture whose manifest matches its files (sha256, size cap)
and every live-only case has none, and that the fixture really holds each
must_contain string where the fixture is the page the assertions are about.
Each case is reported as ready or live-only; a ready case whose body is
binary (a PDF) says "must_contain unverified".
"""

import argparse
import gzip
import hashlib
import html
import io
import json
import re
import sys
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

HERE = Path(__file__).resolve().parent
CORPUS = HERE / "corpus.toml"
SCHEMA = HERE / "schema.json"
FIXTURES = HERE / "fixtures"

MAX_FILE_BYTES = 1024 * 1024  # stored size of one fixture file
MAX_TOTAL_BYTES = 8 * 1024 * 1024  # stored size of all fixtures
MIN_SMOKE = 3  # deploy runs the 3 fastest smoke cases after a flip (plan 11.4)

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@dataclass
class Report:
    id: str
    state: str  # ready | live-only | fail
    detail: str = ""
    problems: list[str] = field(default_factory=list)


def load_toml(path: Path = CORPUS) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def load_schema(path: Path = SCHEMA) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def schema_errors(data: Any, schema: dict[str, Any], ref: str | None = None) -> list[str]:
    """Schema problems as 'path: message' lines; ref picks a $defs entry."""
    if ref is not None:
        schema = {"$ref": f"#/$defs/{ref}", "$defs": schema["$defs"]}
    validator = Draft202012Validator(schema)
    out = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        where = "/".join(str(p) for p in err.absolute_path) or "<root>"
        out.append(f"{where}: {err.message}")
    return out


def body_bytes(fixture_dir: Path, exchange: dict[str, Any]) -> bytes:
    raw = (fixture_dir / exchange["body"]).read_bytes()
    return gzip.decompress(raw) if exchange["stored"] == "gzip" else raw


def visible_text(body: bytes, content_type: str) -> str | None:
    """Text to search for must_contain strings, or None when it cannot be read here."""
    ctype = content_type.split(";")[0].strip().lower()
    if ctype == DOCX:
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as zf:
                xml = zf.read("word/document.xml").decode("utf-8", "replace")
        except zipfile.BadZipFile, KeyError:
            return None
        xml = re.sub(r"</w:p>", "\n", xml)
        return " ".join(html.unescape(re.sub(r"<[^>]+>", "", xml)).split())
    if ctype.startswith("text/") or ctype.endswith(("json", "xml")):
        text = body.decode("utf-8", "replace")
    else:
        # binary/octet-stream and friends: text only if the bytes say so
        if body.startswith(b"%PDF") or b"\x00" in body[:8192]:
            return None  # PDFs and other binaries: the document parser's job, not ours
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if ctype in ("text/html", "application/xhtml+xml"):
        # The scorer reads the Markdown body, so <title> text is not evidence either.
        text = re.sub(r"(?is)<(script|style|title)\b.*?</\1>", " ", text)
        text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html.unescape(text).split())


def check_fixture(
    case: dict[str, Any], schema: dict[str, Any], root: Path
) -> tuple[str, list[str]]:
    """(detail, problems) for a case that should have a fixture."""
    fixture_dir = root / case["id"]
    manifest_path = fixture_dir / "manifest.json"
    if not manifest_path.is_file():
        return "", [f"no fixture: {manifest_path.relative_to(root.parent)} is missing"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    problems = [f"manifest {e}" for e in schema_errors(manifest, schema, ref="manifest")]
    if problems:
        return "", problems
    if manifest["id"] != case["id"]:
        problems.append(f"manifest id {manifest['id']!r} is not the case id")
    if manifest["source"] != case["fixture"]["source"]:
        problems.append("manifest source differs from the case's fixture source")
    wanted = case["fixture"].get("requests") or [case["url"]]
    got = [e["url"] for e in manifest["exchanges"] if "role" not in e]
    if got != wanted:
        problems.append(f"recorded requests {got} differ from the case's {wanted}")
    stored = 0
    texts: list[str] = []
    for ex in manifest["exchanges"]:
        path = fixture_dir / ex["body"]
        if not path.is_file():
            problems.append(f"body file {ex['body']} is missing")
            continue
        size = path.stat().st_size
        stored += size
        if size > MAX_FILE_BYTES:
            problems.append(f"{ex['body']} is {size} bytes, over the {MAX_FILE_BYTES} cap")
        try:
            body = body_bytes(fixture_dir, ex)
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            problems.append(f"{ex['body']} unreadable: {exc}")
            continue
        if hashlib.sha256(body).hexdigest() != ex["sha256"]:
            problems.append(f"{ex['body']} sha256 differs from the manifest")
        if len(body) != ex["bytes"]:
            problems.append(f"{ex['body']} is {len(body)} bytes, manifest says {ex['bytes']}")
        text = visible_text(body, ex["headers"].get("content-type", ""))
        if text is not None:
            texts.append(text)
    listed = {ex["body"] for ex in manifest["exchanges"]} | {"manifest.json"}
    for extra in sorted(p.name for p in fixture_dir.iterdir() if p.name not in listed):
        problems.append(f"file {extra} is not in the manifest")
    needles = case["expect"].get("must_contain", [])
    unverified = False
    if case["fixture"]["replay"] in ("full", "route-data") and needles:
        joined = "\n".join(texts)
        unverified = not texts
        for needle in needles if texts else []:
            if " ".join(needle.split()) not in joined:
                problems.append(f"must_contain {needle!r} is not in the fixture")
    first = manifest["exchanges"][0]
    status = first["status"]
    expect_ok = case["expect"]["status"] == ["ok"]
    if expect_ok and case["fixture"]["replay"] == "full" and not 200 <= status < 300:
        problems.append(f"fixture answered HTTP {status} but the case expects ok")
    want_url = case["expect"].get("final_url_contains")
    # a kept redirect (follow_redirects = false) ends where its Location points
    landed = first["headers"].get("location", "") if 300 <= status < 400 else first["final_url"]
    if want_url and want_url not in landed:
        problems.append(f"final_url_contains {want_url!r} is not in {landed!r}")
    detail = (
        f"{case['fixture']['replay']}, {len(manifest['exchanges'])} exchange(s), "
        f"{stored / 1024:.0f} KiB"
    )
    if unverified:
        detail += ", must_contain unverified (binary body)"
    return detail, problems


def check(
    corpus: dict[str, Any] | None = None,
    schema: dict[str, Any] | None = None,
    root: Path = FIXTURES,
) -> tuple[list[Report], list[str]]:
    """(per-case reports, corpus-wide problems)."""
    corpus = load_toml() if corpus is None else corpus
    schema = load_schema() if schema is None else schema
    errors = schema_errors(corpus, schema)
    if errors:
        return [], errors
    cases: list[dict[str, Any]] = corpus["case"]
    general: list[str] = []
    seen: dict[str, int] = {}
    keys: set[tuple[str, str, str]] = set()
    for case in cases:
        seen[case["id"]] = seen.get(case["id"], 0) + 1
        key = (case["url"], case.get("session", "none"), case.get("tool", "crawl"))
        if key in keys:
            general.append(f"two cases share url, session and tool: {case['url']}")
        keys.add(key)
    general += [f"duplicate case id {i!r}" for i, n in seen.items() if n > 1]
    smoke = [c["id"] for c in cases if c.get("smoke")]
    if len(smoke) < MIN_SMOKE:
        general.append(f"only {len(smoke)} smoke case(s); deploy needs {MIN_SMOKE}")
    if any(c.get("smoke") and c.get("live_only") for c in cases):
        general.append("a smoke case must not be live-only")
    for case in cases:
        for block in case["expect"].get("blocks", []):
            if block.get("min_rows", 0) > block.get("max_rows", block.get("min_rows", 0)):
                general.append(f"{case['id']}: a {block['type']} block has min_rows > max_rows")
    if root.is_dir():
        known = set(seen)
        for d in sorted(p.name for p in root.iterdir() if p.is_dir()):
            if d not in known:
                general.append(f"fixture folder {d!r} belongs to no case")
    reports: list[Report] = []
    total = 0
    for case in cases:
        if case.get("live_only"):
            if (root / case["id"]).exists():
                problem = f"live-only case has a fixture folder {case['id']!r}"
                reports.append(Report(case["id"], "fail", "", [problem]))
            else:
                reports.append(Report(case["id"], "live-only", case["live_only_reason"]))
            continue
        detail, problems = check_fixture(case, schema, root)
        if (root / case["id"]).is_dir():
            total += sum(p.stat().st_size for p in (root / case["id"]).iterdir())
        reports.append(Report(case["id"], "fail" if problems else "ready", detail, problems))
    if total > MAX_TOTAL_BYTES:
        general.append(f"fixtures take {total} bytes, over the {MAX_TOTAL_BYTES} total cap")
    return reports, general


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Dry check of the regression corpus.")
    ap.add_argument("--json", action="store_true", help="print JSON instead of lines")
    args = ap.parse_args(argv)
    reports, general = check()
    bad = bool(general) or any(r.state == "fail" for r in reports)
    if args.json:
        print(
            json.dumps(
                {
                    "ok": not bad,
                    "problems": general,
                    "cases": [r.__dict__ for r in reports],
                },
                indent=1,
            )
        )
        return 1 if bad else 0
    for r in reports:
        print(f"{r.state:<9} {r.id:<30} {r.detail}")
        for p in r.problems:
            print(f"          - {p}")
    for p in general:
        print(f"problem   {p}")
    counts = {s: sum(r.state == s for r in reports) for s in ("ready", "live-only", "fail")}
    print(
        f"{len(reports)} cases: {counts['ready']} ready, {counts['live-only']} live-only, "
        f"{counts['fail']} failing, {len(general)} corpus problem(s)"
    )
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
