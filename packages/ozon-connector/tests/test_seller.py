"""Offline contracts for the public Ozon seller lookup."""

import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastmcp.exceptions import ToolError
from ozon_connector import server
from ozon_connector.seller import card_seller_id


def disclosure(*lines: str) -> str:
    return json.dumps(
        {
            "widgetStates": {
                "textBlock-1": json.dumps({"body": [{"items": [{"textAtom": {"text": line}} for line in lines]}]}),
            }
        }
    )


@pytest.mark.req("R-OZON-SELLER")
@pytest.mark.parametrize("seller", [{"link": "/seller/store-567/"}, {"id": 42, "sellerId": 43}, {"id": True}])
def test_card_does_not_guess_missing_or_conflicting_seller_id(seller):
    assert card_seller_id(seller) is None


@pytest.mark.req("R-OZON-SELLER", "R-OZON-SELLER.disclosure")
async def test_card_id_round_trips_to_public_seller(monkeypatch):
    monkeypatch.setenv("OZON_API_MODE", "web")
    card = {
        "widgetStates": {
            "webProductHeading-1": json.dumps(
                {
                    "title": "Sample product",
                    "seller": {"name": "Store", "id": "3007480"},
                }
            )
        }
    }
    fetch = AsyncMock(
        side_effect=[
            (200, json.dumps(card), "curl_cffi"),
            (
                200,
                disclosure(
                    "ООО Ромашка<br>ИНН: 0123456789",
                    "КПП 012345678, ОГРН 0123456789012",
                    "Адрес: 12345",
                    "user@example.com",
                    "Название магазина: Store",
                ),
                "cdp",
            ),
        ]
    )
    monkeypatch.setattr(server, "_fetch_composer", fetch)
    product = await server.ozon_card("123")
    assert product.seller is not None and product.seller.seller_id == 3007480
    result = await server.ozon_seller(product.seller.seller_id)
    assert [call.args[0] for call in fetch.await_args_list] == [
        "/product/123/",
        "/modal/shop-in-shop-info?seller_id=3007480",
    ]
    assert (result.name, result.full_name, result.inn, result.kpp, result.ogrn) == (
        "Store",
        "ООО Ромашка",
        "0123456789",
        "012345678",
        "0123456789012",
    )
    assert result.tier_used == "cdp"
    assert "example.com" not in result.model_dump_json()
    assert "Адрес" not in result.model_dump_json()


@pytest.mark.req("R-OZON-SELLER")
@pytest.mark.parametrize(
    ("lines", "foreign", "healthy"),
    [
        (("Полное наименование: Export Ltd", "USCC 91440300MA5G0ABCDE"), {"uscc": "91440300MA5G0ABCDE"}, True),
        (("ООО Ромашка", "0123456789"), {}, True),
        (("ООО Ромашка", "ИНН 0123456789", "ИНН 1123456789"), {}, False),
        (("ООО Ромашка", "ИНН 123"), {}, False),
    ],
)
async def test_return_only_labelled_format_valid_codes(monkeypatch, lines, foreign, healthy):
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(200, disclosure(*lines), "cdp")))
    result = await server.ozon_seller(42)
    assert result.inn is None
    assert result.foreign_codes == foreign
    assert result.meta.healthy is healthy


@pytest.mark.req("R-OZON-SELLER")
@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (404, "", "not_found"),
        (429, "", "rate_limited"),
        (0, "", "transport_down"),
        (200, "private@example.com", "parser_drift"),
        (200, '{"widgetStates":{}}', "parser_drift"),
    ],
)
async def test_seller_errors_are_distinct_and_have_no_body_preview(monkeypatch, status, body, code):
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(status, body, "cdp")))
    with pytest.raises(ToolError) as exc:
        await server.ozon_seller(42)
    assert code in str(exc.value)
    assert "private@example.com" not in str(exc.value)


