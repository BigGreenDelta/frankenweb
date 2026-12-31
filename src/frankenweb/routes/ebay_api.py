"""Read public eBay listings through the Browse API with an application token."""

import asyncio
import base64
import json
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from ..engines.base import EngineReply
from ..envelope import budget
from ..envelope.types import Block, ImageItem, Images, Table
from ..extraction import entries, facts
from ..logs import REDACTOR
from ..secrets import OpError, SessionLocked, TokenHolder
from . import _html
from .base import RouteContext, RouteResult

OAUTH_ENDPOINT = "https://api.ebay.com/identity/v1/oauth2/token"
BROWSE = "https://api.ebay.com/buy/browse/v1"
_KEY_ITEM = "eBay API (frankenweb)"
_KEY_VAULT = "web-sessions"
_MARKETPLACES = {"ebay.co.uk": "EBAY_GB", "ebay.com": "EBAY_US"}
_SEARCH_LIMIT = 50
# A failed key read (op timeout, quota) is retried after this, like the Thingiverse token.
_KEY_RETRY_S = 300

type JsonObject = dict[str, Any]


class ApiError(Exception):
    """A fixed message safe to show in a warning or attempt."""


_CURRENCIES = {"EBAY_GB": "GBP", "EBAY_US": "USD"}
_COUNTRIES = {"EBAY_GB": "GB", "EBAY_US": "US"}
_MAX_PAGE_SIZE = 200
# Browse rejects offset + limit above this.
_MAX_RESULTS = 10_000
# eBay _sop codes with a Browse sort equivalent. 12 is Best Match, the Browse default.
_SORTS = {"15": "price", "16": "-price", "10": "newlyListed", "1": "endingSoonest", "12": ""}
# eBay condition IDs, the same numbers Browse accepts in conditionIds.
_CONDITIONS = frozenset(
    {"1000", "1500", "1750", "2000", "2010", "2020", "2030", "2500", "2750", "3000"}
    | {"4000", "5000", "6000", "7000"}
)
# Attribution and history parameters that do not change the results.
_NOISE = frozenset(
    {"_from", "_trksid", "_trkparms", "_fsrp", "rt", "_odkw", "_osacat", "hash", "mkevt"}
    | {"mkcid", "mkrid", "campid", "customid", "toolid", "siteid"}
)


def query(url: str) -> dict[str, list[str]]:
    try:
        return parse_qs(urlsplit(url).query, max_num_fields=128)
    except ValueError:
        return {}


def marketplace(url: str) -> str:
    return _MARKETPLACES.get((urlsplit(url).hostname or "").removeprefix("www."), "")


def _price_filter(low: str, high: str, currency: str) -> str | None:
    bounds = []
    for bound in (low, high):
        if bound and not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", bound):
            return None
        bounds.append(bound)
    if not any(bounds):
        return ""
    low, high = bounds
    span = low if not high else f"{low}..{high}"
    return f"price:[{span}],priceCurrency:{currency}"


