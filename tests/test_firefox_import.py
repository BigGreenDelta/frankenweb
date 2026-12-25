"""Use only synthetic Firefox profiles and a fake vault client."""

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from frankenweb import capture
from frankenweb.engines import capture as browser
from frankenweb.sessions.firefox import find_profile

ARGS = ["import-firefox", "--site", "makerworld"]
VALUE = "synthetic-cookie-marker"
EXPIRY = 4_000_000_000
DROPPED = [
    "cf_clearance",
    "__cf_bm",
    "__cfruid",
    "_cfuvid",
    "cf_chl_test",
    "__cf_test",
    "_abck",
    "bm_sz",
]


@pytest.mark.parametrize("source", ["installs.ini", "profiles.ini", "legacy"])
def test_default_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / (".mozilla/firefox" if source == "legacy" else ".config/mozilla/firefox")
    default = root / "different.default"
    default.mkdir(parents=True)
    relative = root / "selected profile"
    relative.mkdir()
    (root / "profiles.ini").write_text(
        "[Profile0]\nDefault=1\nIsRelative=1\nPath=different.default\n", encoding="utf-8"
    )
    if source == "installs.ini":
        (root / source).write_text("[AABB]\nDefault=selected profile\n", encoding="utf-8")
    elif source == "profiles.ini":
        with (root / source).open("a", encoding="utf-8") as ini:
            ini.write(f"\n[InstallAABB]\nDefault={relative}\n")
    assert find_profile() == (default if source == "legacy" else relative)
    assert find_profile(default) == default


def make_db(profile: Path, version: int, *, login: bool = True) -> None:
    scale = 1000 if version >= 16 else 1
    rows = [
        ("theme", VALUE, "www.makerworld.com", "/en", EXPIRY * scale, 0, 0, 256, ""),
        ("token", VALUE, "makerworld.com.example", "/", EXPIRY * scale, 1, 1, 0, ""),
        ("token", VALUE, ".makerworld.com", "/", EXPIRY * scale, 1, 1, 0, "^userContextId=2"),
        ("stale", VALUE, ".makerworld.com", "/", 12 * scale, 1, 1, 2, ""),
    ]
    if login:
        rows += [
            (name, VALUE, "bambulab.com", "/", EXPIRY * scale, 1, 1, 1, "")
            for name in ("token", "refreshToken", "expiresIn", "refreshExpiresIn")
        ]
    rows += [(name, VALUE, "bambulab.com", "/", EXPIRY * scale, 1, 1, 0, "") for name in DROPPED]
    write_db(profile, version, rows)


