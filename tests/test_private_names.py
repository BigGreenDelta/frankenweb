import hashlib
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "check_private_names", Path(__file__).parent.parent / "scripts" / "check_private_names.py"
)
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def fake(*names: str) -> dict[int, set[str]]:
    out: dict[int, set[str]] = {}
    for n in names:
        out.setdefault(len(n), set()).add(hashlib.sha256(n.encode()).hexdigest())
    return out


def test_finds_name_inside_identifier_any_case():
    found = mod.hits("class AZebraCharacterBase:\n    pass", fake("zebra"))
    assert found == [(1, 8)]


def test_clean_text_passes():
    assert mod.hits("nothing private here\nat all", fake("zebra", "giraffe")) == []


def test_repo_is_clean():
    files = [p for p in mod.tracked_files() if p.is_file()]
    for f in files:
        assert mod.hits(f.read_text(errors="replace")) == [], f
