"""Offline tests for Multi-Item Shopping Basket Comparison (compare_basket).

START_MODULE_CONTRACT
PURPOSE: Prove R-COMPARE-BASKET and R-NO-FABRICATION: pure basket aggregation (per-item comparable
         best offer, per-store comparable prices, single_store_totals with full-coverage ranking and
         never 0 for missing items, optimal split_basket_total_rub and split_savings_rub vs cheapest
         full-coverage store or None), bounded concurrency, input/preset validation, ToolAnnotations,
         guide://compare/compare_basket and ANSWER_CHAR_LIMIT JSON bounding.
SCOPE: Pure compare_connector.basket functions and compare_basket through FastMCP Client with stubbed sources; no network.
DEPENDS: pytest; asyncio; json; fastmcp.Client; compare_connector.{basket, decide, models_output, server}.
LINKS: M-COMPARE; M-COMPARE-BASKET; M-COMPARE-DECIDE; R-COMPARE-BASKET; R-NO-FABRICATION; R-INTERFACE-GUARDS.output-size.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_aggregate_basket_*: Verify full vs partial store totals, split optimal total, savings, comparability and never-zero.
  test_fit_basket_response_*: Verify ANSWER_CHAR_LIMIT (40,000 chars) bounding without corrupting totals.
  test_compare_basket_validation_*: Verify item count/length/duplicate, preset, deselection and sort_by guards.
  test_compare_basket_concurrency_and_mcp_wire: Verify bounded concurrency, presets, unit_price, annotations and guide URI.
END_MODULE_MAP
"""

from __future__ import annotations

import asyncio
import json

import pytest
from compare_connector import basket, server
from compare_connector.decide import ANSWER_CHAR_LIMIT, ResponseOptions, build_response
from compare_connector.models_output import CompareResponse, MarketOffer, SourceOutcome
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.resources import guide_uri


def _compare_resp(
    query: str,
    sources: list[str],
    offers_by_source: dict[str, list[MarketOffer]],
    *,
    sort_by: str = "price",
    in_stock_only: bool = False,
) -> CompareResponse:
    results = [(SourceOutcome(source=s, status="ok"), offers_by_source.get(s, [])) for s in sources]
    return build_response(
        query,
        results,
        ResponseOptions(
            active=sources,
            missing=[],
            in_stock_only=in_stock_only,
            sort_by=sort_by,  # type: ignore[arg-type]
            server_version="test",
        ),
    )


