"""Request-local grocery routing, native checkout evidence and basket summaries."""

# START_MODULE_CONTRACT
# PURPOSE: Dispatch only supported grocery selections. Do not rank known conflicts or invent delivery coverage.
# KEYWORDS: unreported store, routing slug, quoted branch
# SCOPE: One existing native listing call per selected source, inside the existing timeout and basket gates.
# DEPENDS: mcp_core.grocery_location, grocery_zones, errors, resilience; compare_connector.isolation; compare_connector.adapt, models_output; stdlib os, contextlib.
# LINKS: M-COMPARE-GROCERY-LOCATION; M-ADAPTERS-GROCERY; M-GROCERY-LOCATION; M-GROCERY-ZONES; R-GROCERY-LOCATION.zones; R-COMPARE-BASKET.store; R-GROCERY-LOCATION.evidence; R-YANDEX-EDA-CONNECTOR.hosts-and-identity; R-GROCERY-WATCH.identity.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# grocery_location: Resolve optional local zone rules once before binding a price or basket target.
# _selection / _arguments / card_arguments: Reject unsupported targets before I/O; never write to browser or connector settings.
# card_check_location / located_card: Keep independent card checks scoped to the same catalog.
# quoted_eda_place: Never promote a routing-only slug after public card serialization.
# _store_key / _located_rows: Keep observed stores distinct from selectors, including explicit Eda menu routes.
# located_search / location_evidence: Carry evidence through isolation; missing replies do not acquire a store.
# basket_locations: Summarize independent observations, not a claim of single-store checkout.
# END_MODULE_MAP

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from mcp_core.errors import BadRequestError, raise_tool_error
from mcp_core.grocery_location import (
    GROCERY_CAPABILITIES,
    MOSCOW_BRANCHES,
    GroceryLocation,
    LocationEvidence,
    current_location,
    normalize_location,
    region_slug,
    store_token,
    use_location,
)
from mcp_core.grocery_zones import resolve_zone
from mcp_core.resilience import bound_warnings

from compare_connector.adapt import SOURCE_WARNING_LIMIT, OfferBatch
from compare_connector.isolation import begin_normalization
from compare_connector.models_output import MarketOffer, SourceOutcome

# START_BLOCK_ROUTING
_MAX_SUMMARY_STORES = 20


@contextmanager
def grocery_location(location: str | dict[str, Any] | None = None) -> Iterator[GroceryLocation]:
    """Bind before creating tasks. A bad location never enters the query body; body exceptions propagate unchanged."""
    try:
        target = normalize_location(location, default=os.environ.get("COMPARE_GROCERY_LOCATION"))
        target = resolve_zone(target, os.environ.get("COMPARE_GROCERY_ZONES"))
    except ValueError as exc:
        raise_tool_error(BadRequestError(str(exc)))
    with use_location(target):
        yield target


def _selection(source: str, target: GroceryLocation) -> tuple[str, str]:
    """Return a selector/guard and any reason to skip this source, never another city as fallback."""
    # A configured area is an allowlist, not permission to send its point to every coordinate-aware source.
    if target.zone_sources is not None and source not in target.zone_sources:
        return "", "source_unlisted"
    if target.origin == "connector":
        return "", ""
    key = target.store_for(source)
    if source == "lavka" and target.region and target.region != "moscow":
        return "", "fixed_city_213_conflict"
    if source in ("yandex_eda", "lavka"):
        if target.coordinates or target.region == "moscow" or (key and not target.region):
            return key, ""
        return "", "coordinates_required"
    if source == "lenta" and target.region:
        return key, ""
    if key:
        if target.region and target.region != "moscow" and MOSCOW_BRANCHES.get(source) == key:
            return "", "region_mismatch"
        return key, ""
    if source in MOSCOW_BRANCHES and target.region == "moscow" and target.coordinates is None:
        return MOSCOW_BRANCHES[source], ""
    if GROCERY_CAPABILITIES[source].endswith("unreported"):
        return "", "no_location_support"
    return "", "store_required"


