"""Offline Ozon open-card contracts. No navigation or real browser."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp.exceptions import ToolError
from mcp_core.transport import chrome_cdp
from ozon_connector import server

URL = "https://www.ozon.ru/product/example-123/"


@pytest.fixture
def opened(monkeypatch):
    monkeypatch.setenv("OZON_OPEN_CARD_SKU", "123")
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
    payload = {
        "sku": "123",
        "title": "Example",
        "price": {"price": "150 ₽", "cardPrice": "100 ₽", "isAvailable": True},
        "name": "Store",
        "ids": ["42"],
        "about": ["EXAMPLE TRADING FZCO", "123456789012345"],
    }
    page = SimpleNamespace(url=URL, evaluate=AsyncMock(return_value=payload))
    context = SimpleNamespace(pages=[page])

    @asynccontextmanager
    async def attached():
        yield SimpleNamespace(contexts=[context])

    monkeypatch.setattr(chrome_cdp, "_attach_browser", attached)
    blocked = AsyncMock(side_effect=AssertionError("unexpected network fallback"))
    monkeypatch.setattr(server, "_fetch_composer", blocked)
    monkeypatch.setattr(server.official_api, "try_card", blocked)
    yield context, payload
    blocked.assert_not_awaited()


@pytest.mark.req("R-OZON-SELLER.open-card")
async def test_open_card_to_matching_seller(opened):
    context, _ = opened
    product = await server.ozon_card("123")
    assert product.price == 150 and product.card_price == 100 and product.is_available
    assert product.seller.seller_id == 42 and product.tier_used == "cdp_open_card"
    result = await server.ozon_seller(product.seller.seller_id)
    assert result.full_name == "EXAMPLE TRADING FZCO" and result.ogrn is None
    assert result.tier_used == product.tier_used
    assert context.pages[0].evaluate.await_count == 2
    with pytest.raises(ToolError, match="not_found"):
        await server.ozon_seller(43)


@pytest.mark.req("R-OZON-SELLER.open-card")
async def test_open_card_fails_closed(opened, monkeypatch):
    context, payload = opened
    page = context.pages[0]
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("456")
    page.url = "https://www.ozon.ru.evil.invalid/product/123/"
    with pytest.raises(ToolError, match="not_found"):
        await server.ozon_card("123")
    page.url = URL
    context.pages.append(page)
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("123")
    context.pages.pop()
    page.evaluate.assert_not_awaited()
    payload["ids"].append("43")
    assert (await server.ozon_card("123")).seller.seller_id is None
    with pytest.raises(ToolError, match="not_found"):
        await server.ozon_seller(42)
    payload["ids"] = ["42"]
    payload["sku"] = "321"
    with pytest.raises(ToolError, match="parser_drift"):
        await server.ozon_seller(42)
    monkeypatch.setenv("OZON_API_MODE", "official")
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("123")


@pytest.mark.req("R-OZON-SELLER.open-card", "R-NO-PERSONAL-DATA")
async def test_open_card_never_echoes_contact_or_driver_detail(opened):
    context, payload = opened
    payload["about"] = ["ООО Тест улица Лесная 1", "ИНН 0123456789"]
    result = await server.ozon_seller(42)
    assert result.full_name is None and "Лесная" not in result.model_dump_json()
    context.pages[0].evaluate.side_effect = ValueError("hidden@private.invalid")
    for call in (server.ozon_card("123"), server.ozon_seller(42)):
        with pytest.raises(ToolError) as caught:
            await call
        assert json.loads(str(caught.value))["error"] == "transport_down"
        assert "hidden@" not in str(caught.value)


@pytest.mark.req("R-OZON-SELLER.open-card")
@pytest.mark.parametrize("sku", ["0", " 123", "", "123/profile"])
async def test_bad_opt_in_does_not_enable_a_different_transport(monkeypatch, opened, sku):
    context, _ = opened
    monkeypatch.setenv("OZON_OPEN_CARD_SKU", sku)
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("123")
    context.pages[0].evaluate.assert_not_awaited()


@pytest.mark.req("R-OZON-SELLER.open-card", "R-HEALTH-CONTRACT")
async def test_challenge_and_customs_are_not_silent_success(opened, monkeypatch):
    _, payload = opened
    payload["duty"] = {"params": {"mode": "customsDuty"}, "textRs": [{"content": "~50 ₽"}]}
    product = await server.ozon_card("123")
    assert product.customs_duty_rub == 50 and not product.meta.healthy
    payload["challenge"] = True
    with pytest.raises(ToolError, match="challenge_required"):
        await server.ozon_seller(42)
    monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", False)
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("123")


@pytest.mark.req("R-OZON-SELLER.open-card", "R-NO-PERSONAL-DATA")
def test_open_card_projection_from_synthetic_html(tmp_path):
    from html import escape

    from mcp_core.domtest import JsdomUnavailable, run_extractor
    from ozon_connector.open_card import EXTRACT
    from ozon_connector.seller import parse_about

    title = {"text": "О магазине"}
    badge = {"common": {"action": {"params": {"sellerId": "42"}}}}
    items = [
        {"type": "text", "content": "EXAMPLE FZCO"},
        {"type": "newLine"},
        {"type": "text", "content": "Address: private"},
        {"type": "newLine"},
        {"type": "text", "content": "123456789012345"},
        {"type": "newLine"},
        {"type": "text", "content": "ИНН 0123456789"},
    ]
    seller = {
        "sellerCell": {"centerBlock": {"title": {"text": "Store"}}, "id": 97},
        "header": {"badge": {"subscribed": badge}},
        "trustFactors": [{"title": title, "tooltip": {"title": title, "subtitle": items}}],
    }
    widgets = {
        "webStickyProducts": {"sku": 123, "name": "Product", "seller": {"name": "Store", "link": "/seller/test-98/"}},
        "webCurrentSeller": seller,
        "webRecommendedSeller": {"sellerId": 99},
        "webProductHeading": {"title": "Product"},
        "webPrice": {"price": "150 ₽", "cardPrice": "100 ₽", "isAvailable": True},
    }
    path = tmp_path / "page.html"

    def project():
        html = f'<link rel="canonical" href="{URL}"><h1>Product</h1>Store О магазине<div data-widget="webPrice">150 ₽ 100 ₽</div><div data-widget="webAddToCart">В корзину</div>'
        for key, widget in widgets.items():
            html += f'<div id="state-{key}-1" data-state="{escape(json.dumps(widget))}"></div>'
        path.write_text(html, encoding="utf-8")
        js = "() => (" + EXTRACT + ')({sku:"123",disclosure:true})'
        try:
            return run_extractor(js, path, page_url=URL)
        except JsdomUnavailable as exc:
            pytest.skip(str(exc))

    result = project()
    assert result["ids"] == ["42"]
    assert result["about"] == ["EXAMPLE FZCO", "ИНН 0123456789"]
    assert parse_about(result["about"]) == ({"full_name": "EXAMPLE FZCO", "inn": "0123456789"}, [])
    assert "private" not in json.dumps(result)
    widgets["webPrice"]["price"] = "50 ₽"
    assert project() is None
    widgets["webPrice"]["price"] = "150 ₽"
    widgets["webStickyProducts"]["sku"] = 456
    assert project() is None


@pytest.mark.req("R-OZON-SELLER.open-card", "R-NO-FABRICATION")
def test_open_card_requires_rendered_price_and_buy_control(tmp_path):
    """Synthetic widget states stay fixed while only the rendered offer changes."""
    from html import escape

    from mcp_core.domtest import JsdomUnavailable, run_extractor
    from ozon_connector.open_card import EXTRACT

    state = {
        "webStickyProducts": {"sku": 123, "name": "Product", "seller": {"name": "Store", "id": 42}},
        "webCurrentSeller": {"sellerCell": {"centerBlock": {"title": {"text": "Store"}}}},
        "webProductHeading": {"title": "Product"},
        "webPrice": {"price": "150 ₽", "cardPrice": "100 ₽", "originalPrice": "500 ₽", "isAvailable": True},
    }
    path = tmp_path / "offer.html"
    path.write_text(
        f'<link rel="canonical" href="{URL}"><h1>Product</h1>Store О магазине<main></main>'
        + "".join(f'<div id="state-{k}-1" data-state="{escape(json.dumps(v))}"></div>' for k, v in state.items()),
        encoding="utf-8",
    )
    price = '<div data-widget="webPrice">150 ₽ 100 ₽ <s>500 ₽</s></div>'
    changed = '<div data-widget="webPrice">260 ₽</div>'
    cart = '<div data-widget="webAddToCart">В корзину</div>'
    no_stock = '<div data-widget="webAddToCart">Нет в наличии</div>'
    cases = {
        "current": price + cart,
        "hidden_first": f"<section hidden>{price}</section>{changed}{cart}",
        "hidden_stale": f'<section style="display:none">{changed}</section>{price}{cart}',
        "hidden_only": price.replace("<div", '<div style="display:none"') + cart,
        "opacity": f'<section style="opacity:0">{price}</section>{cart}',
        "concealed": f'<section style="content-visibility:hidden">{price}</section>{cart}',
        "struck": f'<section style="text-decoration:line-through">{price}</section>{cart}',
        "old_only": '<div data-widget="webPrice"><del>150 ₽</del> 260 ₽</div>' + cart,
        "conflict": price + changed + cart,
        "nested": price.replace("150 ₽", '<span style="visibility:hidden">150 ₽</span>260 ₽') + cart,
        "optional": price.replace("100 ₽", '<span style="opacity:0">100 ₽</span>') + cart,
        "restored": '<div data-widget="webPrice" style="visibility:hidden">260 ₽'
        '<span style="visibility:visible">150 ₽ 100 ₽</span></div>' + cart,
        "hidden_buy": price + f'<div style="display:none">{cart}</div>' + no_stock,
        "inert": price + f'<div aria-hidden="true">{cart}</div>' + no_stock,
        "disabled": price + cart.replace("В корзину", "<button disabled>Купить</button>") + no_stock,
    }
    # Reuse one jsdom process, evaluating the production extractor anew on each DOM.
    js = (
        "() => { const run = (" + EXTRACT + "); const offers = " + json.dumps(cases) + ";"
        "return Object.fromEntries(Object.entries(offers).map(([name, html]) => {"
        "document.querySelector('main').innerHTML = html;"
        "return [name, run({sku:'123', disclosure:false})?.price ?? null]; })); }"
    )
    try:
        results = run_extractor(js, path, page_url=URL)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))
    full = state["webPrice"]
    expected = {
        "current": full,
        "hidden_stale": full,
        "optional": {k: v for k, v in full.items() if k != "cardPrice"},
        "restored": {k: v for k, v in full.items() if k != "originalPrice"},
    }
    assert results == {name: expected.get(name) for name in cases}


@pytest.mark.req("R-OZON-SELLER.open-card", "R-OZON-SELLER.disclosure")
def test_open_card_keeps_all_seller_labels_and_guards_malformed_canonical(tmp_path):
    """Open-card About filter matches seller.py labels; malformed canonical yields null (parser_drift)."""
    from html import escape

    from mcp_core.domtest import JsdomUnavailable, run_extractor
    from ozon_connector.open_card import EXTRACT
    from ozon_connector.seller import parse_about

    title = {"text": "О магазине"}
    badge = {"common": {"action": {"params": {"sellerId": "42"}}}}
    items = [
        {"type": "text", "content": "Store"},
        {"type": "newLine"},
        {"type": "text", "content": "Наименование юридического лица: ООО Ромашка"},
        {"type": "newLine"},
        {"type": "text", "content": "Единый код социального кредита: 91310000MA1FL3B78X"},
    ]
    widgets = {
        "webStickyProducts": {"sku": 123, "name": "Product", "seller": {"name": "Store"}},
        "webCurrentSeller": {
            "sellerCell": {"centerBlock": {"title": {"text": "Store"}}},
            "header": {"badge": {"subscribed": badge}},
            "trustFactors": [{"title": title, "tooltip": {"title": title, "subtitle": items}}],
        },
        "webProductHeading": {"title": "Product"},
        "webPrice": {"price": "150 ₽", "isAvailable": True},
    }
    path = tmp_path / "about_labels.html"
    body = (
        '<h1>Product</h1>Store О магазине<div data-widget="webPrice">150 ₽</div>'
        '<div data-widget="webAddToCart">В корзину</div>'
        + "".join(f'<div id="state-{k}-1" data-state="{escape(json.dumps(v))}"></div>' for k, v in widgets.items())
    )
    path.write_text(f'<link rel="canonical" href="{URL}">' + body, encoding="utf-8")
    try:
        result = run_extractor("() => (" + EXTRACT + ')({sku:"123",disclosure:true})', path, page_url=URL)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))
    assert parse_about(result["about"]) == (
        {"full_name": "ООО Ромашка", "uscc": "91310000MA1FL3B78X"},
        [],
    )

    bad_path = tmp_path / "bad_canonical.html"
    bad_path.write_text('<link rel="canonical" href="http://[::invalid]">' + body, encoding="utf-8")
    bad_result = run_extractor("() => (" + EXTRACT + ')({sku:"123",disclosure:false})', bad_path, page_url=URL)
    assert bad_result is None


@pytest.mark.req("R-LIVE-BUDGET", "R-OZON-SELLER.disclosure", "R-OZON-CDP-FAILURE-HINT")
async def test_composer_reraises_budget_exhausted_and_omits_empty_last_error(monkeypatch):
    """_fetch_composer never swallows live_budget.BudgetExhausted; err_limit=0 omits trailing Last error."""
    import sys

    class _FakeBudgetExhausted(RuntimeError):
        pass

    monkeypatch.setitem(sys.modules, "live_budget", SimpleNamespace(BudgetExhausted=_FakeBudgetExhausted))
    server._cache.clear()
    monkeypatch.setattr(server, "_polite_wait", AsyncMock())

    # 1) Tier-1 raises BudgetExhausted -> must propagate, never fall through to CDP.
    cdp_mock = AsyncMock(side_effect=AssertionError("must not fall through to CDP after BudgetExhausted"))
    monkeypatch.setattr(server, "_run_sync_bounded", AsyncMock(side_effect=_FakeBudgetExhausted("tier1 cap")))
    monkeypatch.setattr(server, "_cdp_fetch_json", cdp_mock)
    with pytest.raises(_FakeBudgetExhausted):
        await server._fetch_composer("/product/123/", None)
    cdp_mock.assert_not_awaited()

    # 2) Tier-1 403, Tier-2 CDP raises BudgetExhausted -> must propagate, not return (0, ..., 'cdp_failed').
    monkeypatch.setattr(server, "_run_sync_bounded", AsyncMock(return_value=(403, "blocked")))
    monkeypatch.setattr(server, "_cdp_fetch_json", AsyncMock(side_effect=_FakeBudgetExhausted("tier2 cap")))
    with pytest.raises(_FakeBudgetExhausted):
        await server._fetch_composer("/product/123/", None)

    # 3) err_limit=0 (ozon_seller) must not leave a trailing 'Last error: '.
    for tier in ("cdp", "cdp_failed"):
        msg = server._all_tiers_failed_error(tier, "secret disclosure body", 0).to_dict()["message"]
        assert "secret" not in msg
        assert "Last error:" not in msg
