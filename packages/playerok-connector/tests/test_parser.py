"""Offline parser, currency, privacy, host/port, OOS and card-ID tests for Playerok.com."""

from __future__ import annotations

import copy
import json
import pathlib
import re
from typing import Any

import pytest
from fastmcp.tools import Tool
from mcp_core.output_schema import registered_tools
from playerok_connector import parser, server

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"

_SENSITIVE_FIELD_RE = re.compile(
    r"user|author|name|phone|e_?mail|contact|reviewer|owner|^(?:seller|vendor|merchant|shop|agent|publisher)$|(?:^|_)inn$",
    re.IGNORECASE,
)


def _walk_schema_fields(schema: Any, model: str = "$output") -> list[str]:
    found: list[str] = []
    if isinstance(schema, dict):
        for field_name in schema.get("properties", {}):
            found.append(f"{model}.{field_name}")
        for key, value in schema.items():
            if key in {"$defs", "definitions"}:
                for def_name, body in value.items():
                    found.extend(_walk_schema_fields(body, def_name))
            elif key == "properties":
                for field_name, body in value.items():
                    found.extend(_walk_schema_fields(body, f"{model}.{field_name}"))
            else:
                found.extend(_walk_schema_fields(value, model))
    elif isinstance(schema, list):
        for item in schema:
            found.extend(_walk_schema_fields(item, model))
    return found


@pytest.mark.req("R-PLAYEROK-CONNECTOR.search-and-clarity")
def test_parse_search_fixtures_delivery_and_discount_clarity() -> None:
    mc = json.loads((FIXTURES / "search_minecraft_live.json").read_text(encoding="utf-8"))
    items, _has_next, _cursor, warns = parser.parse_search_payload(mc)
    assert not warns
    assert len(items) == 4
    first = items[0]
    assert first.item_id == "1f195d96-92b8-6e20-c6ac-2093788ce896"
    assert first.slug == "2093788ce896-minecraft-java-bedrock-licenziya-polnyy-dostup-pochta"
    assert first.price_rub == 779.0
    assert first.price_native == 779.0
    assert first.currency == "RUB"
    assert first.old_price_rub == 999.0
    assert first.discount_percent == 22
    assert first.game == "Minecraft"
    assert first.category == "Лицензия"
    assert first.seller_rating == 4.96
    assert first.seller_review_count == 43639
    assert first.seller_since == "2024"
    assert first.url == f"https://playerok.com/products/{first.slug}"

    cp = json.loads((FIXTURES / "search_cyberpunk_live.json").read_text(encoding="utf-8"))
    cp_items, *_ = parser.parse_search_payload(cp)
    assert len(cp_items) == 3
    assert cp_items[0].price_rub == 90.0
    assert cp_items[0].old_price_rub is None
    assert cp_items[0].discount_percent is None
    assert cp_items[0].game == "Cyberpunk 2077"

    disc = json.loads((FIXTURES / "search_discounted_live.json").read_text(encoding="utf-8"))
    disc_items, *_ = parser.parse_search_payload(disc)
    assert [it.discount_percent for it in disc_items] == [30, 20, 25]
    assert all(it.category == "Ключи" for it in disc_items)

    empty = json.loads((FIXTURES / "search_empty_live.json").read_text(encoding="utf-8"))
    e_items, e_next, e_cursor, _ = parser.parse_search_payload(empty)
    assert e_items == []
    assert e_next is False
    assert e_cursor is None


