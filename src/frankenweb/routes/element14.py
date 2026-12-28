"""CPC and Farnell UK via the element14 Product Search API."""

import re
from urllib.parse import parse_qs, unquote, urlsplit

SHOPS = {"cpc.farnell.com": "CPC", "uk.farnell.com": "Farnell UK"}
ENDPOINT = "https://api.element14.com/catalog/products"


def request_params(url: str) -> tuple[dict[str, str], list[str]]:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host not in SHOPS:
        raise ValueError("Unsupported element14 store")
    params = {
        "storeInfo.id": host,
        "versionNumber": "1.4",
        "callInfo.responseDataFormat": "json",
        "resultsSettings.responseGroup": "large",
    }
    query = parse_qs(parts.query, keep_blank_values=True)
    path = unquote(parts.path.rstrip("/"))
    if match := re.search(r"/dp/([A-Za-z0-9._-]+)$", path):
        params["term"] = "id:" + match[1]
    elif path in {"/search", "/w/search"} and (words := query.get("st", [""])[0].strip()):
        params["term"] = "any:" + words
        if len(query["st"]) == 1:
            del query["st"]

        def number(names: tuple[str, ...], default: int) -> int:
            for name in names:
                if name in query and len(query[name]) == 1:
                    value = query[name][0]
                    if re.fullmatch(r"[1-9][0-9]{0,5}", value):
                        del query[name]
                        return int(value)
            return default

        page = number(("page", "pageNumber", "pg"), 1)
        size = number(("pageSize", "page-size", "pagesize", "resultsPerPage", "ps"), 25)
        params["resultsSettings.offset"] = str((page - 1) * size)
        params["resultsSettings.numberOfResults"] = str(size)
    else:
        raise ValueError("element14 cannot list categories. Use a search URL like /search?st=fuse")
    return params, [f"Unsupported filter ignored: {name}" for name in query]