@pytest.mark.req("R-OZON-SELLER")
async def test_invalid_ids_and_official_mode_do_not_fetch(monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr(server, "_fetch_composer", fetch)
    monkeypatch.setenv("OZON_API_MODE", "web")
    for seller_id in (0, -1, True, "42", 2**63):
        with pytest.raises(ToolError, match="bad_request"):
            await server.ozon_seller(seller_id)
    monkeypatch.setenv("OZON_API_MODE", "official")
    with pytest.raises(ToolError, match="public storefront"):
        await server.ozon_seller(42)
    fetch.assert_not_awaited()


@pytest.mark.req("R-OZON-SELLER")
async def test_transport_uses_fixed_endpoint_and_does_not_cache_modal(monkeypatch):
    requested = []

    async def fake_get(fetch, url, proxy, *, timeout_s):
        requested.append(url)
        return 200, disclosure("ООО Ромашка", "ИНН 0123456789")

    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_run_sync_bounded", fake_get)
    cdp = AsyncMock(side_effect=AssertionError("offline test must not open Chrome"))
    monkeypatch.setattr(server, "_cdp_fetch_json", cdp)
    monkeypatch.setattr(server, "_polite_wait", AsyncMock())
    for _ in range(2):
        assert (await server.ozon_seller(42)).inn == "0123456789"
    assert len(requested) == 2
    cdp.assert_not_awaited()
    for url in requested:
        parsed = urlsplit(url)
        assert (parsed.scheme, parsed.netloc, parsed.path) == (
            "https",
            "www.ozon.ru",
            "/api/entrypoint-api.bx/page/json/v2",
        )
        assert parse_qs(parsed.query) == {"url": ["/modal/shop-in-shop-info?seller_id=42"]}


# The following are synthetic boundary cases, not captures or a claim about
# which fields or line layouts a real seller currently exposes.
@pytest.mark.req("R-OZON-SELLER.disclosure", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ({"name": "Store"}, {"name": "Store", "sellerId": "42"}, 42),
        ({"id": 42}, {"sellerId": 43}, None),
        ({"id": 42}, {"sellerId": "42"}, 42),
        ({"id": 42}, {"sellerId": True}, None),
        ({"id": 42}, {"id": 42, "sellerId": 43}, None),
        ({"name": "A", "id": 42}, {"name": "B"}, None),
        ({"link": "/seller/a/", "id": 42}, {"link": "/seller/b/"}, None),
        ({"link": "/seller/store-567/"}, {"name": "Store"}, None),
    ],
)
async def test_seller_id_independent_of_widget_order(monkeypatch, first, second, expected):
    monkeypatch.setenv("OZON_API_MODE", "web")
    widgets = [
        ("webProductHeading-1", json.dumps({"seller": first})),
        ("webStickyProducts-2", {"seller": second}),
    ]
    for order in (widgets, widgets[::-1]):
        body = json.dumps({"widgetStates": dict(order)})
        monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(200, body, "cdp")))
        card = await server.ozon_card("123")
        assert card.seller is not None and card.seller.seller_id == expected


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-NO-PERSONAL-DATA")
@pytest.mark.parametrize(
    "line",
    [
        "ООО Тест, ул. Примерная, д. 8",
        "ООО Тест | 8 (000) 000-00-00",
        "ООО Тест 8 999 123 45 67",
        "ООО Тест 89991234567",
        "ООО Тест тел. 123-45-67",
        "ООО Тест Тел.: 1234567",
        "ООО Тест ул Примерная 4",
        "Название магазина: Store | 123 Main Street",
        "Полное наименование: ООО Тест, г. Москва",
        "ООО Ромашка; Санкт-Петербург, пр-т Примерный",
        "Full legal name: Example Ltd | seller@example.com",
        "Название магазина: Тест https://example.com",
        "Название магазина: Store, Phone: 555-55-55",
        "Полное наименование: ООО Магазин &lt;span&gt;| адрес&lt;/span&gt;",
    ],
)
async def test_mixed_names_do_not_export_contact_or_address(monkeypatch, line):
    monkeypatch.setenv("OZON_API_MODE", "web")
    body = disclosure(line, "ИНН: 0123456789")
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(200, body, "cdp")))
    result = await server.ozon_seller(42)
    assert result.name is None and result.full_name is None
    assert result.inn == "0123456789"
    assert not result.meta.healthy
    assert line not in result.model_dump_json()


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-NO-PERSONAL-DATA")
@pytest.mark.parametrize(
    ("field", "line"),
    [
        ("full_name", "ООО Тест 101000 Заповедный Вымышленная 1"),
        ("full_name", "Полное наименование: ООО Тест Заповедный Вымышленная 1"),
        ("name", "Название магазина: Тест Заповедный Вымышленная 1"),
        ("full_name", "ООО «Тест» Заповедный"),
        ("full_name", "ООО «Тест 101000 Заповедный Вымышленная 1»"),
        ("full_name", "Full legal name: Example Ltd 101000"),
        ("name", "Название магазина: Store101000"),
        ("full_name", "ООО Тест&#xff11;&#xff10;&#xff11;&#xff10;&#xff10;&#xff10; Вымышленная 2"),
        ("name", "Название магазина: Тест 8-0000123"),
    ],
)
def test_reject_names_with_address_or_contact_shapes_without_separators(field, line):
    from ozon_connector.seller import parse_disclosure

    widgets = json.loads(disclosure(line, "ИНН: 0123456789"))["widgetStates"]
    fields, warnings = parse_disclosure(widgets)
    assert fields == {"inn": "0123456789"}
    assert warnings == [f"invalid_seller_field: {field} is malformed or conflicting"]


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-NO-FABRICATION")
@pytest.mark.parametrize("reverse", [False, True])
def test_malformed_second_name_does_not_make_codes_attributable(reverse):
    from ozon_connector.seller import parse_disclosure

    names = ["ООО Первый", "ООО Второй адрес Заповедный Вымышленная 4"]
    if reverse:
        names.reverse()
    widgets = json.loads(disclosure(names[0], "ИНН: 0123456789", names[1]))["widgetStates"]
    fields, warnings = parse_disclosure(widgets)
    assert fields == {}
    assert warnings == ["invalid_seller_field: full_name is malformed or conflicting"]


