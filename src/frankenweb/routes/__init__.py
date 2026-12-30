"""Site routes (plan section 9): one module per site, matched by [[site]] rules.

ROUTES maps the route name a [[site]] rule gives to the route's class. The runner
(chains.Runner) calls a route before the chain for the URLs its site rule matches.
"""

from ..secrets import TokenHolder
from .aliexpress import AliExpressRoute
from .aliexpress_search import AliExpressSearchRoute
from .amazon import AmazonRoute
from .amazon_search import AmazonSearchRoute
from .autotrader import AutotraderRoute
from .base import (
    Enricher,
    Route,
    RouteContext,
    RouteResult,
    Session,
    SessionError,
    SessionStore,
)
from .cex import CexApiRoute, CexSearchRoute
from .drive import DriveHonestJohnRoute
from .dvla import DvlaAuctionRoute, DvlaPlatesRoute
from .ebay import EbayRoute
from .element14 import Element14Route
from .group1 import Group1Route
from .gumtree import GumtreeSearchRoute
from .hetzner import HetznerPricingRoute
from .makerworld import MakerWorldRoute
from .plates import AbsoluteRegRoute, CarRegRoute, NationalNumbersRoute, Plates4LessRoute
from .pricespy import PriceSpyRoute
from .printables import PrintablesRoute
from .reddit import RedditRoute
from .thingiverse import ThingiverseRoute

ROUTES: dict[str, type[Route]] = {
    AmazonRoute.name: AmazonRoute,
    AmazonSearchRoute.name: AmazonSearchRoute,
    AutotraderRoute.name: AutotraderRoute,
    DriveHonestJohnRoute.name: DriveHonestJohnRoute,
    DvlaPlatesRoute.name: DvlaPlatesRoute,
    DvlaAuctionRoute.name: DvlaAuctionRoute,
    AliExpressRoute.name: AliExpressRoute,
    AliExpressSearchRoute.name: AliExpressSearchRoute,
    EbayRoute.name: EbayRoute,
    Element14Route.name: Element14Route,
    Group1Route.name: Group1Route,
    GumtreeSearchRoute.name: GumtreeSearchRoute,
    PriceSpyRoute.name: PriceSpyRoute,
    CexApiRoute.name: CexApiRoute,
    CexSearchRoute.name: CexSearchRoute,
    HetznerPricingRoute.name: HetznerPricingRoute,
    MakerWorldRoute.name: MakerWorldRoute,
    Plates4LessRoute.name: Plates4LessRoute,
    NationalNumbersRoute.name: NationalNumbersRoute,
    AbsoluteRegRoute.name: AbsoluteRegRoute,
    CarRegRoute.name: CarRegRoute,
    PrintablesRoute.name: PrintablesRoute,
    ThingiverseRoute.name: ThingiverseRoute,
    RedditRoute.name: RedditRoute,
}
NAMES = frozenset(ROUTES)


def load(tokens: TokenHolder | None = None) -> dict[str, Route]:
    """One instance of every route, by name."""
    routes = {name: cls() for name, cls in ROUTES.items()}
    if tokens is not None:
        routes[EbayRoute.name] = EbayRoute(tokens)
        routes[Element14Route.name] = Element14Route(tokens)
        routes[ThingiverseRoute.name] = ThingiverseRoute(tokens)
    return routes


__all__ = [
    "NAMES",
    "ROUTES",
    "Enricher",
    "Route",
    "RouteContext",
    "RouteResult",
    "Session",
    "SessionError",
    "SessionStore",
    "load",
]