# START_BLOCK_PURE_BASKET_MATH_TESTS
@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.math", "R-NO-FABRICATION")
def test_aggregate_basket_ranks_full_coverage_first_and_computes_split_savings() -> None:
    sources = ["dns", "citilink", "regard", "kns"]
    items = ["Ryzen 7 9700X OEM", "SSD Samsung 990 PRO 1TB"]

    resp_cpu = _compare_resp(
        items[0],
        sources,
        {
            "dns": [
                # Cheaper wrong variant (9700X BOX / accessory) must NOT win DNS's comparable price!
                MarketOffer(source="dns", product_id="d-case", title="Чехол для Ryzen 7 9700X OEM", price_rub=500.0),
                MarketOffer(
                    source="dns", product_id="d-cpu", title="Процессор AMD Ryzen 7 9700X OEM", price_rub=31000.0
                ),
            ],
            "citilink": [
                MarketOffer(
                    source="citilink", product_id="c-cpu", title="Процессор AMD Ryzen 7 9700X OEM", price_rub=33000.0
                ),
            ],
            "regard": [
                MarketOffer(
                    source="regard", product_id="r-cpu", title="Процессор AMD Ryzen 7 9700X OEM", price_rub=29000.0
                ),
            ],
            "kns": [],
        },
    )
    resp_ssd = _compare_resp(
        items[1],
        sources,
        {
            "dns": [
                MarketOffer(source="dns", product_id="d-ssd", title="SSD Samsung 990 PRO 1TB", price_rub=15000.0),
            ],
            "citilink": [
                MarketOffer(source="citilink", product_id="c-ssd", title="SSD Samsung 990 PRO 1TB", price_rub=12000.0),
            ],
            "regard": [],
            "kns": [],
        },
    )

    result = basket.aggregate_basket(
        items,
        [resp_cpu, resp_ssd],
        sources_queried=sources,
        server_version="test",
    )

    # Full coverage: citilink (45 000) beats dns (46 000); partial regard (29 000, 1/2) comes AFTER full coverage; kns (0/2 -> None) last!
    assert [s.source for s in result.single_store_totals] == ["citilink", "dns", "regard", "kns"]
    by_store = {s.source: s for s in result.single_store_totals}

    assert by_store["citilink"].complete_coverage is True
    assert by_store["citilink"].total_rub == 45000.0
    assert by_store["citilink"].missing_items == []

    assert by_store["dns"].complete_coverage is True
    assert by_store["dns"].total_rub == 46000.0  # accessory 500 RUB excluded!

    assert by_store["regard"].complete_coverage is False
    assert by_store["regard"].matched_items == [items[0]]
    assert by_store["regard"].missing_items == [items[1]]
    assert by_store["regard"].total_rub == 29000.0

    # R-NO-FABRICATION: 0 matched items -> total_rub is None, NEVER 0!
    assert by_store["kns"].complete_coverage is False
    assert by_store["kns"].matched_items == []
    assert by_store["kns"].missing_items == items
    assert by_store["kns"].total_rub is None

    assert result.best_single_store == "citilink"
    assert result.best_single_store_total_rub == 45000.0
    # Split basket: regard CPU (29 000) + citilink SSD (12 000) = 41 000 -> saves 4 000 vs citilink (45 000)
    assert result.split_complete is True
    assert result.split_missing_items == []
    assert result.split_basket_total_rub == 41000.0
    assert result.split_savings_rub == 4000.0


@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.math", "R-NO-FABRICATION")
def test_aggregate_basket_sets_savings_none_when_no_store_covers_all_items() -> None:
    sources = ["dns", "regard"]
    items = ["CPU Alpha", "GPU Beta"]
    resp1 = _compare_resp(
        items[0],
        sources,
        {"dns": [MarketOffer(source="dns", product_id="1", title="CPU Alpha", price_rub=10000.0)], "regard": []},
    )
    resp2 = _compare_resp(
        items[1],
        sources,
        {"dns": [], "regard": [MarketOffer(source="regard", product_id="2", title="GPU Beta", price_rub=25000.0)]},
    )

    result = basket.aggregate_basket(items, [resp1, resp2], sources_queried=sources, server_version="test")
    assert result.best_single_store is None
    assert result.best_single_store_total_rub is None
    assert result.split_complete is True
    assert result.split_basket_total_rub == 35000.0
    assert result.split_savings_rub is None
    assert any("incomplete_coverage" in w for w in result.warnings)


@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.math", "R-NO-FABRICATION")
def test_aggregate_basket_never_substitutes_zero_when_an_item_is_unmatched_everywhere() -> None:
    sources = ["dns"]
    items = ["CPU Alpha", "Unobtainium 9999"]
    resp1 = _compare_resp(
        items[0],
        sources,
        {"dns": [MarketOffer(source="dns", product_id="1", title="CPU Alpha", price_rub=10000.0)]},
    )
    resp2 = _compare_resp(items[1], sources, {"dns": []})

    result = basket.aggregate_basket(items, [resp1, resp2], sources_queried=sources, server_version="test")
    assert result.split_complete is False
    assert result.split_missing_items == [items[1]]
    assert result.split_basket_total_rub == 10000.0
    assert result.split_savings_rub is None
    assert result.items[1].best_offer is None
    assert result.items[1].store_prices_rub == {}


