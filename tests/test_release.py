"""CHANGELOG.md, the version, and the decision what a merge to main releases."""

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import frankenweb

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from scripts import release  # noqa: E402

LINK = f"([#7]({release.REPO_URL}/pull/7))"


def changelog(*versions: str, entry: str = "Reads more pages.") -> str:
    return "# Changelog\n\nIntro.\n\n" + "\n".join(
        f"## {v}\n\n### New\n\n- {entry} {LINK}\n" for v in versions
    )


def test_the_version_is_the_top_of_the_changelog():
    sections = release.parse((ROOT / "CHANGELOG.md").read_text())
    assert sections[0].version == frankenweb.__version__, (
        "edit src/frankenweb/__init__.py and the top of CHANGELOG.md together"
    )


def test_the_version_is_kept_in_one_file():
    """Not in uv.lock either: engines.lock holds its hash, so a version there would
    make every release a new engines.lock and every engines.local.lock stale."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "version" not in project["project"] and project["project"]["dynamic"] == ["version"]
    assert project["tool"]["hatch"]["version"]["path"] == "src/frankenweb/__init__.py"
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    (own,) = [p for p in packages if p["name"] == "frankenweb"]
    assert "version" not in own


def test_parse_reads_versions_and_their_text():
    text = changelog("0.3.0", "0.2.1").replace("### New", "Hello.\n\n### Fixed", 1)
    first, second = release.parse(text)
    assert (first.version, second.version) == ("0.3.0", "0.2.1")
    assert first.body == f"Hello.\n\n### Fixed\n\n- Reads more pages. {LINK}"


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("# Changelog\n", "no version"),
        (changelog("0.2.0", "0.2.0"), "must be newer"),
        (changelog("0.9.0", "0.10.0"), "must be newer"),
        (changelog("v0.2.0"), "not a version"),
        (changelog("0.2"), "not a version"),
        (changelog("0.2.0 - soon"), "not a version"),
        ("## 0.2.0\n\n## 0.1.0\n\ntext\n", "is empty"),
        (changelog("0.2.0").replace(LINK, ""), "end this entry with"),
        (changelog("0.2.0").replace("/pull/7", "/pull/8"), "end this entry with"),
        (changelog("0.2.0").replace("### New", "### Internal"), "not 'Internal'"),
        (changelog("0.2.0").replace("- Reads", "Reads"), "must be a list"),
    ],
)
def test_parse_refuses_a_malformed_changelog(text, problem):
    with pytest.raises(release.ChangelogError, match=problem):
        release.parse(text)


@pytest.mark.parametrize(
    ("tags", "released"),
    [
        (set(), ["0.4.0", "0.3.1", "0.3.0"]),  # the first release
        ({"v0.4.0"}, []),  # nothing new
        ({"v0.3.1"}, ["0.4.0"]),
        ({"v0.3.0"}, ["0.4.0", "0.3.1"]),  # two merges, one release
        ({"v0.4.0", "v0.3.0"}, []),  # 0.3.1 went out as part of 0.4.0
        ({"v0.3.0", "v0.5.0"}, []),  # an old run again, after a newer release
        ({"v0.3.1", "vnext"}, ["0.4.0"]),
    ],
)
def test_what_a_merge_releases(tags, released):
    sections = release.parse(changelog("0.4.0", "0.3.1", "0.3.0"))
    assert [s.version for s in release.to_release(sections, tags)] == released


def test_lines_added_to_a_released_version_are_found():
    then = release.parse(changelog("0.3.0", "0.2.0"))
    line = f"- One more. {LINK}\n"
    new = changelog("0.4.0", "0.3.0", "0.2.0")
    assert release.added_to_released(release.parse(new), then) == []
    late = new.replace("## 0.2.0", f"{line}\n## 0.2.0")
    assert release.added_to_released(release.parse(late), then) == [f"0.3.0: {line.strip()}"]
    twice = changelog("0.3.0", "0.2.0") + f"- Reads more pages. {LINK}\n"
    assert release.added_to_released(release.parse(twice), then)
    between = release.parse(changelog("0.3.0", "0.2.5", "0.2.0"))
    assert release.added_to_released(between, then) == ["0.2.5: the whole version"]


def test_notes_name_the_image_and_cover_every_open_version():
    sections = release.parse(changelog("0.3.0", "0.2.1"))
    digest = "sha256:" + "ab" * 32
    one = release.notes(sections[:1], "ghcr.io/x/y", digest)
    assert one.startswith("### New\n\n- Reads more pages.")
    assert "podman pull ghcr.io/x/y:0.3.0\n" in one and f"ghcr.io/x/y@{digest}\n" in one
    assert "Always the newest version:\n\n```\npodman pull ghcr.io/x/y:latest\n```\n" in one
    assert (
        "To run the whole stack, download the attached `compose.yaml` and follow the"
        f" [quick start]({release.REPO_URL}/blob/v0.3.0/README.md#quick-start).\n"
    ) in one
    both = release.notes(sections, "ghcr.io/x/y", digest)
    assert both.index("## 0.3.0") < both.index("## 0.2.1") < both.index("## Container image")


def test_the_release_attaches_the_compose_file_the_readme_downloads():
    """The asset keeps the file's name, and the README links it under that name."""
    workflow = (ROOT / ".github" / "workflows" / "image.yml").read_text()
    assert 'gh release create "v$VERSION" deploy/compose.yaml --repo' in workflow
    readme = (ROOT / "README.md").read_text()
    assert f"\ncurl -fLO {release.REPO_URL}/releases/latest/download/compose.yaml\n" in readme


def test_notes_have_one_line_per_paragraph_and_entry():
    text = "One\ntwo.\n\n- a\n  b\n- c\n\n### New\n\n- d\n  e"
    assert release.unwrap(text) == "One two.\n\n- a b\n- c\n\n### New\n\n- d e"


def test_the_command_line_against_real_tags(tmp_path, monkeypatch, capsys):
    def git(*args: str) -> None:
        ids = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        subprocess.run(["git", *ids, *args], cwd=tmp_path, check=True, capture_output=True)

    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(frankenweb, "__version__", "0.3.0")
    log = tmp_path / "CHANGELOG.md"
    log.write_text(changelog("0.3.0"))
    git("init", "-q")
    git("add", "CHANGELOG.md")
    git("commit", "-qm", "one")
    assert release.main(["check"]) == release.main(["plan"]) == 0
    assert capsys.readouterr().out == "release=true\nversion=0.3.0\n"
    git("-c", "tag.gpgsign=false", "tag", "v0.3.0")
    assert release.main(["check"]) == release.main(["plan"]) == 0
    assert capsys.readouterr().out == "release=false\nversion=0.3.0\n"
    log.write_text(log.read_text() + f"- Late. {LINK}\n")
    assert release.main(["check"]) == 1
    assert "v0.3.0 is already released" in capsys.readouterr().err
    log.write_text(changelog("0.4.0", "0.3.0"))
    assert release.main(["check"]) == 1  # the version was not moved with it
    assert "says 0.3.0" in capsys.readouterr().err
    monkeypatch.setattr(frankenweb, "__version__", "0.4.0")
    assert release.main(["check"]) == release.main(["plan"]) == 0
    assert capsys.readouterr().out == "release=true\nversion=0.4.0\n"
