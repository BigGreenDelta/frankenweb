"""The fixture recorder's scrubbing and safety rules (offline, no network)."""

import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import ModuleType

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


record = _load("corpus_record_t", CORPUS_DIR / "record.py")

PAGE = (
    '<span id="glow-ingress-line2" class="nav-line-2">Testtown ZZ9</span>'
    '<div id="contextualIngressPtLabel_deliveryShortLine">'
    "Delivering to Testtown ZZ9 \N{EN DASH} Update location</div>"
    '<script>{"zipCode":"ZZ9","countryCode":"GB"}</script>'
    "zipCode&quot;:&quot;ZZ9&quot;"
)

TOKENS = (
    "<script>ue_sid = '123-4567890-1234567';</script>"
    '<input type="hidden" name="session-id" value="123-4567890-1234567">'
    '<input type="hidden" name="anti-csrftoken-a2z" value="hDF3QAbCksyPsecretsecret=" '
    'id="aGVsbG9oZWxsb2hlbGxvaGVsbG8=">'
    "<meta name='bidi-bearer-token' content='e1.AgV4secretsecretsecret'>"
    '<div data-csrf="tok123"></div>'
    '{"csrfToken":"2@abc","reviewsCsrfToken":"zzz","sessionId":"x"}'
    "&quot;marsCsrfToken&quot;:&quot;1@abc&quot;"
    '<a href="/gp/atc?ie=UTF8&amp;token=ABCDEF123&amp;asin=B0">add</a>'
)


def test_amazon_scrubber_blanks_the_delivery_area() -> None:
    out = record._amazon_glow(PAGE)
    assert "Testtown" not in out and "ZZ9" not in out
    assert "Delivering to United Kingdom" in out
    assert '"zipCode":""' in out
    assert record.glow_leftovers(out) == []


def test_amazon_scrubber_fails_closed_without_update_location() -> None:
    page = '<div>Deliver to Sometown XX1</div>{"zipCode":"XX1"}'
    body, done = record.scrub_body(page.encode(), [], ["amazon-glow-location"])
    assert b"Sometown" not in body and "amazon-glow-location" in done
    leftover = "<div>Deliver to Sometown XX1"  # no closing marker the scrubber knows
    assert record.glow_leftovers(leftover + "<") != []


def test_scrub_body_refuses_a_page_with_an_area_it_cannot_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(record.SCRUBBERS, "amazon-glow-location", lambda text: text)
    with pytest.raises(record.ScrubError, match="delivery area"):
        record.scrub_body(PAGE.encode(), [], ["amazon-glow-location"])


def test_tokens_are_scrubbed() -> None:
    assert record.token_leftovers(TOKENS)
    out = record.scrub_tokens(TOKENS)
    assert record.token_leftovers(out) == []
    for secret in ("4567890-1234567", "hDF3QAb", "aGVsbG9o", "e1.AgV4", "tok123", "2@abc"):
        assert secret not in out
    assert "zzz" not in out and "1@abc" not in out and "ABCDEF123" not in out
    assert record.SID_MARK in out and "asin=B0" in out


def test_an_unscrubbed_token_stops_the_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(record, "scrub_tokens", lambda text: text)
    with pytest.raises(record.ScrubError, match="still in the body"):
        record.scrub_body(TOKENS.encode(), [], [])


def test_own_ip_is_replaced_in_any_body() -> None:
    ip = "198.51.100.23"
    for body in (
        b"%PDF-1.4 \x00\x01 " + ip.encode(),  # binary
        ('{"ipAddress":"' + ip + '"}').encode(),  # amazonui-streaming-json, octet-stream
    ):
        out, done = record.scrub_body(body, [ip], [])
        assert ip.encode() not in out and record.IP_MARK.encode() in out
        assert "own-ip" in done


def test_named_scrubber_refuses_a_binary_body() -> None:
    with pytest.raises(record.ScrubError, match="not UTF-8"):
        record.scrub_body(b"\x00\xff\xfe binary", [], ["amazon-glow-location"])


def test_own_ips_needs_ipv4() -> None:
    def no_v4(url: str) -> str:
        if url == record.TRACE_V4:
            raise OSError("down")
        return "ip=2001:db8::1\n"

    with pytest.raises(record.ScrubError, match="IPv4"):
        record.own_ips(fetch=no_v4, v6_route=lambda: True)


def test_own_ips_needs_ipv6_when_routed() -> None:
    def v4_only(url: str) -> str:
        return "ip=198.51.100.23\n" if url == record.TRACE_V4 else "nothing"

    assert record.own_ips(fetch=v4_only, v6_route=lambda: False) == ["198.51.100.23"]
    with pytest.raises(record.ScrubError, match="IPv6"):
        record.own_ips(fetch=v4_only, v6_route=lambda: True)


def test_force_refuses_hand_added_exchanges(monkeypatch: pytest.MonkeyPatch) -> None:
    case = {"id": "amazon-variants-2d", "url": "https://example.invalid/", "fixture": {}}
    assert record.hand_added("amazon-variants-2d")
    with pytest.raises(record.ScrubError, match="hand-added"):
        record.record_case(case, [])


def test_rescrub_keeps_hand_added_exchanges(tmp_path: Path) -> None:
    shutil.copytree(CORPUS_DIR / "fixtures" / "amazon-variants-1d", tmp_path / "amazon-variants-1d")
    folder = tmp_path / "amazon-variants-1d"
    before = json.loads((folder / "manifest.json").read_text())
    case = {"id": "amazon-variants-1d", "fixture": {"scrub": [{"pattern": "amazon-glow-location"}]}}
    assert record.rescrub_case(case, root=tmp_path) == []  # already clean
    after = json.loads((folder / "manifest.json").read_text())
    assert after == before
    assert any(e.get("role") for e in after["exchanges"])


@pytest.mark.parametrize(
    "glued",
    [
        "EWC_Cache_123-4567890-1234567",
        "EWC_Cache_123-4567890-1234567_x",
        "sid123-4567890-1234567abc",
        "x_123-4567890-1234567",
        '"session":"123-4567890-1234567"',
        "/ref=sspa_dk/123-4567890-1234567?x",
    ],
)
def test_session_id_glued_to_letters_or_underscores_is_scrubbed(glued: str) -> None:
    assert record.token_leftovers(glued) == ["session id"]
    out = record.scrub_tokens(glued)
    assert "4567890-1234567" not in out and record.SID_MARK in out
    assert record.token_leftovers(out) == []


def test_longer_digit_runs_are_not_session_ids() -> None:
    for text in ("1123-4567890-1234567", "123-4567890-12345678", "123-456789-1234567"):
        assert record.scrub_tokens(text) == text
