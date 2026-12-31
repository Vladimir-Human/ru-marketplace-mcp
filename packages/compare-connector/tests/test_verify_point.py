"""Independent price checks must not silently switch stores.

START_MODULE_CONTRACT
PURPOSE: Verify explicit routing, private evidence, rejection and inheritance at the public tool boundary.
SCOPE: Replace the card reader only; no browser or network.
DEPENDS: compare_connector.server, compare_connector.grocery_location, pytest.
LINKS: R-GROCERY-LOCATION.routing, R-GROCERY-LOCATION.evidence, R-GROCERY-LOCATION.privacy.
END_MODULE_CONTRACT
"""

from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.grocery_location import grocery_location
from fastmcp.exceptions import ToolError


def _reader(monkeypatch, source, *, healthy=True, **fields):
    calls = []

    async def card(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            **fields,
            meta=SimpleNamespace(healthy=healthy),
            model_dump=lambda **_: {"price_rub": 119, "store_id": kwargs.get("store_id")},
        )

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setitem(server.SOURCES, source, SimpleNamespace(**{f"{source}_card": card}))
    return calls


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.privacy")
async def test_separate_check_restores_outer_and_legacy_routes(monkeypatch):
    calls = _reader(monkeypatch, "metro", quoted_store_id=77)
    with grocery_location({"stores": {"metro": "42"}}):
        answer = await server.compare_verify_offer("metro", "116033", 119, location={"stores": {"metro": "77"}})
        await server.compare_verify_offer("metro", "116033")
    await server.compare_verify_offer("metro", "116033")
    assert [call.get("store_id") for call in calls] == [77, 42, None]
    assert answer["price_verification"]["matches"] is True
    assert "quoted_store_id" not in answer["card"]


@pytest.mark.req("R-GROCERY-LOCATION.evidence")
@pytest.mark.parametrize(
    ("source", "location", "fields"),
    [
        ("metro", {"stores": {"metro": "77"}}, {"store_id": 77, "quoted_store_id": 10}),
        ("metro", {"stores": {"metro": "77"}}, {"store_id": 77, "quoted_store_id": None}),
        ("metro", "moscow", {"quoted_store_id": 10, "healthy": False}),
        ("magnit", {"stores": {"magnit": "0111"}}, {"store_code": "0111", "quoted_store_code": "0112"}),
        ("lenta", "r1", {"region": "R2"}),
        ("lenta", "r1", {"region": ""}),
        ("globus", {"stores": {"globus": "5011"}}, {"store_id": 5012}),
    ],
)
async def test_echo_or_unconfirmed_target_cannot_verify_price(monkeypatch, source, location, fields):
    calls = _reader(monkeypatch, source, **fields)
    with pytest.raises(ToolError, match="location unconfirmed"):
        await server.compare_verify_offer(source, "116033", 119, location=location)
    assert len(calls) == 1


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.privacy")
@pytest.mark.parametrize("location", ["r1", {"stores": {"metro": "private_value"}}])
async def test_unsupported_or_invalid_location_fails_before_call(monkeypatch, location):
    calls = _reader(monkeypatch, "metro")
    with pytest.raises(ToolError) as error:
        await server.compare_verify_offer("metro", "116033", location=location)
    assert "private_value" not in str(error.value)
    assert not calls


@pytest.mark.req("R-GROCERY-LOCATION.evidence")
async def test_catalog_selector_is_not_a_stock_node(monkeypatch):
    calls = _reader(monkeypatch, "auchan", merchant_id=8, quoted_store_id=42)
    answer = await server.compare_verify_offer("auchan", "milk", 119, location={"stores": {"auchan": 8}})
    assert calls[0]["merchant_id"] == 8
    assert answer["price_verification"]["matches"] is True


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.evidence")
@pytest.mark.parametrize("quoted_store_id", [77, 10])
async def test_standalone_check_uses_configured_search_store(monkeypatch, quoted_store_id):
    monkeypatch.setenv("COMPARE_GROCERY_LOCATION", '{"stores":{"metro":"77"}}')
    calls = _reader(monkeypatch, "metro", quoted_store_id=quoted_store_id)
    if quoted_store_id == 77:
        answer = await server.compare_verify_offer("metro", "116033", 119)
        assert answer["price_verification"]["matches"] is True
    else:
        with pytest.raises(ToolError, match="location unconfirmed"):
            await server.compare_verify_offer("metro", "116033", 119)
    assert [call.get("store_id") for call in calls] == [77]