def write_db(profile: Path, version: int, rows: list[tuple[Any, ...]]) -> None:
    with closing(sqlite3.connect(profile / "cookies.sqlite")) as db:
        db.execute(f"PRAGMA user_version = {version}")
        db.execute(
            "CREATE TABLE moz_cookies (name, value, host, path, expiry, "
            "isHttpOnly, isSecure, sameSite, originAttributes)"
        )
        db.executemany("INSERT INTO moz_cookies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        db.commit()


def test_import_amazon_default_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    uk = (
        "at-acbuk",
        "sess-at-acbuk",
        "session-id",
        "session-id-time",
        "session-token",
        "sso-state-acbuk",
        "sst-acbuk",
        "ubid-acbuk",
        "x-acbuk",
        "i18n-prefs",
        "lc-acbuk",
    )
    expected = [(name, ".amazon.co.uk") for name in uk] + [
        ("csd-key", "www.amazon.co.uk"),
        ("rxc", "www.amazon.co.uk"),
    ]
    rejected = [
        ("csm-hit", "www.amazon.co.uk"),
        ("at-acbuk", ".amazon.com"),
        ("at-acbuk", ".amazon.co.uk.example"),
        ("unknown", ".amazon.co.uk"),
        *[(name, ".amazon.co.uk") for name in DROPPED],
    ]
    write_db(
        tmp_path,
        15,
        [(name, VALUE, host, "/", EXPIRY, 1, 1, 1, "") for name, host in expected + rejected],
    )
    saved = []

    def save(vault: str, item: str, field: str, state: str, **kwargs: Any) -> None:
        saved.append((vault, item, field, json.loads(state)["cookies"]))

    monkeypatch.setattr(capture, "save", save)
    assert capture.login(["import-firefox", "--site", "amazon", "--profile", str(tmp_path)]) == 0
    [(vault, item, field, cookies)] = saved
    assert (vault, item, field) == ("web-sessions", "Amazon session", "storage_state")
    assert [(cookie["name"], cookie["domain"]) for cookie in cookies] == expected

    write_db_with_no_token = tmp_path / "without-token"
    write_db_with_no_token.mkdir()
    write_db(
        write_db_with_no_token,
        15,
        [("sess-at-acbuk", VALUE, ".amazon.co.uk", "/", EXPIRY, 1, 1, 1, "")],
    )
    assert (
        capture.login(
            ["import-firefox", "--site", "amazon", "--profile", str(write_db_with_no_token)]
        )
        == 1
    )
    assert len(saved) == 1


@pytest.mark.parametrize(("version", "existing"), [(15, False), (16, True)])
def test_import_firefox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: int,
    existing: bool,
) -> None:
    profile = tmp_path / "Firefox #1?"
    profile.mkdir()
    make_db(profile, version)
    db_path = profile / "cookies.sqlite"
    saved = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        assert VALUE not in str(argv) and VALUE not in str(kwargs["env"])
        assert argv[-2:] == ["--vault", "web-sessions"]
        match argv[3:5]:
            case ["item", "list"]:
                result = [{"title": "MakerWorld session", "id": "session"}] if existing else []
            case ["item", "get"]:
                result = {
                    "id": "session",
                    "fields": [{"label": "note", "value": "keep"}],
                }
            case ["item", action]:
                assert action == ("edit" if existing else "create")
                saved.append(json.loads(kwargs["input"]))
                result = {"id": "session", "value": VALUE}
            case _:
                pytest.fail("Unexpected 1Password command")
        return subprocess.CompletedProcess(argv, 0, json.dumps(result))

    def unexpected(*args: Any) -> None:
        pytest.fail("Firefox import tried to start a capture browser")

    monkeypatch.setattr(browser, "collect", unexpected)
    monkeypatch.setattr(subprocess, "run", run)
    # Immutable readers can open an active WAL database and read checkpointed rows.
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        db.execute("UPDATE moz_cookies SET path = '/current' WHERE name = 'theme'")
        db.commit()
        before = db_path.read_bytes()
        assert capture.login([*ARGS, "--profile", str(profile)]) == 0
        assert db_path.read_bytes() == before
    assert len(saved) == 1
    item = saved[0]
    assert item["urls"] == [{"href": "https://makerworld.com/en", "primary": True}]
    if existing:
        assert item["fields"][0] == {"label": "note", "value": "keep"}
    else:
        assert item["title"] == "MakerWorld session"
    field = item["fields"][-1]
    assert field["label"] == "storage_state" and field["type"] == "CONCEALED"
    assert json.loads(field["value"]) == {
        "origins": [],
        "cookies": [
            dict(
                name="theme",
                value=VALUE,
                domain="www.makerworld.com",
                path="/en",
                expires=EXPIRY,
                httpOnly=False,
                secure=False,
            ),
            *[
                dict(
                    name=name,
                    value=VALUE,
                    domain="bambulab.com",
                    path="/",
                    expires=EXPIRY,
                    httpOnly=True,
                    secure=True,
                    sameSite="Lax",
                )
                for name in ("token", "refreshToken", "expiresIn", "refreshExpiresIn")
            ],
        ],
    }
    output = capsys.readouterr()
    assert not output.err and VALUE not in output.out
    assert str(profile) in output.out
    names = ["expiresIn", "refreshExpiresIn", "refreshToken", "theme", "token"]
    assert f"Importable cookies (5): {json.dumps(names)}" in output.out
    assert f"Dropped bot-check cookies ({len(DROPPED)})" in output.out
    assert all(json.dumps(name) in output.out for name in DROPPED)
    assert "Signed-in cookie present: yes" in output.out