@pytest.mark.req("R-PLAYEROK-CONNECTOR.currency-and-privacy")
@pytest.mark.parametrize(
    ("price", "raw_price", "currency", "inactive", "exp"),
    [
        (779, 999, None, False, (779.0, 779.0, "RUB", 999.0, 22)),
        (15.5, 20.0, "USD", False, (None, 15.5, "USD", None, None)),
        (12.0, 15.0, "EUR", False, (None, 12.0, "EUR", None, None)),
        (500, 700, "UAH", False, (None, 500.0, "UAH", None, None)),
        (4000, 5000, "KZT", False, (None, 4000.0, "KZT", None, None)),
        (779, 999, "RUB", True, (None, None, None, None, None)),
        (0, 999, "RUB", False, (None, None, None, None, None)),
        (-10, 999, "RUB", False, (None, None, None, None, None)),
        (None, 999, "RUB", False, (None, None, None, None, None)),
        (779, 500, "RUB", False, (779.0, 779.0, "RUB", None, None)),
        (100, 200, "BTC", False, (None, None, None, None, None)),
    ],
)
def test_currency_and_promo_clearing_discipline(
    price: Any,
    raw_price: Any,
    currency: Any,
    inactive: bool,
    exp: tuple[Any, ...],
) -> None:
    assert parser.parse_item_prices(price, raw_price, raw_currency=currency, inactive=inactive) == exp


@pytest.mark.req("R-PLAYEROK-CONNECTOR.currency-and-privacy")
def test_unrated_seller_rating_is_none_and_schemas_and_fixtures_exclude_pii() -> None:
    payload = copy.deepcopy(json.loads((FIXTURES / "search_minecraft_live.json").read_text(encoding="utf-8")))
    payload["items"][0]["seller"]["rating"] = 0
    payload["items"][0]["seller"]["testimonialCounter"] = 0
    items, *_ = parser.parse_search_payload(payload)
    assert items[0].seller_rating is None
    assert items[0].seller_review_count == 0

    tools = registered_tools(server.mcp)
    assert {t.name for t in tools} == {"playerok_search", "playerok_card"}
    hits: list[str] = []
    for tool in tools:
        original = Tool.from_function(tool.fn).output_schema
        for schema in (original, tool.output_schema):
            assert schema is not None
            for path in _walk_schema_fields(schema, tool.name):
                if _SENSITIVE_FIELD_RE.search(path.rsplit(".", 1)[-1]):
                    hits.append(f"{tool.name}:{path}")
    assert not hits, f"Sensitive personal field names found in Playerok output schema: {hits}"

    for fpath in sorted(FIXTURES.glob("*.json")):
        if fpath.name.endswith(".provenance.json"):
            continue
        raw = fpath.read_text(encoding="utf-8")
        assert "sapi.playerok.com/auth/img/" not in raw, f"unscrubbed avatar in {fpath.name}"
        assert "s7if0" not in raw and "miniwili" not in raw and "SUSer" not in raw


@pytest.mark.req("R-PLAYEROK-CONNECTOR.hosts-card-id-and-oos")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1f195d96-92b8-6e20-c6ac-2093788ce896", ("id", "1f195d96-92b8-6e20-c6ac-2093788ce896")),
        (
            "2093788ce896-minecraft-java-bedrock-licenziya",
            ("slug", "2093788ce896-minecraft-java-bedrock-licenziya"),
        ),
        (
            "https://playerok.com/products/2093788ce896-minecraft-java-bedrock",
            ("slug", "2093788ce896-minecraft-java-bedrock"),
        ),
        (
            "https://www.playerok.com:443/products/2093788ce896-minecraft-java-bedrock/",
            ("slug", "2093788ce896-minecraft-java-bedrock"),
        ),
        (
            "http://playerok.com:80/products/2093788ce896-minecraft-java-bedrock",
            ("slug", "2093788ce896-minecraft-java-bedrock"),
        ),
        # Strictly rejected: fetch-only API hosts, off-host, userinfo, dots, bad ports, edit paths, control chars
        ("https://api.playerok.com/products/2093788ce896-minecraft", None),
        ("https://sapi.playerok.com/products/2093788ce896-minecraft", None),
        ("https://bff.playerok.com/products/2093788ce896-minecraft", None),
        ("https://admin.playerok.com/products/2093788ce896-minecraft", None),
        ("https://playerok.com.evil.com/products/2093788ce896-minecraft", None),
        ("https://user:pass@playerok.com/products/2093788ce896-minecraft", None),
        ("https://playerok.com:8443/products/2093788ce896-minecraft", None),
        ("http://playerok.com:8080/products/2093788ce896-minecraft", None),
        ("https://playerok.com:/products/2093788ce896-minecraft", None),
        ("https://.playerok.com/products/2093788ce896-minecraft", None),
        ("https://playerok.com./products/2093788ce896-minecraft", None),
        ("https://playerok..com/products/2093788ce896-minecraft", None),
        ("https://playerok.com/products/2093788ce896-minecraft/edit", None),
        ("https://playerok.com/products/../admin/2093788ce896-minecraft", None),
        ("https://playerok.com/products/2093788ce896-minecraft\r\nX-Bad:1", None),
        ("https://playerok.com/products/abc-def-123\r", None),
        ("https://playerok.com/products/abc-def-123\n", None),
        ("1f195d96-92b8-6e20-c6ac-2093788ce896\n", None),
        ("//playerok.com/products/2093788ce896-minecraft", None),
        ("https://playerok.com\\@evil.com/products/2093788ce896-minecraft", None),
    ],
)
def test_strict_host_port_and_item_ref_validation(raw: str, expected: tuple[str, str] | None) -> None:
    assert parser.extract_item_ref(raw) == expected


