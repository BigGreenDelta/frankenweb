"""Stealth notes: what each engine looks like to a site.

    OBSCURA_BIN=... OBSCURA_PLAIN_BIN=... uv run spikes/obscura/fingerprint.py \
        --workdir W --out fp.json

Per engine: the request headers the loopback echo route sees, a few
navigator properties often used for bot checks, and one fetch of a public TLS
echo service (TLS_ECHO) for the JA3/JA4 and HTTP/2 fingerprints.

Nothing about the host is kept. redact() replaces the host-derived navigator
fields (HOST_FIELDS) of the launched Chromium, and the same fields of any
engine whose value equals this host's own. The echo service's IP field is
never read.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from playwright.async_api import Browser, async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixture_server  # noqa: E402
from launch import Obscura, env_binary  # noqa: E402

TLS_ECHO = "https://tls.peet.ws/api/all"

JS_PROPS = """() => {
  let webgl = null;
  try {
    const gl = document.createElement('canvas').getContext('webgl');
    const ext = gl && gl.getExtension('WEBGL_debug_renderer_info');
    webgl = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : (gl ? 'no debug ext' : null);
  } catch (e) { webgl = 'error'; }
  return {
    userAgent: navigator.userAgent,
    webdriver: navigator.webdriver,
    platform: navigator.platform,
    languages: navigator.languages,
    hardwareConcurrency: navigator.hardwareConcurrency,
    deviceMemory: navigator.deviceMemory,
    plugins: navigator.plugins ? navigator.plugins.length : null,
    windowChrome: typeof window.chrome,
    uaDataBrands: navigator.userAgentData ? navigator.userAgentData.brands.map(b => b.brand) : null,
    screen: [screen.width, screen.height],
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    webgl: webgl,
  };
}"""


# navigator fields a launched browser takes from the host it runs on.
HOST_FIELDS = ("hardwareConcurrency", "deviceMemory", "timezone", "languages")
REDACTED = "(host value, not recorded)"


def host_timezone() -> str:
    """The IANA name /etc/localtime points at, or "" when it cannot be read."""
    try:
        parts = Path("/etc/localtime").resolve().parts
    except OSError:
        return ""
    return "/".join(parts[parts.index("zoneinfo") + 1 :]) if "zoneinfo" in parts else ""


def redact(engine: str, js: dict[str, Any], host: dict[str, Any]) -> dict[str, Any]:
    """js with host values replaced. A launched Chromium reports the host in all
    HOST_FIELDS; an Obscura profile is redacted only where it equals the host."""
    out = dict(js)
    for key in HOST_FIELDS:
        if key in out and (engine == "chromium" or out[key] == host.get(key)):
            out[key] = REDACTED
    return out


async def look(browser: Browser, base: str) -> dict[str, Any]:
    ctx = await browser.new_context()
    page = await ctx.new_page()
    out: dict[str, Any] = {}
    resp = await page.goto(base + "/echo")
    headers = json.loads(await resp.text())["headers"] if resp else {}
    out["request_headers"] = {k: v for k, v in headers.items() if k not in ("host", "cookie")}
    out["js"] = await page.evaluate(JS_PROPS)
    try:
        resp = await page.goto(TLS_ECHO, timeout=30000)
        data = json.loads(await page.inner_text("body")) if resp else {}
        tls, h2 = data.get("tls", {}), data.get("http2", {})
        out["tls"] = {
            "http_version": data.get("http_version"),
            "ja3_hash": tls.get("ja3_hash"),
            "ja4": tls.get("ja4"),
            "peetprint_hash": tls.get("peetprint_hash"),
            "akamai_fingerprint_hash": h2.get("akamai_fingerprint_hash"),
        }
    except Exception as e:
        out["tls"] = {"error": str(e).splitlines()[0][:200]}
    await ctx.close()
    return out


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    server, base = fixture_server.start()
    result: dict[str, Any] = {}
    async with async_playwright() as p:
        chromium = await p.chromium.launch(headless=True)
        result["chromium"] = await look(chromium, base)
        # Read the host's own values from the launched browser, to redact by.
        host = {k: result["chromium"]["js"].get(k) for k in HOST_FIELDS}
        host["timezone"] = host.get("timezone") or host_timezone()
        host.setdefault("hardwareConcurrency", os.cpu_count())
        await chromium.close()
        for name, env, stealth in (
            ("obscura-stealth", "OBSCURA_BIN", True),
            ("obscura-plain", "OBSCURA_PLAIN_BIN", False),
        ):
            obs = Obscura(env_binary(env), args.workdir / name, stealth=stealth, allow_private=True)
            obs.start()
            try:
                b = await p.chromium.connect_over_cdp(obs.http_url, headers=obs.headers)
                result[name] = await look(b, base)
                await b.close()
            finally:
                obs.stop()
            await asyncio.sleep(2)
    server.shutdown()
    for name, seen in result.items():
        seen["js"] = redact(name, seen["js"], host)
    args.out.write_text(json.dumps(result, indent=1) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