def search_params(params: dict[str, list[str]], site: str) -> dict[str, str] | None:
    """Map an eBay search URL to Browse search parameters, or None when it cannot map cleanly.

    None leaves the URL to the saved-session path, so a filter Browse cannot express is
    never silently dropped.
    """
    if site not in _CURRENCIES or any(len(values) != 1 for values in params.values()):
        return None
    value = {key: values[0].strip() for key, values in params.items() if key not in _NOISE}
    keywords = value.pop("_nkw", "")
    if not keywords:
        return None
    result = {"q": keywords}
    filters = []
    page_size = _SEARCH_LIMIT
    if (size := value.pop("_ipg", "")) and not size.isdigit():
        return None
    if size:
        page_size = min(max(int(size), 1), _MAX_PAGE_SIZE)
    result["limit"] = str(page_size)
    if page := value.pop("_pgn", ""):
        if not re.fullmatch(r"[1-9][0-9]{0,4}", page):
            return None
        offset = (int(page) - 1) * page_size
        if offset + page_size > _MAX_RESULTS:
            return None
        if offset:
            result["offset"] = str(offset)
    if category := value.pop("_sacat", ""):
        if not re.fullmatch(r"[0-9]{1,10}", category):
            return None
        if category != "0":
            result["category_ids"] = category
    if (sop := value.pop("_sop", "")) and sop not in _SORTS:
        return None
    if sort := _SORTS.get(sop, ""):
        result["sort"] = sort
    options = []
    for key, option in (("LH_BIN", "FIXED_PRICE"), ("LH_Auction", "AUCTION")):
        flag = value.pop(key, "0")
        if flag not in ("0", "1"):
            return None
        if flag == "1":
            options.append(option)
    if options:
        filters.append("buyingOptions:{" + "|".join(sorted(options)) + "}")
    if conditions := value.pop("LH_ItemCondition", ""):
        codes = conditions.split("|")
        if not set(codes) <= _CONDITIONS:
            return None
        filters.append("conditionIds:{" + "|".join(dict.fromkeys(codes)) + "}")
    price = _price_filter(value.pop("_udlo", ""), value.pop("_udhi", ""), _CURRENCIES[site])
    if price is None:
        return None
    if price:
        filters.append(price)
    # 1 is the marketplace's home country and 2 is worldwide, the Browse default.
    location = value.pop("LH_PrefLoc", "2")
    if location not in ("1", "2"):
        return None
    if location == "1":
        filters.append(f"itemLocationCountry:{_COUNTRIES[site]}")
    # 0 searches titles only, the only search Browse runs.
    if value.pop("LH_TitleDesc", "0") != "0":
        return None
    if value:
        # Sold and completed searches land here too: Browse only returns active listings.
        return None
    if filters:
        result["filter"] = ",".join(filters)
    return result


def _object(value: object) -> JsonObject:
    return value if isinstance(value, dict) else {}


def _objects(value: object) -> list[JsonObject]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _text(value: object) -> str:
    if isinstance(value, str):
        return " ".join(value.split())
    return str(value) if type(value) in (int, float) else ""


def _price(value: object) -> str:
    amount = _object(value)
    return " ".join(filter(None, (_text(amount.get("currency")), _text(amount.get("value")))))


def _amount(item: JsonObject) -> str:
    price = _price(item.get("price"))
    if price:
        return price
    bid = _price(item.get("currentBidPrice"))
    return f"{bid} (current bid)" if bid else ""


def _public_link(value: object) -> str:
    if not isinstance(value, str) or re.search(r"[\s<>\x00-\x1f\x7f]", value):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme == "https" and parts.hostname and not (parts.username or parts.password):
            return value
    except ValueError:
        pass
    return ""


def _item_link(value: object) -> str:
    if not (url := _public_link(value)):
        return ""
    parts = urlsplit(url)
    if parts.netloc.lower().removeprefix("www.") not in _MARKETPLACES:
        return ""
    # Keep a selected variation while dropping search and attribution tracking.
    variation = query(url).get("var", [""])[0]
    params = urlencode({"var": variation}) if re.fullmatch(r"[0-9]{1,20}", variation) else ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path.replace("|", "%7C"), params, ""))


def _cell(value: str) -> str:
    return re.sub(r"([\\`*_[\]<>|])", r"\\\1", value)


def _table(lines: list[str], table: Table) -> None:
    lines.extend(["", f"## {table.caption}", ""])
    lines.append("| " + " | ".join(table.columns) + " |")
    lines.append("| " + " | ".join("---" for _ in table.columns) + " |")
    lines.extend("| " + " | ".join(row) + " |" for row in table.rows)


def _shipping(item: JsonObject) -> list[str]:
    options = []
    for option in _objects(item.get("shippingOptions")):
        service = _text(option.get("shippingServiceCode")) or _text(option.get("type"))
        cost = _price(option.get("shippingCost"))
        cost_type = _text(option.get("shippingCostType"))
        days = [
            _text(option.get(key))
            for key in ("minEstimatedDeliveryDate", "maxEstimatedDeliveryDate")
        ]
        dates = " to ".join(dict.fromkeys(day[:10] for day in days if day))
        detail = ", ".join(filter(None, (service, cost or cost_type, dates)))
        if detail and detail not in options:
            options.append(detail)
    return options