@pytest.mark.req("R-PLAYEROK-CONNECTOR.hosts-card-id-and-oos")
def test_parse_card_fixture_id_verification_and_sold_clears_promo() -> None:
    raw = json.loads((FIXTURES / "card_minecraft_live.json").read_text(encoding="utf-8"))
    slug = "2093788ce896-minecraft-java-bedrock-licenziya-polnyy-dostup-pochta"
    item_id = "1f195d96-92b8-6e20-c6ac-2093788ce896"

    card, warns = parser.parse_card_payload(raw, requested_kind="slug", requested_value=slug)
    assert not warns
    assert card.item_id == item_id
    assert card.slug == slug
    assert card.price_rub == 779.0
    assert card.old_price_rub == 999.0
    assert card.discount_percent == 22
    assert card.availability == "active"
    assert card.in_stock is True
    assert card.delivery_type == "Аккаунт с лицензией"
    assert card.seller_rating == 5.0
    assert card.seller_review_count == 43639
    assert len(card.attributes) == 2

    # Mismatched UUID or slug raises ValueError (-> ParserDriftError, uncached).
    with pytest.raises(ValueError, match="does not match requested id"):
        parser.parse_card_payload(raw, requested_kind="id", requested_value="00000000-0000-0000-0000-000000000000")
    with pytest.raises(ValueError, match="does not match requested slug"):
        parser.parse_card_payload(raw, requested_kind="slug", requested_value="other-slug-12345")

    # SOLD / EXPIRED / REMOVED card clears ALL prices & stale promo fields with info note.
    for status_code, exp_avail in (("SOLD", "sold"), ("EXPIRED", "inactive"), ("REMOVED", "inactive")):
        sold = copy.deepcopy(raw)
        sold["data"]["item"]["status"] = status_code
        sold_card, sold_warns = parser.parse_card_payload(sold, requested_kind="slug", requested_value=slug)
        assert sold_card.availability == exp_avail
        assert sold_card.in_stock is False
        assert sold_card.price_rub is None
        assert sold_card.price_native is None
        assert sold_card.currency is None
        assert sold_card.old_price_rub is None
        assert sold_card.discount_percent is None
        assert any(w.startswith(f"info: {exp_avail}") for w in sold_warns)


@pytest.mark.req("R-PLAYEROK-CONNECTOR.search-and-clarity")
def test_playerok_unknown_status_and_delivery_trap_cues() -> None:
    mc = copy.deepcopy(json.loads((FIXTURES / "search_minecraft_live.json").read_text(encoding="utf-8")))
    mc["items"][0]["status"] = "SUSPENDED_CUSTOM"
    mc["items"][1]["name"] = "Cyberpunk 2077 — Общий аккаунт Steam"
    mc["items"][1]["category"]["name"] = "Игры"
    mc["items"][2]["name"] = "Cyberpunk 2077 — не аренда, не оффлайн"
    mc["items"][2]["category"]["name"] = "Игры"
    items, *_ = parser.parse_search_payload(mc)
    assert items[0].in_stock is None
    assert items[1].delivery_type == "Общий аккаунт"
    assert items[2].delivery_type == "Игры"