def _arguments(source: str, key: str) -> dict[str, Any]:
    if key:
        selector = GROCERY_CAPABILITIES[source]
        if selector in ("store_id", "merchant_id"):
            return {selector: int(key)}
        if selector == "store_code":
            return {selector: key}
        if source == "yandex_eda":
            return {"place_slug": key}
    # Lenta/Globus: verify evidence only, never try to alter browser state or pass unsupported parameters.
    return {}


def card_arguments(source: str) -> dict[str, Any]:
    """Reuse the same native selector for verification, not a stock node or a different default."""
    if source not in GROCERY_CAPABILITIES:
        return {}
    key, skip = _selection(source, current_location())
    if skip:
        raise_tool_error(BadRequestError(f"{source}: location unavailable ({skip}); card not queried"))
    return _arguments(source, key)


# END_BLOCK_ROUTING
# START_BLOCK_CHECKOUT_EVIDENCE
class _LocatedOffers(OfferBatch):
    location: LocationEvidence


def quoted_eda_place(card: Mapping[str, Any]) -> str:
    """A native quote takes precedence; a serialized card retains the routing-only warning."""
    meta = card.get("meta") or card.get("_meta") or {}
    warnings = meta.get("warnings", []) if isinstance(meta, Mapping) else []
    if not isinstance(warnings, list) or any(str(w).startswith("info:place_unconfirmed:") for w in warnings):
        return ""
    return store_token("yandex_eda", card.get("quoted_place_slug", card.get("place_slug")))


def _store_key(source: str, item: Any, response: Any, *, selected: str = "") -> str:
    if source == "yandex_eda":
        # A menu item keeps the requested route even if serialization drops the private quote.
        if selected or "quoted_place_slug" in getattr(item, "model_fields_set", ()):
            return store_token(source, getattr(item, "quoted_place_slug", None))
        return store_token(source, getattr(item, "place_slug", None))
    if source == "magnit":
        # Public store_code historically falls back to the request. Only quoted_store_code is evidence.
        return store_token(source, getattr(item, "quoted_store_code", None))
    if source in ("auchan", "metro"):
        value = getattr(item, "quoted_store_id", None)
        return str(value) if type(value) is int and 0 < value < 10**12 else ""
    if source in ("globus", "lenta"):
        return store_token(source, getattr(response if source == "globus" else item, "store_id", None))
    return ""


def card_check_location(location: str | dict[str, Any] | None) -> str | dict[str, Any] | None:
    """Reuse the configured compare default only for an independent card check."""
    return (
        os.environ.get("COMPARE_GROCERY_LOCATION")
        if location is None and current_location().origin == "connector"
        else location
    )


async def located_card(
    source: str, tool: Callable[..., Awaitable[Any]], location: str | dict[str, Any] | None, **kwargs: Any
) -> Any:
    """An independent check replays the selector, never a stock node inferred from an offer."""
    if location is None or source not in GROCERY_CAPABILITIES:
        # Internal freshness checks own their context and classify missing evidence separately from conflicts.
        return await tool(**kwargs, **card_arguments(source))
    with grocery_location(location) as target:
        key, skip = _selection(source, target)
        if skip:
            raise_tool_error(BadRequestError(f"{source}: location unavailable ({skip}); card not queried"))
        result = await tool(**kwargs, **_arguments(source, key))
        # Compare before serialization drops private stock evidence. Auchan merchant IDs select catalogs,
        # not stock nodes; coordinates alone never establish a depot or delivery coverage.
        observed = (
            store_token(source, getattr(result, "merchant_id", None))
            if source == "auchan"
            else _store_key(source, result, result)
        )
        if (
            (key and key != observed)
            or (
                source == "lenta"
                and target.region
                and region_slug(getattr(result, "region", "")).lower() != target.region
            )
            or getattr(getattr(result, "meta", None), "healthy", None) is not True
        ):
            raise_tool_error(BadRequestError(f"{source}: location unconfirmed or card unhealthy"))
        return result


