import asyncio
import base64
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from public_app import authenticated
from starlette.requests import ClientDisconnect
from starlette.testclient import TestClient
from starlette.types import Message
from test_core import _core
from test_payloads import doc

from frankenweb import payloads
from frankenweb.core import session_label
from frankenweb.envelope.types import AvailablePayloads, PayloadItem
from frankenweb.mcp.server import download_file
from frankenweb.paths import Paths

BODY = b"binary-body"
ITEM = PayloadItem("", "example.stl", "observed", "model/stl", len(BODY))


def test_download_expires_ten_minutes_after_link_creation(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = SimpleNamespace(value=0)
    monkeypatch.setattr(payloads, "time", SimpleNamespace(monotonic=lambda: now.value))
    router, recorder = _core(paths)
    inventory = router.payload_inventory
    try:
        with TestClient(authenticated(router)) as web:
            candidate = payloads.Candidate(ITEM, "https://example.test/", BODY, binary=True)
            # Bind the synthetic capture to the scope used by the HTTP reader.
            owner = "http:" + session_label('["testclient", "", "", ""]')
            listing = inventory.add(payloads.Discovery((candidate,)), owner, None, 300, "")
            assert listing is not None
            args = {"result": listing.result, "id": listing.items[0].id, "format": "json"}
            raw = web.post("/v0/read_payload", json=args).json()["blocks"][0]
            download = doc(raw)["download"]
            now.value = 599
            assert web.get(payloads.DOWNLOAD_PATH).status_code == 404
            assert web.get(download["url"]).content == BODY
            assert web.get(download["url"]).content == BODY
            now.value = 600
            assert web.get(download["url"]).status_code == 404
            assert not inventory.downloads and not inventory.parents
    finally:
        recorder.close()


def test_inventory_caps_binary_files_and_retained_links(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payloads, "MAX_DOWNLOAD_BYTES", len(BODY))
    monkeypatch.setattr(payloads, "MAX_RETAINED_BYTES", len(BODY))
    inventory = payloads.Inventory()
    candidate = payloads.Candidate(ITEM, "https://example.test/", BODY, binary=True)
    listing = inventory.add(payloads.Discovery((candidate,)), "scope", None, 300, "")
    assert listing and not inventory.add(payloads.Discovery((candidate,)), "other", None, 300, "")
    selected = inventory.select("scope", listing.result, listing.items[0].id)
    assert selected
    parent, _ = selected
    assert not inventory.offer(ITEM, BODY + b"x", parent, "https://example.test")
    assert inventory.offer(ITEM, BODY, parent, "https://example.test")
    assert not inventory.offer(ITEM, BODY, parent, "https://example.test")


def test_interrupted_stream_can_retry_but_cannot_be_claimed_concurrently() -> None:
    async def run() -> None:
        inventory = payloads.Inventory()
        parent = payloads.Parent("scope", None, 0, "", {}, AvailablePayloads("", [], 0))
        body = BODY * 100_000
        link = inventory.offer(ITEM, body, parent, "https://example.test")
        assert link
        token = urlsplit(link.url).password
        credential = base64.b64encode(f"download:{token}".encode())
        scope = {
            "type": "http",
            "headers": [(b"authorization", b"Basic " + credential)],
            "asgi": {"spec_version": "2.4"},
        }

        async def receive() -> Message:
            raise AssertionError("ASGI 2.4 observes disconnects through send")

        async def disconnect(message: Message) -> None:
            if message["type"] == "http.response.body":
                assert token and inventory.claim(token) is None
                raise OSError("connection lost")

        with pytest.raises(ClientDisconnect):
            await download_file(inventory, scope, receive, disconnect)
        parts = []

        async def collect(message: Message) -> None:
            if message["type"] == "http.response.body":
                parts.append(message["body"])

        await download_file(inventory, scope, receive, collect)
        assert b"".join(parts) == body and len(parts) > 2

    asyncio.run(run())