@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.tool", "R-INTERFACE-GUARDS.output-size")
def test_fit_basket_response_bounds_oversized_payload_under_40k() -> None:
    sources = [f"store_{i}" for i in range(12)]
    items = [f"Товар номер {i}" for i in range(15)]
    responses = [
        _compare_resp(
            q,
            sources,
            {
                s: [
                    MarketOffer(
                        source=s,
                        product_id=f"{s}-{idx}",
                        title=f"{q} " + ("очень длинное описание товара " * 20),
                        price_rub=1000.0 + idx * 10,
                        url=f"https://example.invalid/{s}/" + ("segment/" * 30) + str(idx),
                    )
                ]
                for idx, s in enumerate(sources)
            },
        )
        for q in items
    ]
    raw = basket.aggregate_basket(items, responses, sources_queried=sources, server_version="test")
    bloated = raw.model_copy(
        update={
            "items": [
                it.model_copy(update={"warnings": [f"warn_{j}: " + ("x" * 200) for j in range(15)]}) for it in raw.items
            ]
        }
    )
    assert len(json.dumps(bloated.model_dump(mode="json"), ensure_ascii=False)) > ANSWER_CHAR_LIMIT

    fitted = basket.fit_basket_response(bloated, limit=ANSWER_CHAR_LIMIT)
    assert len(json.dumps(fitted.model_dump(mode="json"), ensure_ascii=False)) <= ANSWER_CHAR_LIMIT
    # Numeric totals must stay exact
    assert fitted.split_basket_total_rub == raw.split_basket_total_rub
    assert fitted.best_single_store_total_rub == raw.best_single_store_total_rub
    assert any(w.startswith("info:basket_trimmed:") for w in fitted.warnings)


# END_BLOCK_PURE_BASKET_MATH_TESTS


# START_BLOCK_TOOL_AND_WIRE_TESTS
@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.tool")
@pytest.mark.parametrize(
    "bad_items",
    [
        [],
        ["only one item"],
        [f"item {i}" for i in range(16)],
        ["valid item", "x"],
        ["молоко 1 л", "Молоко 1 л"],
    ],
)
async def test_compare_basket_rejects_invalid_items_before_io(
    monkeypatch: pytest.MonkeyPatch, bad_items: list[str]
) -> None:
    called = False

    async def fail_search(query: str, limit: int) -> list[MarketOffer]:
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"dns": fail_search})
    monkeypatch.setattr(server, "SOURCES", {"dns": object()})
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)

    with pytest.raises(ToolError) as exc_info:
        await server.compare_basket(items=bad_items, sources=["dns"])
    assert json.loads(str(exc_info.value))["error"] == "bad_request"
    assert called is False


