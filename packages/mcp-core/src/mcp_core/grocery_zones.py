"""Resolve operator-declared coverage locally. A matching rule supplies selectors, not delivery evidence."""

# START_MODULE_CONTRACT
# PURPOSE: Choose one unambiguous set of native grocery routes by private label or exact coordinate.
# SCOPE: Bounded in-memory configuration and pure validation. No I/O, proximity guesses, addresses or session state.
# DEPENDS: mcp_core.grocery_location; stdlib dataclasses.
# LINKS: M-GROCERY-ZONES; M-GROCERY-LOCATION; R-GROCERY-LOCATION.zones; R-GROCERY-LOCATION.privacy.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _Area: Closed geographic rectangle with explicit destinations and optional anchor point.
# _area / _rules: Validate every rule, rejecting duplicate names, invalid routes and overlap including shared edges.
# resolve_zone: Resolve a label or point exactly once and discard all private lookup metadata before binding.
# END_MODULE_MAP

from __future__ import annotations

from dataclasses import dataclass

from mcp_core.grocery_location import (
    MOSCOW_BRANCHES,
    GroceryLocation,
    Point,
    location_json,
    location_point,
    normalize_location,
    zone_label,
)

_MAX_BYTES = 16 * 1024
_MAX_AREAS = 32
_POINT_SOURCES = frozenset({"lavka", "yandex_eda"})


# START_BLOCK_AREA_VALIDATION
@dataclass(frozen=True, slots=True, repr=False)
class _Area:
    south: float
    west: float
    north: float
    east: float
    target: GroceryLocation
    sources: frozenset[str]

    def contains(self, point: Point) -> bool:
        lat, lon = point
        return self.south <= lat <= self.north and self.west <= lon <= self.east

    def intersects(self, other: _Area) -> bool:
        return (
            self.south <= other.north
            and other.south <= self.north
            and self.west <= other.east
            and other.west <= self.east
        )


def _area(value: object) -> _Area:
    if not isinstance(value, dict) or value.keys() - {"bounds", "region", "lat", "lon", "stores", "point_sources"}:
        raise ValueError("invalid location rule")
    bounds = value.get("bounds")
    if not isinstance(bounds, list) or len(bounds) != 4:
        raise ValueError("invalid location bounds")
    south, west = location_point(bounds[0], bounds[1])
    north, east = location_point(bounds[2], bounds[3])
    if not (south < north and west < east):
        raise ValueError("empty or inverted location bounds")

    fields = {key: value[key] for key in ("region", "lat", "lon", "stores") if key in value}
    target = normalize_location(fields or None)
    sources = {source for source, _ in target.stores}
    if "point_sources" in value:
        routes = value["point_sources"]
        if not isinstance(routes, list) or not 1 <= len(routes) <= len(_POINT_SOURCES):
            raise ValueError("invalid location point routes")
        for name in routes:
            if not isinstance(name, str) or name not in _POINT_SOURCES or name in sources:
                raise ValueError("unsupported or duplicate location route")
            sources.add(name)
    if not sources:
        raise ValueError("empty location routing rule")
    if (
        target.region
        and target.region != "moscow"
        and ("lavka" in sources or any(MOSCOW_BRANCHES.get(source) == key for source, key in target.stores))
    ):
        raise ValueError("location rule conflicts with a known catalog city")
    area = _Area(south, west, north, east, target, frozenset(sources))
    if target.coordinates and not area.contains(target.coordinates):
        raise ValueError("location anchor outside bounds")
    return area


def _rules(raw: str) -> dict[str, _Area]:
    if len(raw) > _MAX_BYTES or len(raw.encode("utf-8")) > _MAX_BYTES:
        raise ValueError("location configuration too large")
    data = location_json(raw)
    if not isinstance(data, dict) or not 1 <= len(data) <= _MAX_AREAS:
        raise ValueError("invalid location area count")
    rules: dict[str, _Area] = {}
    for name, value in data.items():
        label = zone_label(name)
        area = _area(value)
        if label in rules or any(area.intersects(other) for other in rules.values()):
            raise ValueError("ambiguous location rules")
        rules[label] = area
    return rules


# END_BLOCK_AREA_VALIDATION
# START_CONTRACT: resolve_zone
# INPUTS: Normalized caller/default target and optional local JSON supplied by the environment binding.
# OUTPUTS: Unchanged ordinary target, a label-free source allowlist and selection, or a non-echoing ValueError.
# SIDE_EFFECTS: None. A configured destination does not promote a store id or delivery status.
# END_CONTRACT: resolve_zone
def resolve_zone(target: GroceryLocation, raw: str | None) -> GroceryLocation:
    point = target.coordinates
    if not target.zone and (raw is None or point is None):
        return target
    if raw is None:
        raise ValueError("location.zone requires local configuration")
    try:
        rules = _rules(raw)
    except ValueError:
        raise ValueError("invalid local location zones: check limits, selectors and non-overlapping bounds") from None
    if target.zone:
        area = rules.get(target.zone)
    else:
        area = next((rule for rule in rules.values() if point and rule.contains(point)), None)
    if area is None or (point and not area.contains(point)):
        raise ValueError("location does not match a configured zone")
    rule = area.target
    if (target.region and target.region != rule.region) or any(
        rule.store_for(source) != selector for source, selector in target.stores
    ):
        raise ValueError("location conflicts with configured zone selectors")
    # Keep the exact input even when the caller also named the area. Never derive its midpoint or use a city default.
    point = point or rule.coordinates
    if not point and area.sources & _POINT_SOURCES:
        raise ValueError("location requires an in-zone point for coordinate routes")
    return GroceryLocation(
        origin=target.origin, region=rule.region, coordinates=point, stores=rule.stores, zone_sources=area.sources
    )