def test_import_printables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    domains = {
        "auth.access_token": ".printables.com",
        "auth.access_token_exp": ".printables.com",
        "auth.refresh_token": ".printables.com",
        "auth.refresh_token_exp": ".printables.com",
        "csrftoken": "api.printables.com",
        "client-uid": "www.printables.com",
    }
    rows = [(name, VALUE, domain, "/", EXPIRY, 1, 1, 1, "") for name, domain in domains.items()]
    rows += [(name, VALUE, ".printables.com", "/", EXPIRY, 1, 1, 1, "") for name in DROPPED]
    rows.append(("auth.access_token", VALUE, "printables.com.example", "/", EXPIRY, 1, 1, 1, ""))
    write_db(tmp_path, 15, rows)
    saved = []

    def save(vault: str, item: str, field: str, state: str, **options: Any) -> str:
        assert (vault, item, field) == ("web-sessions", "Printables session", "storage_state")
        assert options["website"] == "https://www.printables.com/"
        saved.extend(json.loads(state)["cookies"])
        return "op://web-sessions/session/storage_state"

    monkeypatch.setattr(capture, "save", save)
    assert (
        capture.login(["import-firefox", "--site", "printables", "--profile", str(tmp_path)]) == 0
    )
    assert [(cookie["name"], cookie["domain"]) for cookie in saved] == list(domains.items())
    output = capsys.readouterr()
    assert "Signed-in cookie present: yes" in output.out
    assert f"Dropped bot-check cookies ({len(DROPPED)})" in output.out
    assert VALUE not in output.out + output.err


def test_import_reddit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    domains = {
        "reddit_session": ".reddit.com",
        "token_v2": ".reddit.com",
        "loid": ".reddit.com",
        "csv": ".reddit.com",
        "edgebucket": ".reddit.com",
    }
    rows = [(name, VALUE, domain, "/", EXPIRY, 1, 1, 1, "") for name, domain in domains.items()]
    rows.append(("reddit_session", VALUE, "reddit.com.example", "/", EXPIRY, 1, 1, 1, ""))
    rows.append(("session", VALUE, "www.redditstatic.com", "/", EXPIRY, 1, 1, 1, ""))
    write_db(tmp_path, 15, rows)
    saved = []

    def save(vault: str, item: str, field: str, state: str, **options: Any) -> str:
        assert (vault, item, field) == ("web-sessions", "Reddit session", "storage_state")
        assert options["website"] == "https://www.reddit.com/"
        saved.extend(json.loads(state)["cookies"])
        return "op://web-sessions/session/storage_state"

    monkeypatch.setattr(capture, "save", save)
    assert capture.login(["import-firefox", "--site", "reddit", "--profile", str(tmp_path)]) == 0
    assert [(cookie["name"], cookie["domain"]) for cookie in saved] == list(domains.items())
    output = capsys.readouterr()
    assert "Signed-in cookie present: yes" in output.out
    assert VALUE not in output.out + output.err


def test_import_reddit_without_login_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A logged-out Firefox still holds token_v2 and loid: not a login.
    rows = [(n, VALUE, ".reddit.com", "/", EXPIRY, 1, 1, 1, "") for n in ("token_v2", "loid")]
    write_db(tmp_path, 15, rows)
    monkeypatch.setattr(capture, "save", lambda *a, **k: pytest.fail("saved"))
    assert capture.login(["import-firefox", "--site", "reddit", "--profile", str(tmp_path)]) != 0


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("profile", "profile directory does not exist"),
        ("db", "has no cookies.sqlite"),
        ("login", "No live MakerWorld login cookie (token)"),
    ],
)
def test_missing_import_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
    message: str,
) -> None:
    profile = tmp_path / "profile"
    if reason != "profile":
        profile.mkdir()
    if reason == "login":
        make_db(profile, 16, login=False)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Import attempted to write cookies without a login")

    monkeypatch.setattr(capture, "op", unexpected)
    assert capture.login([*ARGS, "--profile", str(profile)]) == 1
    output = capsys.readouterr()
    assert message in output.err and VALUE not in output.out + output.err
