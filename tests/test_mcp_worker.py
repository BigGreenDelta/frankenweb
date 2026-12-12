"""Load a worker from a generation. Replace only the worker's installed code."""

import asyncio
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from frankenweb import chains
from frankenweb.core import Core
from frankenweb.engines.base import EngineContext, SearchQuery
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.paths import Paths
from frankenweb.secrets import TokenHolder
from frankenweb.workers import client


def test_generation_worker(paths: Paths, make_gen: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).resolve().parents[1]
    config = (root / "engines.toml").read_text()
    (paths.defaults / "engines.toml").write_text(config)
    (paths.local / "engines.local.toml").write_text("[engines.searxncrawl]\nenabled=true\n")
    (paths.defaults / "chains.toml").write_text(
        (root / "chains.toml").read_text().replace('converter = "html-to-markdown"', "")
    )
    make_gen(
        "test",
        {
            "engines": {
                "searxncrawl": {
                    "entry": "frankenweb.engines.searxncrawl:Engine",
                    "run_mode": "worker",
                    "cost": "free",
                    "resolved": "searxncrawl==0.33.2",
                    "group": "searxncrawl",
                }
            },
            "groups": {"searxncrawl": {"venv": sys.prefix}},
        },
    )
    original = client.spec_for

    def synthetic(*args: Any) -> client.WorkerSpec:
        spec = original(*args)
        assert spec.wheel_sha256 and spec.python == Path(sys.executable)
        assert "SEARXNG_URL" in spec.env_allow
        return replace(
            spec,
            code_path=(str(root / "src"), str(root / "tests/fake_crawler")),
            state_dir=paths.data / "worker",
            wheel_sha256="",
        )

    monkeypatch.setattr(client, "spec_for", synthetic)
    monkeypatch.setenv("FW_UNSAFE_SAME_UID_OP", "1")
    monkeypatch.setenv("SEARXNG_URL", "https://search.test")
    core = Core.load(paths, "test", TokenHolder(), None)
    engine = core.slots["searxncrawl"].engine
    assert engine.id not in core.generation_free
    core.chains = chains.http_only([engine.id], min_chars=0)
    core.main_content = MainContent(EngineContext("trafilatura", "test"))
    core.converter = Converter(EngineContext("html-to-markdown", "test"))

    async def check() -> None:
        await core.start()
        try:
            async with asyncio.timeout(15):
                while engine.worker.state != "up":
                    await asyncio.sleep(0.05)
            assert (await engine.search(SearchQuery("kitten")))[0].title == "kitten 1"
            env, _ = await core.fetch_envelope("https://page.test/item")
            assert "Fake page" in env.markdown
        finally:
            await core.stop()
        assert engine.worker.managed.proc.poll() is not None

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["remote", "worker"])
@pytest.mark.parametrize(
    ("paid", "staging"),
    [("configuration", False), ("generation", False), ("missing", False), ("neither", True)],
)
def test_cost_before_import(
    paths: Paths,
    make_gen: Any,
    mode: str,
    paid: str,
    staging: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    from frankenweb import config

    root = Path(__file__).resolve().parents[1]
    (paths.defaults / "engines.toml").write_bytes((root / "engines.toml").read_bytes())
    (paths.defaults / "chains.toml").write_text(
        (root / "chains.toml").read_text().replace('converter = "html-to-markdown"', "")
    )
    name = "searxng" if mode == "remote" else "searxncrawl"
    spec = config.load(paths).spec(name)
    row = dict(entry=spec.get("entry"), run_mode=mode, resolved="test")
    if paid != "missing":
        row["cost"] = "metered" if paid == "generation" else spec.get("cost")
    if paid == "configuration":
        (paths.local / "engines.local.toml").write_text(f'[engines.{name}]\ncost="paid"\n')
    make_gen("test", dict(engines={name: row}))
    original = importlib.import_module

    def check(module: str, *args: Any) -> Any:
        assert module != row["entry"].partition(":")[0]
        return original(module, *args)

    monkeypatch.setattr(importlib, "import_module", check)
    core = Core.load(paths, "test", TokenHolder(), None, staging=staging)
    assert name not in core.slots
    asyncio.run(core.stop())