@pytest.mark.req("R-OZON-SELLER.disclosure")
@pytest.mark.parametrize(
    "text",
    [
        "ООО Тест 1234567",
        "ООО «Ромашка-7»",
        "АО Магазин 24",
        "ООО «Северная Торговая Компания»",
        "ООО Северная Торговая Компания",
        "ИП Тестов Пример Примерович",
        "ООО 7-Листьев",
    ],
)
async def test_preserve_whole_plain_quoted_and_numeric_registered_names(monkeypatch, text):
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(200, disclosure(text), "cdp")))
    result = await server.ozon_seller(42)
    assert result.full_name == text
    assert result.meta.healthy


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-EARLY-BLOCK-HANDOFF.http-403-challenge")
@pytest.mark.parametrize("status", [403, 200])
async def test_seller_status_uses_shared_classifier_without_contact_preview(monkeypatch, status):
    monkeypatch.setenv("OZON_API_MODE", "web")
    body = json.dumps({"captchaUrl": "https://www.ozon.ru/__ozon/abt-complaints/?abt_att=private_token"})
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(status, body, "cdp")))
    with pytest.raises(ToolError) as caught:
        await server.ozon_seller(42)
    error = json.loads(str(caught.value))
    assert error["error"] == "challenge_required"
    assert error["requires_user_action"] is True and error["retryable_now"] is False
    assert "private_token" not in str(caught.value) and "abt-complaints" not in str(caught.value)


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-ERROR-PASSTHROUGH")
@pytest.mark.parametrize("status", [0, 403, 404, 429, 500])
async def test_no_seller_text_in_transport_failures(monkeypatch, status):
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(status, "SENSITIVE_CONTENT", "cdp")))
    with pytest.raises(ToolError) as caught:
        await server.ozon_seller(42)
    assert "SENSITIVE_CONTENT" not in str(caught.value)


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-ERROR-PASSTHROUGH")
async def test_unexpected_seller_error_is_typed_without_private_text(monkeypatch):
    from mcp_core.errors import RateLimitedError

    monkeypatch.setenv("OZON_API_MODE", "web")
    raises = [RuntimeError("private_text"), RateLimitedError("ozon", retry_after_s=46)]
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(side_effect=raises))
    with pytest.raises(ToolError) as caught:
        await server.ozon_seller(42)
    err = json.loads(str(caught.value))
    assert err["error"] == "transport_down" and err["provider"] == "ozon"
    assert "private_text" not in str(caught.value)
    with pytest.raises(ToolError) as caught:
        await server.ozon_seller(42)
    err = json.loads(str(caught.value))
    assert err["error"] == "rate_limited" and err["retry_after_s"] == 46


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "lines",
    [
        ("ИНН: 0123456789 1123456789",),
        ("ИНН: 0123456789, 1123456789",),
        ("ИНН: 0123456789 / 1123456789",),
        ("ООО Первый", "ИНН 0123456789", "ООО Второй"),
        ("Название магазина: One", "ИНН 0123456789", "Название магазина: Two"),
    ],
)
def test_ambiguous_disclosures_do_not_assign_a_number_to_the_wrong_store(lines):
    from ozon_connector.seller import parse_disclosure

    fields, warnings = parse_disclosure(json.loads(disclosure(*lines))["widgetStates"])
    assert not fields and warnings
    assert all("0123456789" not in item and "1123456789" not in item for item in warnings)


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-NO-PERSONAL-DATA")
async def test_tier_one_error_has_no_disclosure_excerpt_in_debug_logs(monkeypatch):
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_polite_wait", AsyncMock())
    monkeypatch.setattr(server, "_run_sync_bounded", AsyncMock(side_effect=RuntimeError("private-disclosure")))
    monkeypatch.setattr(server, "_cdp_fetch_json", AsyncMock(return_value=(404, "")))
    records = []
    monkeypatch.setattr(server, "log_event", lambda *args, **kwargs: records.append((args, kwargs)))
    with pytest.raises(ToolError, match="not_found"):
        await server.ozon_seller(42)
    assert records and "private-disclosure" not in str(records)


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("cell", "sticky", "expected"),
    [
        ({"sellerId": "42"}, {"name": "Store", "link": "/seller/store/"}, 42),
        ({"sellerId": 42, "id": "ui-element"}, {"name": "Store"}, 42),
        ({"sellerId": 42}, {"name": "Store", "id": 43}, None),
        ({"sellerId": False}, {"id": 42}, None),
        ({"id": 42, "link": "/seller/store-42/"}, {"name": "Store"}, None),
        ({"sellerId": 42, "name": "Other"}, {"name": "Store"}, None),
    ],
)
def test_current_seller_cell_requires_an_explicit_seller_id(cell, sticky, expected):
    """Synthetic: sellerId is meaningful if present, a UI cell's id is not."""
    from ozon_connector.parse import _parse_widgets

    widgets = {
        "webCurrentSeller-1": json.dumps({"sellerCell": cell}),
        "webStickyProducts-2": {"seller": sticky},
        "webRecommendedSeller-3": {"seller": {"sellerId": 99}},
    }
    assert _parse_widgets({"widgetStates": widgets})["seller"]["seller_id"] == expected


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-NO-PERSONAL-DATA", "R-ERROR-PASSTHROUGH")
async def test_bad_seller_id_on_mcp_wire_is_typed_and_never_echoes_input(monkeypatch, caplog):
    from fastmcp import Client

    fetch = AsyncMock()
    monkeypatch.setattr(server, "_fetch_composer", fetch)
    marker = "private-id@example.com"
    async with Client(server.mcp) as client:
        for bad in [marker, True, "42", 0, -1, 2**63, None, {"contact": marker}]:
            result = await client.call_tool("ozon_seller", {"seller_id": bad}, raise_on_error=False)
            assert result.is_error
            text = result.content[0].text
            assert marker not in text and marker not in caplog.text
            assert json.loads(text)["error"] == "bad_request"
    fetch.assert_not_awaited()


