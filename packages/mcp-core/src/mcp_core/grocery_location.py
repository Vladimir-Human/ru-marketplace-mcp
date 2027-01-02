"""Private grocery query targets and the deliberately smaller public evidence model."""

# START_MODULE_CONTRACT
# PURPOSE: Normalize one grocery location, separate requested selectors from evidence, and isolate concurrent clients.
# SCOPE: Region slugs, private zone references, native ids and paired coordinates. No geocoding, session access or I/O.
# DEPENDS: stdlib contextlib, contextvars, dataclasses, json, re; pydantic.
# LINKS: M-GROCERY-LOCATION; M-GROCERY-ZONES; M-COMPARE-GROCERY-LOCATION; R-GROCERY-LOCATION.zones; R-INPUT-TRUST; R-NO-FABRICATION.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# GROCERY_CAPABILITIES: Native selector or evidence boundary for each grocer.
# GroceryLocation / LocationEvidence: Immutable private target vs safe public facts.
# store_quote_warnings: Diagnose conflicting prices at native boundaries and prevent their cache admission.
# location_json / location_point / zone_label: Shared strict primitives for private targets and local rules.
# region_slug / store_token / normalize_location: Validate the entire request before selecting any source.
# current_location / use_location: Inherit one immutable target across bounded child tasks; always restore the caller.
# END_MODULE_MAP

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

# START_BLOCK_TARGETS
GROCERY_CAPABILITIES: dict[str, str] = {
    "vkusvill": "unreported",
    "globus": "observed_store",
    "magnit": "store_code",
    "lenta": "observed_region_store",
    "auchan": "merchant_id",
    "metro": "store_id",
    "pyaterochka": "browser_unreported",
    "perekrestok": "browser_unreported",
    "av": "browser_unreported",
    "dixy": "browser_unreported",
    "lavka": "coordinates_fixed_city",
    "yandex_eda": "coordinates_or_place_slug",
}
# The only city-specific selectors documented by these sources, not evidence for delivery or nearby stock.
MOSCOW_BRANCHES = {"auchan": "3", "metro": "10"}

Origin = Literal["connector", "default", "request"]
Point = tuple[float, float]


@dataclass(frozen=True, slots=True)
class GroceryLocation:
    """Not a response model: never serialize the point or use it as a checkout identifier."""

    origin: Origin = "connector"
    region: str = field(default="", repr=False)
    coordinates: Point | None = field(default=None, repr=False)
    stores: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    # Only an unbound request carries a label. Once resolved, keep just the authorized grocery routes.
    zone: str = field(default="", repr=False)
    zone_sources: frozenset[str] | None = field(default=None, repr=False)

    def store_for(self, source: str) -> str:
        return next((key for name, key in self.stores if name == source), "")

    def search_point(self, *, configured: Point, moscow: Point) -> Point:
        """Only Eda and Lavka have an existing public Moscow point and a coordinate search."""
        return self.coordinates or (moscow if self.region == "moscow" else configured)


class LocationEvidence(BaseModel):
    """Per-source evidence, not a destination, a delivery quote or a single-store coverage claim."""

    capability: str = Field(description="Native selector or observation available to this source.")
    origin: Origin = Field(description="Connector settings, common default, or request override.")
    status: Literal["observed", "selected", "unresolved", "mismatch", "partial"] = Field(
        description="Observed price context, selector only, missing/conflicting evidence or incomplete coverage."
    )
    price_scope: Literal["store", "region", "unknown"] = Field(
        default="unknown", description="Finest supported price scope. A request alone cannot establish a store."
    )
    selected_id: str = Field(
        default="", description="Native selector used, e.g. Auchan merchantId, not a checkout key."
    )
    region: str = Field(default="", description="Source-reported catalog region, never a requested address.")
    store_keys: list[str] = Field(
        default_factory=list, description="Observed checkout keys, including rejected conflicts; not shared coverage."
    )
    omitted_stores: int = Field(default=0, description="Additional store identifiers omitted from this summary.")
    delivery_available: bool | None = Field(
        default=None, description="Unknown unless separately established, not stock."
    )
    reason: str = Field(
        default="", description="Selection basis or reason the requested location could not be verified."
    )


# END_BLOCK_TARGETS
# START_BLOCK_NORMALIZATION
def store_quote_warnings(source: str, requested: str | int, quoted: Iterable[str | int | None]) -> list[str]:
    """Only compare ids in the same namespace. A missing quote does not prove agreement or conflict."""
    wrong = [str(i) for i, key in enumerate(quoted, 1) if key is not None and key != requested]
    if not wrong:
        return []
    rows = ", ".join(wrong)
    return [f"store_mismatch: {source} prices in native row(s) {rows} are not for the requested location"]


