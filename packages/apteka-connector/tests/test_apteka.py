"""Offline jsdom extractor, parser, server, cache, security and selfcheck tests for Apteka.ru."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from apteka_connector import extract, server
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.domtest import JsdomUnavailable, run_extractor

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _run_js(js_source: str, fixture_name: str, page_url: str) -> dict[str, Any]:
    try:
        out = run_extractor(js_source, FIXTURES / fixture_name, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))
    assert isinstance(out, dict)
    return out


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))
    monkeypatch.setattr(server, "_min_gap", 0.0)


@pytest.mark.req("R-APTEKA-CONNECTOR.prices")
def test_jsdom_search_extractor_distinguishes_from_price_and_empty_promos() -> None:
    raw = _run_js(
        extract.SEARCH_EXTRACT_JS,
        "search_grid_live.html",
        "https://apteka.ru/search/?q=%D0%B8%D0%B1%D1%83%D0%BF%D1%80%D0%BE%D1%84%D0%B5%D0%BD+400",
    )
    items, total, is_empty, warnings = extract.search_items_from_payload(raw)
    assert is_empty is False
    assert warnings == []
    assert total == 65
    assert len(items) == 4

    # [0] concrete single-pack tile (no 'от' prefix)
    concrete = items[0]
    assert concrete.product_id == "68a3049499593048ebf62918"
    assert concrete.is_from_price is False
    assert concrete.price_rub == 132.0
    assert concrete.min_price_rub == 132.0
    assert concrete.old_price_rub == 170.17
    assert concrete.discount_percent == 22

    # [1] multi-variant 'от 260 ₽' tile -> min_price_rub=260.0, price_rub=None!
    multi = items[1]
    assert multi.product_id == "6311fa7f67328a6d3bd4bf4b"
    assert "ИБУПРОФЕН КАНОН" in multi.title.upper()
    assert multi.brand == "КАНОНФАРМА ПРОДАКШН"
    assert multi.variants == ["200 мг", "400 мг"]
    assert multi.is_from_price is True
    assert multi.min_price_rub == 260.0
    assert multi.price_rub is None  # 'от 260 ₽' multi-variant tile must NOT pose as a concrete single-pack price!
    assert multi.old_price_rub == 288.89
    assert multi.discount_percent == 10
    assert multi.rating == 4.95
    assert multi.url == "https://apteka.ru/product/ibuprofen-kanon-400-mg-20-sht-kapsuly-6311fa7f67328a6d3bd4bf4b/"

    # Empty search MUST ignore promo carousel inside .SearchNotFound
    raw_empty = _run_js(
        extract.SEARCH_EXTRACT_JS,
        "search_empty_live.html",
        "https://apteka.ru/search/?q=zzzznonexistent987654xyz",
    )
    e_items, _e_total, e_empty, _e_warns = extract.search_items_from_payload(raw_empty)
    assert e_empty is True
    assert e_items == []


@pytest.mark.req("R-APTEKA-CONNECTOR.prices")
def test_jsdom_card_extractor_matches_exact_sku_offer_not_other_dosage() -> None:
    raw = _run_js(
        extract.CARD_EXTRACT_JS,
        "card_ibuprofen_kanon_live.html",
        "https://apteka.ru/product/ibuprofen-kanon-400-mg-20-sht-kapsuly-6311fa7f67328a6d3bd4bf4b/",
    )
    card, warnings = extract.card_from_payload(raw, expected_id="6311fa7f67328a6d3bd4bf4b")
    assert warnings == []
    assert card.product_id == "6311fa7f67328a6d3bd4bf4b"
    assert card.title == "Ибупрофен Канон 400 мг 20 шт. капсулы"
    assert card.dosage == "400 мг"
    assert card.release_form == "капсулы"
    assert card.pack_count == 20
    assert card.active_substance == "Ибупрофен"
    assert card.brand == "КАНОНФАРМА ПРОДАКШН"
    assert card.manufacturer == "Канонфарма продакшн ЗАО"
    # MUST match SKU 6311fa7f... (260 RUB, InStock), NOT offer[0] 200mg (239 RUB, OutOfStock)!
    assert card.price_rub == 260.0
    assert card.old_price_rub == 288.89
    assert card.in_stock is True
    assert card.rating == 4.9
    assert card.review_count == 230
    assert len(card.reviews) == 3
    assert "author" not in card.reviews[0].model_dump()


@pytest.mark.req("R-APTEKA-CONNECTOR.isolation")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("6311fa7f67328a6d3bd4bf4b", "6311fa7f67328a6d3bd4bf4b"),
        (
            "https://apteka.ru/product/ibuprofen-kanon-400-mg-20-sht-kapsuly-6311fa7f67328a6d3bd4bf4b/",
            "6311fa7f67328a6d3bd4bf4b",
        ),
        ("https://www.apteka.ru/product/6311fa7f67328a6d3bd4bf4b/", "6311fa7f67328a6d3bd4bf4b"),
        ("000000000000000000000000", None),
        ("not-a-hex-id", None),
        ("https://example.com/product/6311fa7f67328a6d3bd4bf4b/", None),
        ("https://apteka.ru@example.com/product/6311fa7f67328a6d3bd4bf4b/", None),
        ("http://127.0.0.1:9222/json/version", None),
        ("file:///c:/windows/win.ini", None),
        ("https://apteka.ru/product/../cart/6311fa7f67328a6d3bd4bf4b/", None),
        ("https://err.apteka.ru/432", None),
    ],
)
def test_extract_product_id_validation(raw: str, expected: str | None) -> None:
    assert extract.extract_product_id(raw) == expected


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_mcp_tool_surface_annotations_and_guides() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    assert names == {"apteka_search", "apteka_card"}
    assert "apteka_selfcheck" not in names
    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        desc = tool.description or ""
        assert len(desc) <= 1_600
        assert f"Full field list and error codes: `guide://apteka/{tool.name}`." in desc


@pytest.mark.req("R-APTEKA-CONNECTOR.isolation")
async def test_qrator_wall_raises_challenge_and_never_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    good = _run_js(
        extract.SEARCH_EXTRACT_JS,
        "search_grid_live.html",
        "https://apteka.ru/search/?q=%D0%B8%D0%B1%D1%83%D0%BF%D1%80%D0%BE%D1%84%D0%B5%D0%BD+400",
    )
    calls = 0

    async def fake_render(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"qrator_wall": True, "url": "https://err.apteka.ru/432", "items": []}
        return good

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    with pytest.raises(ToolError) as exc:
        await server.apteka_search(query="ибупрофен 400")
    assert json.loads(str(exc.value))["error"] == "challenge_required"
    assert len(server._cache) == 0

    res = await server.apteka_search(query="ибупрофен 400")
    assert res.meta.healthy is True
    assert res.count == 4
    assert len(server._cache) == 1
    assert calls == 2


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_uncached_and_price_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    search_payload = _run_js(
        extract.SEARCH_EXTRACT_JS,
        "search_grid_live.html",
        "https://apteka.ru/search/?q=%D0%B8%D0%B1%D1%83%D0%BF%D1%80%D0%BE%D1%84%D0%B5%D0%BD+400",
    )
    card_payload = _run_js(
        extract.CARD_EXTRACT_JS,
        "card_ibuprofen_kanon_live.html",
        "https://apteka.ru/product/ibuprofen-kanon-400-mg-20-sht-kapsuly-6311fa7f67328a6d3bd4bf4b/",
    )
    # Ensure search item 0 matches the captured card SKU (6311fa7f67328a6d3bd4bf4b)
    # because card_from_payload now strictly rejects SKU mismatches!
    ordered_items = sorted(
        search_payload["items"],
        key=lambda it: it["product_id"] != "6311fa7f67328a6d3bd4bf4b",
    )
    ordered_search = {**search_payload, "items": ordered_items}
    calls = 0

    async def fake_render(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return ordered_search if "/search/" in url else card_payload

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    r1 = await server.apteka_selfcheck()
    assert r1.status == "success"
    assert r1.checks["search"].state == "healthy"
    assert r1.checks["card"].state == "healthy"
    assert len(server._cache) == 0
    await server.apteka_selfcheck()
    assert calls == 4

    priceless = {
        **search_payload,
        "items": [
            {**it, "price_text": "no-price", "old_price_text": "", "price_texts": {"attached": [], "other": []}}
            for it in search_payload["items"]
        ],
    }

    async def priceless_render(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return priceless

    monkeypatch.setattr(server, "_cdp_render", priceless_render)
    r2 = await server.apteka_selfcheck()
    assert r2.status == "drift_detected"
    assert r2.checks["search"].reason == "no_prices"


@pytest.mark.req("R-APTEKA-CONNECTOR.isolation")
async def test_js_extractors_return_raw_json_strings_for_render_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """P0 regression: SEARCH_EXTRACT_JS and CARD_EXTRACT_JS must return strings, matching render_json."""
    import os
    import shutil
    import subprocess
    import tempfile

    from mcp_core.domtest import _resolve_jsdom
    from mcp_core.kit import render_json

    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    modules = _resolve_jsdom()
    if modules is None:
        pytest.skip("jsdom unavailable")
    jsdom_env = dict(os.environ)
    existing = jsdom_env.get("NODE_PATH")
    jsdom_env["NODE_PATH"] = f"{modules}{os.pathsep}{existing}" if existing else modules

    raw_runner = (
        "const { JSDOM } = require('jsdom');"
        "const fs = require('fs');"
        "const html = fs.readFileSync(process.argv[2], 'utf8');"
        "const src = fs.readFileSync(process.argv[3], 'utf8');"
        "const dom = new JSDOM(html, { url: process.argv[4] });"
        "global.window = dom.window; global.document = dom.window.document; global.location = dom.window.location;"
        "const out = dom.window.eval('(' + src + ')')();"
        "process.stdout.write(JSON.stringify({ type: typeof out, value: typeof out === 'string' ? out : null }));"
    )
    raw_strings: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as tmp:
        runner_path = pathlib.Path(tmp) / "raw_runner.js"
        runner_path.write_text(raw_runner, encoding="utf-8")
        for label, js_src, fx_name, page_url in (
            ("search", extract.SEARCH_EXTRACT_JS, "search_grid_live.html", "https://apteka.ru/search/?q=ibuprofen"),
            (
                "card",
                extract.CARD_EXTRACT_JS,
                "card_ibuprofen_kanon_live.html",
                "https://apteka.ru/product/ibuprofen-kanon-6311fa7f67328a6d3bd4bf4b/",
            ),
        ):
            src_path = pathlib.Path(tmp) / f"{label}.js"
            src_path.write_text(js_src, encoding="utf-8")
            proc = subprocess.run(
                [node, str(runner_path), str(FIXTURES / fx_name), str(src_path), page_url],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=jsdom_env,
                check=True,
            )
            res = json.loads(proc.stdout)
            assert res["type"] == "string", f"{label} extractor returned {res['type']!r}, expected JSON string!"
            assert isinstance(res["value"], str)
            parsed = json.loads(res["value"])
            assert isinstance(parsed, dict)
            raw_strings[label] = res["value"]

    # Also prove render_json accepts the raw JS return value verbatim without TransportDownError
    class _FakePage:
        async def evaluate(self, _expr: str) -> Any:
            return raw_strings["search"]

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _fake_open_page(*_a: Any, **_kw: Any):
        yield _FakePage()

    import mcp_core.transport.chrome_cdp as cdp_mod

    monkeypatch.setattr(cdp_mod, "open_page", _fake_open_page)
    decoded = await render_json(
        "https://apteka.ru/search/?q=ibuprofen",
        extract.SEARCH_EXTRACT_JS,
        0,
        lock=server._cdp_lock,
        allowed_hosts=server.ALLOWED_HOSTS,
        wait=server._polite_wait,
        max_body_bytes=server._settings.max_body_bytes,
    )
    assert isinstance(decoded, dict) and len(decoded["items"]) == 4


@pytest.mark.req("R-APTEKA-CONNECTOR.isolation")
async def test_pacer_recovery_and_429_host_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_core.pacing import Pacer, host_cooldowns
    from mcp_core.transport.chrome_cdp import NavBlocked

    host_cooldowns().clear("apteka.ru")
    pacer = Pacer(0.0)
    monkeypatch.setattr(server, "_pacer", pacer)
    good = _run_js(
        extract.SEARCH_EXTRACT_JS,
        "search_grid_live.html",
        "https://apteka.ru/search/?q=ibuprofen",
    )

    step = 0

    async def fake_render(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal step
        step += 1
        if step == 1:
            return {"qrator_wall": True, "url": "https://err.apteka.ru/432", "items": []}
        if step == 2:
            return good
        raise NavBlocked(429, "https://apteka.ru/search/?q=test2")

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    with pytest.raises(ToolError):
        await server.apteka_search(query="ибупрофен 400")
    assert pacer.consecutive_refusals == 1

    res = await server.apteka_search(query="ибупрофен 400")
    assert res.meta.healthy is True
    assert pacer.consecutive_refusals == 0  # record_success() reset backoff!

    with pytest.raises(ToolError) as exc429:
        await server.apteka_search(query="нурофен")
    assert json.loads(str(exc429.value))["error"] == "rate_limited"
    assert host_cooldowns().active("apteka.ru") is not None

    # Active host cooldown must fast-fail before touching _cdp_render!
    before = step
    with pytest.raises(ToolError) as exc_cool:
        await server.apteka_search(query="аспирин")
    assert json.loads(str(exc_cool.value))["error"] == "rate_limited"
    assert step == before
    host_cooldowns().clear("apteka.ru")


@pytest.mark.req("R-APTEKA-CONNECTOR.prices")
async def test_card_rejects_mismatched_ld_sku_and_sibling_single_offer() -> None:
    # 1. Foreign ld_obj["sku"] must raise ValueError instead of silently overriding expected_id
    foreign_payload = {
        "h1": "Другой препарат",
        "url": "https://apteka.ru/product/other-aaaaaaaaaaaaaaaaaaaaaaaa/",
        "product_json_ld": json.dumps(
            {
                "@type": "Product",
                "name": "Другой препарат",
                "sku": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "offers": [
                    {
                        "url": "https://apteka.ru/product/other-aaaaaaaaaaaaaaaaaaaaaaaa/",
                        "price": 999,
                        "availability": "https://schema.org/InStock",
                    }
                ],
            }
        ),
    }
    with pytest.raises(ValueError, match="mismatch"):
        extract.card_from_payload(foreign_payload, expected_id="6311fa7f67328a6d3bd4bf4b")

    # 2. Single-element offers carrying a DIFFERENT 24-hex SKU must NOT supply price_rub
    sibling_payload = {
        "h1": "Ибупрофен-Канон 400 мг",
        "url": "https://apteka.ru/product/ibuprofen-kanon-6311fa7f67328a6d3bd4bf4b/",
        "product_json_ld": json.dumps(
            {
                "@type": "Product",
                "name": "Ибупрофен-Канон 400 мг",
                "sku": "6311fa7f67328a6d3bd4bf4b",
                "offers": [
                    {
                        "url": "https://apteka.ru/product/sibling-200mg-62c691da3448bdc6fb9c369e/",
                        "price": 239,
                        "availability": "https://schema.org/InStock",
                    }
                ],
            }
        ),
    }
    card, warnings = extract.card_from_payload(sibling_payload, expected_id="6311fa7f67328a6d3bd4bf4b")
    assert card.product_id == "6311fa7f67328a6d3bd4bf4b"
    assert card.price_rub is None
    assert any(w.startswith("no_price:") for w in warnings)