def _specifics(item: JsonObject) -> list[tuple[str, str]]:
    return [
        (name, value)
        for pair in _objects(item.get("localizedAspects"))
        if (name := _text(pair.get("name"))) and (value := _text(pair.get("value")))
    ]


def _return_terms(value: object) -> str:
    terms = _object(value)
    accepted = terms.get("returnsAccepted")
    if accepted is False:
        return "Returns excluded"
    if accepted is not True:
        return ""
    period = _object(terms.get("returnPeriod"))
    within = " ".join(filter(None, (_text(period.get("value")), _text(period.get("unit")).lower())))
    paid_by = _text(terms.get("returnShippingCostPayer"))
    details = (
        "Returns accepted",
        within,
        f"return shipping paid by {paid_by.lower()}" if paid_by else "",
    )
    return ", ".join(filter(None, details))


def _images(items: Iterable[JsonObject]) -> list[ImageItem]:
    images = {}
    for item in items:
        for image in [_object(item.get("image")), *_objects(item.get("additionalImages"))]:
            if src := _public_link(image.get("imageUrl")):
                images[src] = ImageItem(src)
    return list(images.values())


def _description(item: JsonObject, group: JsonObject, url: str) -> str:
    description = item.get("description")
    if not isinstance(description, str) or not description:
        common = next(
            (
                entry.get("description")
                for entry in _objects(group.get("commonDescriptions"))
                if item.get("itemId") in (entry.get("itemIds") or [])
            ),
            "",
        )
        description = common or item.get("shortDescription")
    return _html.to_markdown(description, url) if isinstance(description, str) else ""


def _variations(items: list[JsonObject], selected: JsonObject) -> Table:
    # Only show differing specifics as variation names. Shared ones have their own table.
    aspects = [dict(_specifics(item)) for item in items]
    keys = dict.fromkeys(key for keys in aspects for key in keys)
    differing = [key for key in keys if len({fields.get(key) for fields in aspects}) > 1]
    rows = []
    for item, fields in zip(items, aspects, strict=True):
        label = ", ".join(f"{key} = {fields[key]}" for key in differing if key in fields)
        label = label or _text(item.get("title")) or _text(item.get("itemId"))
        if item.get("itemId") and item.get("itemId") == selected.get("itemId"):
            label += " (shown above)"
        rows.append([_cell(label), _cell(_amount(item)), _cell(_text(item.get("condition")))])
    return Table("Variations", ["Variation", "Price", "Condition"], rows)


def _price_range(items: list[JsonObject]) -> str:
    prices = [_object(item.get("price")) for item in items]
    currencies = {_text(price.get("currency")) for price in prices}
    try:
        values = sorted(float(_text(price.get("value"))) for price in prices)
    except ValueError:
        return ""
    if len(currencies) != 1 or not values:
        return ""
    currency = currencies.pop()
    low, high = (f"{value:.2f}" for value in (values[0], values[-1]))
    return f"{currency} {low}" if low == high else f"{currency} {low} to {currency} {high}"


def _unavailable(ctx: RouteContext, variation: str) -> RouteResult:
    subject = "Item or selected variation" if variation else "Item"
    return RouteResult(
        "final",
        ctx.fetcher_id,
        reason=f"{subject} unavailable through the eBay Browse API (HTTP 404)",
        no_cache=True,
    )