def region_slug(value: object) -> str:
    """Keep a native city slug only. Arbitrary browser text must not reach logs or a response."""
    if not isinstance(value, str) or not 2 <= len(value) <= 48:
        return ""
    return value if re.fullmatch(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z][A-Za-z0-9]*)*", value) else ""


def store_token(source: str, value: object) -> str:
    """Selectors/observations are source-local; do not coerce floats, bools or non-ASCII digits."""
    if source == "yandex_eda":
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{1,119}", value) else ""
    if type(value) is int and 0 < value < 10**12:
        value = str(value)
    if not isinstance(value, str):
        return ""
    if source == "magnit":
        return value if re.fullmatch(r"[0-9]{3,10}", value) and value.strip("0") else ""
    if source in ("metro", "auchan"):
        return value if re.fullmatch(r"[1-9][0-9]{0,4}", value) else ""
    if source in ("lenta", "globus"):
        return value if re.fullmatch(r"[1-9][0-9]{0,11}", value) else ""
    return ""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate location field")
    return result


def location_json(value: str) -> object:
    """Disallow duplicate keys at every depth and keep the raw input out of errors."""
    try:
        return json.loads(value, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise ValueError("location requires valid JSON with unique fields") from None


def zone_label(value: object) -> str:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,23}", value):
        return value.lower()
    raise ValueError("location.zone requires a short alphanumeric label, not an address")


def _region(value: object) -> str:
    if isinstance(value, str):
        name = value.strip(" ")
        if name.casefold() == "москва":
            return "moscow"
        if slug := region_slug(name):
            return slug.lower()
    raise ValueError("location requires a public region slug, not a street address")


def _coordinate(value: object, limit: int) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and -limit <= value <= limit:
        return float(value)
    raise ValueError("location needs both lat and lon as finite, in-range numbers")


def location_point(lat: object, lon: object) -> Point:
    return _coordinate(lat, 90), _coordinate(lon, 180)


# START_CONTRACT: normalize_location
# PURPOSE: An explicit location wholly replaces the common default. Never silently fall back on invalid input.
# INPUTS: Optional request; optional process setting (region slug or bounded JSON object).
# OUTPUTS: Immutable target or a static ValueError with no input text.
# SIDE_EFFECTS: None.
# END_CONTRACT: normalize_location
def normalize_location(value: object, *, default: str | None = None) -> GroceryLocation:
    if value is None and default is None:
        return GroceryLocation()
    origin: Origin = "default" if value is None else "request"
    if value is None:
        value = default
    if isinstance(value, str):
        if len(value) > 1024:
            raise ValueError("location exceeds the size limit")
        if not value.lstrip().startswith("{"):
            return GroceryLocation(origin=origin, region=_region(value))
        value = location_json(value)
    fields = {"region", "lat", "lon", "stores", "zone"}
    if not isinstance(value, dict) or not value or len(value) > len(fields) or value.keys() - fields:
        raise ValueError("location accepts only a region slug, zone, lat/lon and source-specific stores; no addresses")
    zone = zone_label(value["zone"]) if "zone" in value else ""
    region = _region(value["region"]) if "region" in value else ""
    point = None
    if "lat" in value or "lon" in value:
        point = location_point(value.get("lat"), value.get("lon"))
    stores: list[tuple[str, str]] = []
    if "stores" in value:
        raw = value["stores"]
        if not isinstance(raw, dict) or not 1 <= len(raw) <= len(GROCERY_CAPABILITIES):
            raise ValueError("location.stores requires a non-empty map of grocery source to store id")
        for source, selector in raw.items():
            key = store_token(source, selector)
            if not key:
                raise ValueError("location.stores has an unsupported source or invalid native id")
            stores.append((source, key))
    return GroceryLocation(origin=origin, region=region, coordinates=point, stores=tuple(sorted(stores)), zone=zone)


# END_BLOCK_NORMALIZATION
# START_BLOCK_REQUEST_SCOPE
_CONNECTOR_DEFAULT = GroceryLocation()
_CURRENT: ContextVar[GroceryLocation] = ContextVar("grocery_location", default=_CONNECTOR_DEFAULT)


def current_location() -> GroceryLocation:
    return _CURRENT.get()


@contextmanager
def use_location(location: GroceryLocation) -> Iterator[None]:
    if location.zone:
        raise ValueError("location.zone must be resolved before dispatch")
    token = _CURRENT.set(location)
    try:
        yield
    finally:
        _CURRENT.reset(token)


# END_BLOCK_REQUEST_SCOPE
