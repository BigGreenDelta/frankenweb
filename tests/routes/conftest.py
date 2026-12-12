import pytest

from frankenweb.routes import amazon


@pytest.fixture(autouse=True)
def amazon_quiet(monkeypatch):
    """No real pause between Amazon price calls and no price kept from another test."""
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(amazon, "_sleep", sleep)
    monkeypatch.setattr(amazon, "_answers", {})
    return slept