def _listing(
    ctx: RouteContext, item: JsonObject, group: JsonObject, *, selected: bool = True
) -> RouteResult:
    items = _objects(group.get("items"))
    # No variation in the URL: the headline is one child of the group, so say which.
    first = not selected and len(items) > 1
    title = _text(item.get("title"))
    if not title:
        raise ApiError("eBay Browse API returned an item without a title")
    seller = _object(item.get("seller"))
    score = _text(seller.get("feedbackScore"))
    percent = _text(seller.get("feedbackPercentage"))
    feedback = ", ".join(
        filter(
            None, (f"{percent}% positive" if percent else "", f"{score} feedback" if score else "")
        )
    )
    seller_name = _text(seller.get("username"))
    seller_line = " ".join(filter(None, (seller_name, f"({feedback})" if feedback else "")))
    location = _object(item.get("itemLocation"))
    details = (
        ("Price range", _price_range(items) if first else ""),
        ("Price (first variation)" if first else "Price", _amount(item)),
        ("Condition", _text(item.get("condition"))),
        ("Seller", seller_line),
        (
            "Item location",
            ", ".join(
                filter(
                    None,
                    (_text(location.get(key)) for key in ("city", "stateOrProvince", "country")),
                )
            ),
        ),
        ("Returns", _return_terms(item.get("returnTerms"))),
    )
    lines = [f"# {_cell(title)}", ""]
    lines.extend(f"- {key}: {_cell(value)}" for key, value in details if value)
    lines.extend(f"- Shipping: {_cell(option)}" for option in _shipping(item))
    if first:
        lines.append(
            f"- No variation selected: price, condition and specifics are for the first of "
            f"{len(items)} variations"
        )
    blocks: list[Block] = []
    if specifics := _specifics(item):
        caption = "Item specifics (first variation)" if first else "Item specifics"
        table = Table(caption, ["Specific", "Value"], [[_cell(k), _cell(v)] for k, v in specifics])
        _table(lines, table)
        blocks.append(table)
    if items:
        table = _variations(items, item)
        _table(lines, table)
        blocks.append(table)
    if description := _description(item, group, ctx.url):
        lines.extend(["", "## Description", "", description])
    if images := _images([item, *items]):
        lines.extend(["", "## Images", "", *(f"![](<{image.src}>)" for image in images)])
        blocks.append(Images(images))
    price = _object(item.get("price"))
    amount, currency = _text(price.get("value")), _text(price.get("currency"))
    # Without a selected variation the price is the first one's, not the listing's.
    if first or not (re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", amount) and currency):
        amount = currency = ""
    return RouteResult(
        "ok",
        ctx.fetcher_id,
        title,
        "\n".join(lines),
        blocks,
        final_url=ctx.url,
        evidence=facts(
            identity=title,
            variant=_text(item.get("itemId")).rpartition("|")[2] if selected else None,
            price=amount,
            currency=currency,
            seller=seller_name,
            delivery="; ".join(_shipping(item)),
        ),
    )


def _search(ctx: RouteContext, data: JsonObject, params: dict[str, str]) -> RouteResult:
    total = data.get("total")
    if type(total) is not int or total < 0:
        raise ApiError("eBay Browse API returned no search total")
    offset = int(params.get("offset", "0"))
    rows = []
    found = []
    for item in _objects(data.get("itemSummaries"))[: int(params["limit"])]:
        if not (title := _text(item.get("title"))):
            continue
        link = _item_link(item.get("itemWebUrl"))
        found.append((title, link))
        rows.append(
            [
                _cell(title),
                _cell(_amount(item)),
                _cell(_text(item.get("condition"))),
                _cell("; ".join(_shipping(item))),
                f"[View item](<{link}>)" if link else "",
            ]
        )
    if total and not rows:
        raise ApiError("eBay Browse API returned no readable search results")
    title = f"eBay search results for {params['q']}"
    partial = bool(data.get("next")) or offset > 0 or len(rows) < total
    if offset and rows:
        count = f"Showing results {offset + 1} to {offset + len(rows)} of {total}"
    elif partial:
        count = f"Showing {len(rows)} of {total} results"
    else:
        count = f"{total} results"
    lines = [f"# {_cell(title)}", "", f"{count}."]
    applied = [
        f"{key}={params[key]}" for key in ("category_ids", "sort", "filter") if key in params
    ]
    if applied:
        lines.extend(["", f"Browse search: {_cell('; '.join(applied))}"])
    blocks: list[Block] = []
    if rows:
        table = Table("Results", ["Title", "Price", "Condition", "Shipping", "Link"], rows)
        _table(lines, table)
        blocks.append(table)
    return RouteResult(
        "partial" if partial else "ok",
        ctx.fetcher_id,
        title,
        "\n".join(lines),
        blocks,
        warnings=["eBay Browse API search results are partial"] if partial else [],
        final_url=ctx.url,
        evidence=facts(entries=entries(found), total=total),
    )


def _json(reply: EngineReply, clean: Callable[[str], str]) -> JsonObject:
    try:
        return _object(json.loads(clean(reply.raw.decode()) if reply.raw else "{}"))
    except UnicodeError, ValueError:
        return {}


def _keys(tokens: TokenHolder) -> tuple[str, str]:
    try:
        # By ID: op cannot look up a title with parentheses through Connect.
        found = tokens.item_id(_KEY_VAULT, _KEY_ITEM)
        if found is None:
            return "", ""
        vault_id, item_id = found
        item = _object(
            json.loads(
                tokens.run_op(["item", "get", item_id, "--vault", vault_id, "--format", "json"])
            )
        )
        fields = {
            field.get("id"): field.get("value")
            for field in _objects(item.get("fields"))
            if field.get("id") in ("username", "credential")
        }
        app_id, cert_id = fields.get("username"), fields.get("credential")
        if (
            isinstance(app_id, str)
            and isinstance(cert_id, str)
            and app_id.isascii()
            and cert_id.isascii()
        ):
            return app_id.strip(), cert_id.strip()
    except OpError, SessionLocked, OSError, ValueError:
        return "", ""
    return "", ""


@dataclass
class _Application:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    keys: asyncio.Task[tuple[str, str, float]] | None = field(default=None, repr=False)
    token: str = field(default="", repr=False)
    expires: float = 0.0


class EbayApi:
    def __init__(self, tokens: TokenHolder, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._tokens = tokens
        self._clock = clock
        self._app = _Application()
        tokens.on_change(self._reset)

    def _reset(self) -> None:
        self._app = _Application()

    async def _load_keys(self) -> tuple[str, str, float]:
        try:
            app_id, cert_id = await asyncio.to_thread(_keys, self._tokens)
        except Exception:  # noqa: BLE001 - treat any reader failure as an empty read
            app_id, cert_id = "", ""
        retry_at = float("inf") if app_id and cert_id else self._clock() + _KEY_RETRY_S
        return app_id, cert_id, retry_at

    def _check_current(self, app: _Application) -> None:
        if app is not self._app:
            raise ApiError("eBay API credentials changed during the request")

    async def _token(self, ctx: RouteContext, app: _Application) -> str:
        async with app.lock:
            self._check_current(app)
            if app.token and self._clock() < app.expires:
                return app.token
            task = app.keys
            if (
                task is None
                or task.cancelled()
                or (task.done() and self._clock() >= task.result()[2])
            ):
                task = app.keys = asyncio.create_task(self._load_keys())
            app_id, cert_id, retry_at = await asyncio.shield(task)
            self._check_current(app)
            if not app_id or not cert_id:
                left = max(1, round(retry_at - self._clock()))
                raise ApiError(
                    "eBay API credentials are missing or unreadable in 1Password, "
                    f"retry in {left} s"
                )
            basic = base64.b64encode(f"{app_id}:{cert_id}".encode("ascii")).decode("ascii")
            secrets = [
                {"name": "Authorization", "value": value} for value in (app_id, cert_id, basic)
            ]
            with REDACTOR.protect(secrets):
                reply = await ctx.post_form(
                    OAUTH_ENDPOINT,
                    {
                        "grant_type": "client_credentials",
                        "scope": "https://api.ebay.com/oauth/api_scope",
                    },
                    headers={
                        "Authorization": f"Basic {basic}",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                )
            self._check_current(app)
            data = _json(reply, lambda value: value)
            status = reply.http_status
            if data.get("error") == "invalid_client":
                error = "invalid_client"
                if data.get("error_description") == "client authentication failed":
                    error += " / client authentication failed"
                raise ApiError(
                    f"eBay OAuth rejected the application credentials (HTTP {status}, {error})"
                )
            if status == 401:
                raise ApiError(f"eBay OAuth rejected the application credentials (HTTP {status})")
            if status != 200:
                raise ApiError(
                    f"eBay OAuth returned HTTP {status}" if status else "eBay OAuth request failed"
                )
            token, ttl = data.get("access_token"), data.get("expires_in")
            if (
                not isinstance(token, str)
                or not re.fullmatch(r"[!-~]+", token)
                or type(ttl) is not int
                or ttl <= 0
            ):
                raise ApiError("eBay OAuth returned an invalid token response")
            app.token = token
            app.expires = self._clock() + ttl
            return token

    async def _browse(
        self, ctx: RouteContext, app: _Application, token: str, path: str, params: dict[str, str]
    ) -> tuple[EngineReply, JsonObject]:
        self._check_current(app)
        with REDACTOR.protect([{"name": "Authorization", "value": token}]) as clean:
            reply = await ctx.get(
                f"{BROWSE}{path}?{urlencode(params)}",
                raw=True,
                follow_redirects=False,
                user_agent="frankenweb",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-EBAY-C-MARKETPLACE-ID": marketplace(ctx.url),
                },
            )
            data = _json(reply, clean)
        self._check_current(app)
        if reply.http_status == 401 and app.token == token:
            app.token = ""
        return reply, data

    @staticmethod
    def _check_reply(reply: EngineReply, data: JsonObject) -> None:
        status = reply.http_status
        if status != 200:
            raise ApiError(
                f"eBay Browse API returned HTTP {status}"
                if status
                else "eBay Browse API request failed"
            )
        if not data or data.get("errors"):
            raise ApiError("eBay Browse API returned an unexpected response")

    async def _item(
        self, ctx: RouteContext, app: _Application, token: str, item_id: str, variation: str
    ) -> RouteResult:
        params = {"legacy_item_id": item_id}
        if variation:
            params["legacy_variation_id"] = variation
        reply, item = await self._browse(ctx, app, token, "/item/get_item_by_legacy_id", params)
        if variation and reply.http_status == 404:
            return _unavailable(ctx, variation)
        group_id = _text(_object(item.get("primaryItemGroup")).get("itemGroupId"))
        # A bare legacy ID can identify a group without selecting any child.
        if not variation and reply.http_status in (400, 404):
            group_id = item_id
        group = {}
        if group_id:
            group_reply, group = await self._browse(
                ctx, app, token, "/item/get_items_by_item_group", {"item_group_id": group_id}
            )
            if group_reply.http_status == 404 and reply.http_status in (400, 404):
                return _unavailable(ctx, variation)
            self._check_reply(group_reply, group)
            items = _objects(group.get("items"))
            if not items:
                raise ApiError("eBay Browse API returned an empty variation group")
            if reply.http_status != 200:
                item = items[0]
        else:
            self._check_reply(reply, item)
        return _listing(ctx, item, group, selected=bool(variation))

    async def run(
        self, ctx: RouteContext, item_id: str, search: dict[str, str] | None, variation: str
    ) -> RouteResult:
        app = self._app
        try:
            if ctx.fetcher is None:
                raise ApiError("eBay Browse API needs the HTTP engine")
            if not self._tokens.loaded:
                raise ApiError("eBay API credentials unavailable: no 1Password session is loaded")
            token = await self._token(ctx, app)
            if item_id:
                return await self._item(ctx, app, token, item_id, variation)
            if not search:
                raise ApiError("eBay search URL has no Browse equivalent")
            reply, data = await self._browse(ctx, app, token, "/item_summary/search", search)
            self._check_reply(reply, data)
            return _search(ctx, data, search)
        except budget.LimitExceeded:
            reason = "eBay API response exceeded the size limit"
        except ApiError as exc:
            reason = str(exc)
        return RouteResult(
            "failed", ctx.fetcher_id, reason=reason, warnings=[reason], no_cache=True
        )
