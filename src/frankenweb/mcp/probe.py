"""Operator readiness probe. Standard library only for the bootstrap image."""

import argparse
import http.client
import ipaddress
import json
import re
import secrets
import signal
import sys
from contextlib import closing
from typing import Any
from urllib.parse import urlsplit

from .. import control, hardening
from ..paths import Paths
from ..secrets import MAX_TOKEN, clean_token

VERSION = "2025-11-25"
LIMIT = 512 * 1024
READ = {
    "crawl",
    "crawl_site",
    "search",
    "reddit_thread",
    "reddit_posts",
    "read_payload",
    "plate_search",
}
NAMES = READ | {"site_sessions", "aliexpress_fetch_log", "firecrawl_local_log", "plate_ideas"}


def require(ok: bool) -> None:
    if not ok:
        raise ValueError("probe failed")


def connect(url: str, timeout: int) -> http.client.HTTPConnection:
    """Never follow redirects, route through proxies or display a server response."""
    server = urlsplit(url)
    host = server.hostname or ""
    require(bool(host and server.username is None and not server.query and not server.fragment))
    require(server.path.rstrip("/") in ("", "/mcp"))
    if server.scheme == "http":
        require(ipaddress.ip_address(host).is_loopback)
    else:
        require(server.scheme == "https")
    connection = (
        http.client.HTTPSConnection if server.scheme == "https" else http.client.HTTPConnection
    )
    return connection(host, server.port, timeout=timeout)


def fetch(url: str, token: bytes, body: dict) -> tuple[int, dict]:
    with closing(connect(url, 120)) as conn:
        conn.request(
            "POST",
            "/v0/fetch",
            json.dumps(body),
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + clean_token(token).decode("ascii"),
                "x-fw-client": "fw-cli",
            },
        )
        response = conn.getresponse()
        if response.status != 200:
            return response.status, {}
        return response.status, json.loads(response.read())


def verify_hits(result: dict, generation: str) -> None:
    require(not result.get("isError"))
    (block,) = result["content"]
    require(block["type"] == "text")
    page = json.loads(block["text"])
    require(page["status"] == "ok" and page["from_cache"] is False)
    require(page["engine"]["id"] == "searxng" and page["engine"]["generation"] == generation)
    require(page["cost"]["class"] == "free-remote" and page["cost"]["credits"] == 0)
    for links in page["blocks"]:
        if links["type"] == "links":
            for item in links["items"]:
                url = urlsplit(item["href"])
                if (
                    url.scheme in {"http", "https"}
                    and url.hostname
                    and url.username is None
                    and item["text"].strip()
                ):
                    return
    raise ValueError("Missing search results")


def check(url: str, token: bytes, expected: str | None = None, *, search: bool = False) -> str:
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    base = dict(
        jsonrpc="2.0",
        id=1,
        method="initialize",
        params=dict(
            protocolVersion=VERSION,
            clientInfo={"name": "fw-check", "version": "1"},
            capabilities={},
        ),
    )

    def send(
        path: str, body: dict | None = None, status: int = 200, method: str = "", timeout: int = 4
    ) -> tuple[dict, str]:
        with closing(connect(url, timeout)) as conn:
            conn.request(
                method or ("POST" if body else "GET"),
                path,
                json.dumps(body) if body else None,
                headers,
            )
            response = conn.getresponse()
            require(response.status == status)
            if status != 200 or method == "DELETE":
                return {}, ""
            raw = response.read(LIMIT + 1)
            require(len(raw) <= LIMIT)
            if response.getheader("Content-Type", "").startswith("text/event-stream"):
                raw = next(
                    line[5:]
                    for line in raw.splitlines()
                    if line.startswith(b"data:") and line[5:].strip()
                )
            doc = json.loads(raw)
            if body:
                require(doc["id"] == body["id"] and doc["jsonrpc"] == "2.0" and "error" not in doc)
                doc = doc["result"]
            return doc, response.getheader("mcp-session-id", "")

    for _ in range(2):
        send("/health", status=401)
        send("/mcp", base, 401)
        headers["Authorization"] = "Bearer invalid-" + secrets.token_hex(16)
    headers["Authorization"] = "Bearer " + clean_token(token).decode("ascii")
    health, _ = send("/health")
    gen = health["generation"]
    require(health["ok"] is True and re.fullmatch("[0-9a-f]{16}", gen) is not None)
    require(expected is None or gen == expected)
    init, sid = send("/mcp", base)
    require(
        init["serverInfo"]["name"] == "web" and init["protocolVersion"] == VERSION and bool(sid)
    )
    headers.update({"Mcp-Session-Id": sid, "MCP-Protocol-Version": VERSION})
    try:
        send("/mcp", dict(jsonrpc="2.0", method="notifications/initialized"), 202)
        tools = send("/mcp", dict(jsonrpc="2.0", method="tools/list", id=2, params={}))[0]["tools"]
        require(len(tools) == len(NAMES) and {t["name"] for t in tools} == NAMES)
        for t in tools:
            if t["name"] in READ:
                require("format" in t["inputSchema"]["required"] and "outputSchema" not in t)
        if search:
            args = dict(
                query="Python programming language",
                providers=["searxng"],
                max_results=3,
                max_retries=0,
                fresh=True,
                include_content=False,
                format="json",
                fields=["meta", "blocks.links"],
            )
            request = dict(
                jsonrpc="2.0", method="tools/call", id=3, params=dict(name="search", arguments=args)
            )
            verify_hits(send("/mcp", request, timeout=10)[0], gen)
    finally:
        # Do not enter another blocking call after the command deadline.
        if not isinstance(sys.exception(), TimeoutError):
            send("/mcp", method="DELETE")
    require(send("/health")[0] == health)
    return gen


def _expired(*_: Any) -> None:
    raise TimeoutError


def command(paths: Paths, args: argparse.Namespace) -> int:
    hardening.no_dumps()
    old = signal.signal(signal.SIGALRM, _expired)
    signal.alarm(25)
    try:
        token = sys.stdin.buffer.read(MAX_TOKEN + 1)
        require(len(token) <= MAX_TOKEN)
        if args.cmd == "secrets":
            reply = control.call(
                paths.control_sock, {"cmd": "load-mcp"}, clean_token(token), timeout=15
            )
            require(reply.get("ok") is True)
        else:
            print(check(args.server, token, args.generation, search=args.search))
        return 0
    except Exception:
        msg = "MCP bearer load or readiness check failed"
        if getattr(args, "search", False):
            msg = "MCP readiness failed or fresh SearXNG results unavailable"
        print(msg, file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
