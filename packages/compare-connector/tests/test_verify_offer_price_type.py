import pytest
from compare_connector import server
from fastmcp import Client


@pytest.mark.req("R-COMPARE-VERIFY-PRICE-TYPE")
@pytest.mark.parametrize("value", [True, False, 0, 250, 250.5, "250", None])
async def test_mcp_verify_offer_rejects_bool_before_card_dispatch(monkeypatch, value):
    """Wire booleans are not ruble prices, even though Python floats accept them."""
    calls = []

    async def read_card(source, product_id_or_url):
        calls.append((source, product_id_or_url))
        return {"price_rub": 250}, ""

    monkeypatch.setattr(server, "_call_card_tool", read_card)
    args = {"source": "nix", "product_id_or_url": "123"}
    if value is not None:
        args["expected_price_rub"] = value

    async with Client(server.mcp) as client:
        tools = await client.list_tools()
        tool = next(t for t in tools if t.name == "compare_verify_offer")
        assert tool.input_schema["properties"]["expected_price_rub"]["anyOf"] == [
            {"minimum": 0, "type": "number"},
            {"type": "null"},
        ]
        result = await client.call_tool("compare_verify_offer", args, raise_on_error=False)
    if isinstance(value, bool):
        assert not calls
        assert result.is_error
        assert "bad_request" in result.content[0].text
    else:
        assert calls == [("nix", "123")]
        assert not result.is_error
        verification = result.structured_content["price_verification"]
        if value is None:
            assert verification is None
        else:
            assert verification["expected_price_rub"] == float(value)