@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.tool", "R-SOURCE-CATEGORY-PRESETS.selection")
async def test_compare_basket_bounds_concurrency_supports_presets_and_exposes_mcp_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_flight = 0
    max_in_flight = 0
    batch_full = asyncio.Event()
    release = asyncio.Event()

    async def fake_dns(query: str, limit: int) -> list[MarketOffer]:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            if in_flight == 2:
                batch_full.set()
                release.set()
            elif not release.is_set():
                await asyncio.wait_for(release.wait(), timeout=2.0)
            return [MarketOffer(source="dns", product_id=f"d-{query}", title=query, price_rub=1000.0)]
        finally:
            in_flight -= 1

    async def fake_regard(query: str, limit: int) -> list[MarketOffer]:
        return [MarketOffer(source="regard", product_id=f"r-{query}", title=query, price_rub=900.0)]

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"dns": fake_dns, "regard": fake_regard})
    monkeypatch.setattr(server, "SOURCES", {"dns": object(), "regard": object()})
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "2")

    items = [f"Товар {i} 1 кг" for i in range(6)]
    async with Client(server.mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert "compare_basket" in tools
        tool = tools["compare_basket"]
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True

        guide = (await client.read_resource(guide_uri("compare_basket")))[0].text
        assert guide.startswith("# compare_basket\n\n## Return Format")

        reply = await client.call_tool(
            "compare_basket",
            {"items": items, "sources": ["@hardware"], "sort_by": "unit_price"},
        )
    data = reply.structured_content
    assert data is not None
    assert batch_full.is_set()
    assert max_in_flight == 2
    assert data["best_single_store"] == "regard"
    assert data["best_single_store_total_rub"] == 5400.0
    assert data["split_basket_total_rub"] == 5400.0
    assert data["split_savings_rub"] == 0.0
    assert data["complete"] is True


@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.math", "R-NO-FABRICATION")
async def test_basket_models_guard_overflow_and_runner_cancels_siblings_on_failure() -> None:
    from compare_connector.basket import BasketOfferRef, BasketResponse, StoreBasketTotal, run_compare_basket

    huge_ref = BasketOfferRef(
        source="dns",
        price_rub=10**400,  # type: ignore[arg-type]
        unit_price_rub=float("inf"),
        package_quantity=float("nan"),
    )
    assert huge_ref.price_rub is None
    assert huge_ref.unit_price_rub is None
    assert huge_ref.package_quantity is None

    huge_store = StoreBasketTotal(source="dns", total_rub=10**400)  # type: ignore[arg-type]
    assert huge_store.total_rub is None

    huge_resp = BasketResponse(
        best_single_store_total_rub=10**400,  # type: ignore[arg-type]
        split_basket_total_rub=0.0,
        split_savings_rub=10**400,  # type: ignore[arg-type]
    )
    assert huge_resp.best_single_store_total_rub is None
    assert huge_resp.split_basket_total_rub is None
    assert huge_resp.split_savings_rub is None

    started = asyncio.Event()
    cancelled = False

    async def flaky_price(item: str) -> CompareResponse:
        nonlocal cancelled
        if item == "slow item":
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled = True
                raise
        await started.wait()
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await run_compare_basket(
            ["slow item", "failing item"],
            flaky_price,
            sources_queried=["dns"],
            concurrency=2,
        )
    assert cancelled is True


@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.tool", "R-COMPARE-BASKET.math")
async def test_compare_basket_keeps_all_stores_when_verbose_offers_exceed_single_item_answer_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 12 stores x 10 verbose offers each (~120 offers) exceeds ANSWER_CHAR_LIMIT (40_000) in a single
    # CompareResponse; compare_basket must NOT let per-item _fit_answer drop valid stores before aggregating.
    store_names = [f"s{idx:02d}" for idx in range(12)]
    impls = {}
    for s_idx, store in enumerate(store_names):

        async def _search(query: str, limit: int, _store: str = store, _s_idx: int = s_idx) -> list[MarketOffer]:
            return [
                MarketOffer(
                    source=_store,
                    product_id=f"{_store}-{i}",
                    title=f"{query} премиум серия {_store} модель {i} " + ("описание " * 25),
                    price_rub=1000.0 + _s_idx * 50.0 + i,
                    url=f"https://example.invalid/{_store}/item/{i}/" + ("x" * 120),
                )
                for i in range(limit)
            ]

        impls[store] = _search

    monkeypatch.setattr(server, "_SEARCH_IMPLS", impls)
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(store_names, object()))
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)

    basket = await server.compare_basket(
        items=["Кофе арабика 1 кг", "Молоко 1 л"],
        sources=store_names,
        per_source_limit=10,
    )
    assert len(basket.single_store_totals) == 12
    assert all(row.complete_coverage is True for row in basket.single_store_totals)
    assert all(row.missing_items == [] for row in basket.single_store_totals)
    assert basket.best_single_store == "s00"