def _basis(source: str, target: GroceryLocation, selected: str) -> str:
    if source == "lavka":
        prefix = "public_moscow_point" if target.region and not target.coordinates else "coordinates"
        return f"{prefix}_fixed_city_213_depot_unverified"
    if source == "yandex_eda":
        if target.coordinates:
            return "coordinates_region_unverified" if target.region else "coordinates"
        return "public_moscow_point" if target.region else "connector_coordinates"
    if source in ("lenta", "globus") and (target.coordinates or (source == "globus" and target.region)):
        return "catalog_only_area_unverified"
    if source == "lenta":
        return "browser_catalog"
    if source == "globus":
        return "catalog_store"
    if GROCERY_CAPABILITIES[source].endswith("unreported"):
        return "location_unreported"
    if target.origin == "connector":
        return "connector_setting_or_default"
    if not target.store_for(source):
        return "public_moscow_store"
    if target.coordinates or (target.region and MOSCOW_BRANCHES.get(source) != selected):
        return "store_only_area_unverified"
    return "native_selector"


def _reason(target: GroceryLocation, reason: str) -> str:
    """Identify local configuration separately from actual native facts, without publishing its name or bounds."""
    return f"configured_zone_{reason}" if target.zone_sources is not None else reason


def _located_rows(
    source: str, response: Any, target: GroceryLocation, key: str, take: int
) -> tuple[_LocatedOffers, list[tuple[Any, str]]]:
    region = region_slug(getattr(response, "region", "")) if source == "lenta" else ""
    catalog = store_token(source, getattr(response, "store_id", None)) if source == "globus" else ""
    batch = _LocatedOffers([], response, region=region or catalog)
    # Native selector metadata is evidence of what was sent, not of what the server priced.
    selector = "place_slug" if source == "yandex_eda" else GROCERY_CAPABILITIES[source]
    selected = ""
    if selector in ("place_slug", "store_id", "store_code", "merchant_id"):
        selected = store_token(source, getattr(response, selector, None)) or key
    reason = _basis(source, target, selected)
    rejected = ""
    if key and selected and key != selected:
        rejected = "store_mismatch"
    elif source == "lenta" and target.region and target.region != region.lower():
        rejected = "region_mismatch" if region else "region_unreported"
    elif source == "globus" and key and key != catalog:
        rejected = "store_mismatch" if catalog else "store_unreported"

    rows = [
        (item, _store_key(source, item, response, selected=selected))
        for item in (getattr(response, "items", None) or [])[:take]
    ]
    stores = list(dict.fromkeys(store for _, store in rows if store))
    if catalog and not stores:
        stores.append(catalog)
    # Auchan merchantId selects the catalog, but stock.storeId names a different namespace.
    expected = "" if source == "auchan" else selected or key
    if rejected:
        rows = []
    else:
        accepted = []
        for item, store in rows:
            # A present but invalid METRO stock id is a failed comparison, not ordinary missing evidence.
            metro_quote = source == "metro" and getattr(item, "quoted_store_id", None) is not None
            if (metro_quote and (not store or not selected)) or (expected and store and store != expected):
                rejected = "store_mismatch"
            elif key and expected and not store:
                rejected = rejected or "store_unreported"
            else:
                accepted.append((item, store))
        rows = accepted

    evidence = LocationEvidence(
        origin=target.origin,
        capability=GROCERY_CAPABILITIES[source],
        status="unresolved",
        selected_id=selected,
        region=region,
        store_keys=stores,
        reason=rejected or reason,
    )
    if region:
        evidence.price_scope = "region"
        evidence.status = "observed"
    if stores:
        evidence.price_scope = "store"
        evidence.status = "observed"
        if not rejected and any(not store for _, store in rows):
            evidence.status = "partial"
            evidence.reason = "some_stores_unreported"
    elif selected or source in ("lavka", "yandex_eda"):
        evidence.status = "selected"
    prefix = "info:location"
    if rejected:
        prefix = "store_mismatch" if rejected == "store_mismatch" else "location_unresolved"
        if rows:
            evidence.status = "partial"
        else:
            batch.native_healthy = False  # Not an honest zero-match search.
            evidence.status = "mismatch" if rejected.endswith("mismatch") else "unresolved"
    evidence.reason = _reason(target, evidence.reason)
    batch.location = evidence
    if rejected != "store_mismatch" or not any(w.startswith("store_mismatch:") for w in batch.warnings):
        note = f"{prefix}: {source} location {evidence.status} ({evidence.reason}); delivery unverified"
        batch.warnings = bound_warnings([note, *batch.warnings], limit=SOURCE_WARNING_LIMIT)
    return batch, rows


