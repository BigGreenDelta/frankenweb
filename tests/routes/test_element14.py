import pytest

from frankenweb.routes.element14 import request_params


@pytest.mark.parametrize("host", ["cpc.farnell.com", "uk.farnell.com"])
@pytest.mark.parametrize("path", ["/search", "/w/search"])
def test_search(host: str, path: str) -> None:
    params, warnings = request_params(
        f"https://{host}{path}?st=24V+heater&page=3&pageSize=10&brand=example"
    )
    assert params["storeInfo.id"] == host
    assert params["term"] == "any:24V heater"
    assert params["resultsSettings.offset"] == "20"
    assert params["resultsSettings.numberOfResults"] == "10"
    assert warnings == ["Unsupported filter ignored: brand"]


def test_product() -> None:
    params, warnings = request_params("https://cpc.farnell.com/fuses/dp/FF01234/")
    assert params["term"] == "id:FF01234"
    assert not warnings