@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.tool", "R-INTERFACE-GUARDS.output-size")
def test_fit_basket_response_preserves_full_urls_and_respects_exact_boundary_limit() -> None:
    long_url = "https://www.wildberries.ru/catalog/" + ("a" * 180) + "-123456789/detail.aspx"
    items = [f"Позиция {i}" for i in range(10)]
    stores = [f"store_{s}" for s in range(12)]
    responses = [
        CompareResponse(
            query=q,
            sources_queried=stores,
            sources_ok=stores,
            complete=True,
            offers=[
                MarketOffer(
                    source=s,
                    product_id=f"{s}-{idx}",
                    title=f"{q} " + ("подробное описание " * 8),
                    price_rub=100.0 + idx + s_idx,
                    url=long_url,
                )
                for s_idx, s in enumerate(stores)
            ],
            cheapest_comparable=MarketOffer(
                source=stores[0],
                product_id=f"{stores[0]}-{idx}",
                title=f"{q} " + ("подробное описание " * 8),
                price_rub=100.0 + idx,
                url=long_url,
            ),
            source_outcomes=[SourceOutcome(source=s, status="ok") for s in stores],
            warnings=[f"source_warning:s{w}: " + ("w" * 240) for w in range(3)],
        )
        for idx, q in enumerate(items)
    ]
    raw = basket.aggregate_basket(items, responses, sources_queried=stores)

    # Repro 1: trimming must NEVER slice URLs or titles mid-string.
    trimmed = basket.fit_basket_response(raw, limit=8_000)
    assert len(json.dumps(trimmed.model_dump(mode="json"), ensure_ascii=False)) <= 8_000
    for item in trimmed.items:
        if item.best_offer is not None:
            assert item.best_offer.url == long_url
            assert item.best_offer.url.endswith("-123456789/detail.aspx")

    # Repro 2: exact boundary just above stage-1 size (where appending info:basket_trimmed used to push over limit).
    without_item_warnings = raw.model_copy(
        update={"items": [item.model_copy(update={"warnings": []}) for item in raw.items]}
    )
    stage1_size = len(json.dumps(without_item_warnings.model_dump(mode="json"), ensure_ascii=False))
    boundary_limit = stage1_size + 10
    at_boundary = basket.fit_basket_response(raw, limit=boundary_limit)
    actual_size = len(json.dumps(at_boundary.model_dump(mode="json"), ensure_ascii=False))
    assert actual_size <= boundary_limit
    assert any(w.startswith("info:basket_trimmed:") for w in at_boundary.warnings)


@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.math", "R-NO-FABRICATION")
async def test_compare_basket_unit_price_pack_mismatch_reports_null_savings_and_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_ozon(query: str, limit: int) -> list[MarketOffer]:
        if "кофе" in query:
            return [MarketOffer(source="ozon", product_id="o-c", title="Кофе зерновой 1 кг", price_rub=1000.0)]
        return [MarketOffer(source="ozon", product_id="o-m", title="Молоко 1 л", price_rub=100.0)]

    async def fake_wb(query: str, limit: int) -> list[MarketOffer]:
        if "кофе" in query:
            return [MarketOffer(source="wildberries", product_id="w-c", title="Кофе зерновой 250 г", price_rub=300.0)]
        return [MarketOffer(source="wildberries", product_id="w-m", title="Молоко 1 л", price_rub=100.0)]

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"ozon": fake_ozon, "wildberries": fake_wb})
    monkeypatch.setattr(server, "SOURCES", {"ozon": object(), "wildberries": object()})
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)

    basket = await server.compare_basket(
        items=["кофе зерновой", "молоко 1 л"],
        sources=["ozon", "wildberries"],
        sort_by="unit_price",
    )
    assert basket.best_single_store == "wildberries"
    assert basket.best_single_store_total_rub == 400.0
    assert basket.split_basket_total_rub == 1100.0
    assert basket.split_savings_rub is None
    assert any(w.startswith("unit_price_pack_mismatch:") for w in basket.warnings)


# END_BLOCK_TOOL_AND_WIRE_TESTS
