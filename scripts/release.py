"""The changelog decides what is released. Used by the workflows; see docs/releasing.md.

    uv run python scripts/release.py check              # format, version, closed versions
    uv run python scripts/release.py plan               # release=true|false, version=X.Y.Z
    uv run python scripts/release.py notes IMAGE DIGEST # the text of the GitHub Release

A version is released when the tag vX.Y.Z exists. The versions above the newest released
one are open: the next release covers all of them, under the newest number.
"""

import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).parent.parent
CHANGELOG = "CHANGELOG.md"
REPO_URL = "https://github.com/BigGreenDelta/frankenweb"
KINDS = ("New", "Fixed", "Changed")
PR_LINK = re.compile(rf"\(\[#(\d+)\]\({re.escape(REPO_URL)}/pull/\1\)\)$")

type Version = tuple[int, int, int]


class ChangelogError(ValueError):
    pass


@dataclass(frozen=True)
class Section:
    version: str
    body: str

    @property
    def number(self) -> Version:
        return number(self.version)


def number(version: str) -> Version:
    found = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", version)
    if not found:
        raise ChangelogError(f"{version!r} is not a version like 1.2.3")
    major, minor, patch = found.groups()
    return int(major), int(minor), int(patch)


def parse(text: str) -> list[Section]:
    """The versions of a changelog, newest first. Every `## ` heading is one."""
    parts = re.split(r"^## (.*)$", text, flags=re.M)[1:]
    sections = [
        Section(head.strip(), body.strip())
        for head, body in zip(parts[::2], parts[1::2], strict=True)
    ]
    if not sections:
        raise ChangelogError(f"{CHANGELOG} has no version")
    for newer, older in zip(sections, sections[1:], strict=False):
        if newer.number <= older.number:
            raise ChangelogError(f"{newer.version} must be newer than {older.version} below it")
    for section in sections:
        section.number  # noqa: B018 - raises on a bad heading, also for a single version
        if not section.body:
            raise ChangelogError(f"{section.version} is empty")
        check_entries(section)
    return sections


def check_entries(section: Section) -> None:
    """New, Fixed and Changed hold list entries only, and each one ends with its PR link."""
    _intro, *groups = re.split(r"^### (.*)$", section.body, flags=re.M)
    for kind, body in zip(groups[::2], groups[1::2], strict=True):
        if kind.strip() not in KINDS:
            raise ChangelogError(f"{section.version}: use {', '.join(KINDS)}, not {kind!r}")
        before, *entries = re.split(r"^- ", body, flags=re.M)
        if before.strip() or not entries:
            raise ChangelogError(f"{section.version}: {kind} must be a list")
        for entry in entries:
            if not PR_LINK.search(entry.strip()):
                raise ChangelogError(
                    f"{section.version}: end this entry with ([#N]({REPO_URL}/pull/N)): "
                    + " ".join(entry.split())
                )


def open_versions(sections: list[Section], tags: set[str]) -> list[Section]:
    """The versions the next release covers: those above the newest released one."""
    pending = []
    for section in sections:
        if f"v{section.version}" in tags:
            break
        pending.append(section)
    return pending


def to_release(sections: list[Section], tags: set[str]) -> list[Section]:
    """What to release now, or nothing. An old commit (a re-run after a newer release)
    never releases: its top version is not newer than every released one."""
    pending = open_versions(sections, tags)
    released = [number(t[1:]) for t in tags if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
    if pending and released and pending[0].number <= max(released):
        return []
    return pending


def added_to_released(sections: list[Section], released: list[Section]) -> list[str]:
    """Lines that a released version, or one below it, did not have at its release."""
    old = {s.version: Counter(s.body.splitlines()) for s in released}
    top = released[0].number
    found = []
    for section in sections:
        if section.number > top:
            continue
        if section.version not in old:
            found.append(f"{section.version}: the whole version")
            continue
        extra = Counter(section.body.splitlines()) - old[section.version]
        found += [f"{section.version}: {line}" for line in extra if line.strip()]
    return found


def unwrap(text: str) -> str:
    """One line per paragraph and list entry: GitHub shows a release's line breaks."""
    return re.sub(r"(?<=\S)\n *(?=\S)(?!- |#)", " ", text)


def notes(pending: list[Section], image: str, digest: str) -> str:
    if len(pending) == 1:
        text = unwrap(pending[0].body)
    else:
        text = "\n\n".join(f"## {s.version}\n\n{unwrap(s.body)}" for s in pending)
    return (
        f"{text}\n\n## Container image\n\n"
        f"For Linux x64. How to run it: [docs/running.md]({REPO_URL}/blob/"
        f"v{pending[0].version}/docs/running.md#use-the-published-image).\n\n"
        f"```\npodman pull {image}:{pending[0].version}\n```\n\n"
        f"Always the newest version:\n\n```\npodman pull {image}:latest\n```\n\n"
        f"To run the whole stack, download the attached `compose.yaml` and follow the "
        f"[quick start]({REPO_URL}/blob/v{pending[0].version}/README.md#quick-start).\n\n"
        f"The exact image of this release:\n\n```\n{image}@{digest}\n```\n"
    )


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def check(sections: list[Section], tags: set[str]) -> None:
    from frankenweb import __version__

    if sections[0].version != __version__:
        raise ChangelogError(
            f"src/frankenweb/__init__.py says {__version__}, the top of {CHANGELOG} says"
            f" {sections[0].version}"
        )
    closed = sections[len(open_versions(sections, tags)) :]
    if closed:
        released = parse(git("show", f"v{closed[0].version}:{CHANGELOG}"))
        if added := added_to_released(sections, released):
            raise ChangelogError(
                f"v{closed[0].version} is already released: move these lines to a new"
                " version at the top\n  " + "\n  ".join(added)
            )


def main(argv: list[str]) -> int:
    try:
        sections = parse((ROOT / CHANGELOG).read_text())
        tags = set(git("tag", "--list", "v*").split())
        match argv:
            case ["check"]:
                check(sections, tags)
            case ["plan"]:
                print(f"release={str(bool(to_release(sections, tags))).lower()}")
                print(f"version={sections[0].version}")
            case ["notes", image, digest]:
                # A dry run on a released version shows that version's text.
                print(notes(to_release(sections, tags) or sections[:1], image, digest), end="")
            case _:
                print(__doc__, file=sys.stderr)
                return 2
    except ChangelogError as exc:
        print(f"{CHANGELOG}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