# START_CONTRACT: located_search
# PURPOSE: Run inside the caller’s bounded source task, excluding unverified requested points before price decisions.
# INPUTS: Canonical source and its existing registry-loaded native search function and arguments.
# OUTPUTS: An initially empty batch with location evidence and the eligible native rows with their checkout keys.
# SIDE_EFFECTS: At most one native search, none when no supported selection can serve the request.
# END_CONTRACT: located_search
async def located_search(
    source: str, search: Callable[..., Awaitable[Any]], take: int, **kwargs: Any
) -> tuple[OfferBatch, list[tuple[Any, str]]]:
    target = current_location()
    key, skip = _selection(source, target)
    if skip:
        raise_tool_error(BadRequestError(f"{source}: location unavailable ({skip}); source not queried"))
    response = await search(**kwargs, **_arguments(source, key))
    begin_normalization()  # One shared boundary for all grocery adapters, including the location checks.
    return _located_rows(source, response, target, key, take)


# END_BLOCK_CHECKOUT_EVIDENCE
# START_BLOCK_SUMMARY
def location_evidence(
    source: str, offers: list[MarketOffer], outcome: SourceOutcome | None = None
) -> LocationEvidence | None:
    """Read before gather converts OfferBatch to list. Do not infer a location on failure or timeout."""
    if source not in GROCERY_CAPABILITIES:
        return None
    if isinstance(offers, _LocatedOffers):
        return offers.location
    target = current_location()
    _, skip = _selection(source, target)
    # A generic HTTP 404 or empty result is not a negative delivery check. Only this native classification is.
    no_depot = (
        source == "lavka"
        and outcome is not None
        and outcome.error_code == "transport_down"
        and outcome.detail
        in {
            "lavka_search: Lavka has no delivery depot at configured LAVKA_LAT/LAVKA_LON",
            "lavka_search: Lavka has no delivery depot at the queried point",
        }
    )
    return LocationEvidence(
        capability=GROCERY_CAPABILITIES[source],
        origin=target.origin,
        status="mismatch" if skip in ("region_mismatch", "fixed_city_213_conflict") else "unresolved",
        delivery_available=False if no_depot else None,
        reason=_reason(target, "no_depot" if no_depot else skip or "no_source_evidence"),
    )


def basket_locations(outcomes: Iterable[SourceOutcome]) -> dict[str, LocationEvidence]:
    """Keep the union of observed points and the weakest evidence; only the basket may decide shared checkout."""
    groups: dict[str, list[LocationEvidence]] = {}
    for outcome in outcomes:
        source = outcome.source
        if source not in GROCERY_CAPABILITIES:
            continue
        entry = getattr(outcome, "location", None) or location_evidence(source, [], outcome)
        if entry is not None:
            groups.setdefault(source, []).append(entry)
    summary: dict[str, LocationEvidence] = {}
    for source, entries in groups.items():
        first = entries[0]
        keys = list(dict.fromkeys(key for entry in entries for key in entry.store_keys))
        combined = first.model_copy()
        combined.store_keys = keys[:_MAX_SUMMARY_STORES]
        combined.omitted_stores = len(keys) - len(combined.store_keys)
        if any(entry.region != first.region for entry in entries):
            combined.region = ""
        if any(entry.selected_id != first.selected_id for entry in entries):
            combined.selected_id = ""
        if any(entry.delivery_available is not False for entry in entries):
            combined.delivery_available = None
        baseline = first.model_dump(exclude={"store_keys"})
        if any(entry.model_dump(exclude={"store_keys"}) != baseline for entry in entries[1:]):
            combined.status = "partial"
            prefix = "configured_zone_" if all(e.reason.startswith("configured_zone_") for e in entries) else ""
            combined.reason = f"{prefix}mixed_location_evidence"
            combined.price_scope = "unknown"
        summary[source] = combined
    return summary


# END_BLOCK_SUMMARY