@pytest.mark.req("R-OZON-SELLER.disclosure", "R-GUIDE-CONTRACTS")
async def test_link_only_card_and_guide_on_mcp_wire(monkeypatch):
    """#382: a numeric storefront suffix does not identify the current offer."""
    from fastmcp import Client
    from mcp_core.resources import guide_uri

    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.delenv("OZON_OPEN_CARD_SKU", raising=False)
    link = "https://www.ozon.ru/seller/example-567/"
    card = {"widgetStates": {"webProductHeading-1": {"title": "Example", "seller": {"name": "Example", "link": link}}}}
    fetch = AsyncMock(return_value=(200, json.dumps(card), "curl_cffi"))
    monkeypatch.setattr(server, "_fetch_composer", fetch)
    async with Client(server.mcp) as client:
        product = (await client.call_tool("ozon_card", {"sku_or_path": "123"})).structured_content
        assert product["seller"] == {"name": "Example", "link": link, "seller_id": None}
        for tool in ("ozon_card", "ozon_seller"):
            guide = (await client.read_resource(guide_uri(tool)))[0].text.split("## Error Format")[0]
            assert "seller.link" in guide and "seller.seller_id" in guide, tool
            assert "independently verified" in " ".join(guide.split()), tool
    fetch.assert_awaited_once()
