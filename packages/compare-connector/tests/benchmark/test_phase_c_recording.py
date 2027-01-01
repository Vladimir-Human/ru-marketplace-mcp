"""Synthetic Phase C searches through the capture hook, audit writer and A7 replay.

START_MODULE_CONTRACT
PURPOSE: Prove every planned comparison source records its native answer, not a substitute error.
SCOPE: Both cycles of the offline planner, typed listing/card doubles and the real compare adapters.
DEPENDS: live_audit, replay, connector output models, pytest; stdlib json,pathlib,types.
LINKS: M-COMPARE-RECORDING, M-LIVE-AUDIT, R-COMPARE-BENCHMARK-REPLAY.record, R-COMPARE-BENCHMARK-REPLAY.replay.
START_MODULE_MAP
  _answers: Native responses with price, identity, privacy and region counterexamples.
  _record: Capture one fake comparison at the tool boundary and read the audit writer’s result.
  test_*: End-to-end replay, missing evidence, conditional prices and sparse card evidence.
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import replay
from aliexpress_connector.models_output import AliSearchResponse
from avito_connector.models_output import AvitoSearchResponse
from bit28_connector.models_output import Bit28SearchResponse
from citilink_connector.models_output import CitilinkSearchResponse
from compday_connector.models_output import CompdayCardResponse, CompdaySearchResponse
from dns_connector.models_output import DnsSearchResponse
from eldorado_connector.models_output import EldoradoSearchResponse
from fastmcp.exceptions import ToolError
from kns_connector.models_output import KnsSearchResponse
from lamoda_connector.models_output import LamodaSearchResponse
from megamarket_connector.models_output import MegamarketSearchResponse
from mvideo_connector.models_output import MvideoSearchResponse
from nix_connector.models_output import NixSearchResponse
from onlinetrade_connector.models_output import OnlinetradeSearchResponse
from ozon_connector.models_output import OzonCardResponse, OzonSearchResponse
from priceru_connector.models_output import PriceRuSearchResponse
from regard_connector.models_output import RegardSearchResponse
from taobao_connector.models_output import TaobaoSearchResponse
from vseinstrumenti_connector.models_output import VseinstrumentiSearchResponse
from wb_connector.models_output import WbSearchResponse
from yandex_connector.models_output import YandexSearchResponse
from youla_connector.models_output import YoulaSearchResponse

# START_BLOCK_NATIVE_ANSWERS
QUERY = "iphone 16 128gb"
STAMP = "2026-12-31T10:00:00Z"
PRIVATE = "synthetic-private"
YOULA_ID = "a1b2c3d4e5f6070809101112"
IMAGE = "https://cdn.example/item.jpg?width=310"
RATING = {"rating": 4.5, "review_count": 12}
RETAIL = {"title": QUERY, "price_rub": 550, "is_available": True, "image_url": IMAGE, **RATING}
# Expected data is independent of SOURCE_PLANS. Keys here are the adapter reads, not model dumps.
CATALOGUE = {
    "regard": (
        RegardSearchResponse,
        [
            {
                "product_id": "101",
                "title": QUERY,
                "brand": "Test",
                "price_rub": 510,
                **RATING,
                "in_stock": True,
                "url": "https://www.regard.ru/product/101",
                "image": IMAGE,
            }
        ],
    ),
    "compday": (
        CompdaySearchResponse,
        [
            {
                "product_id": "102",
                "title": QUERY,
                "price_cash_rub": 80,
                "in_stock": None,
                "url": "https://www.compday.ru/catalog/102.htm",
                "image": IMAGE,
            }
        ],
    ),
    "bit28": (
        Bit28SearchResponse,
        [
            {
                "product_id": "",
                "slug": "model-103",
                "sku": "sku-103",
                "title": QUERY,
                "brand": "Test",
                "price_rub": 3,
                "price_kind": "cash",
                **RATING,
                "in_stock": True,
                "url": "https://28bit.ru/model-103/",
                "image": IMAGE,
            }
        ],
    ),
    "mvideo": (
        MvideoSearchResponse,
        [
            {
                **RETAIL,
                "product_id": "104",
                "seller": "Test Shop",
                "brand": "Test",
                "url": "https://www.mvideo.ru/products/model-104",
            }
        ],
    ),
    "eldorado": (EldoradoSearchResponse, [{**RETAIL, "product_id": "105", "url": "https://www.eldorado.ru/cat/105/"}]),
    "priceru": (
        PriceRuSearchResponse,
        [
            {
                "item_id": "106",
                "item_type": "model",
                "title": QUERY,
                "brand": "Test",
                "shop_name": None,
                "price_rub": None,
                "min_price_rub": 5,
                **RATING,
                "in_stock": True,
                "url": "https://price.ru/model-106/",
                "image_url": IMAGE,
            },
            {
                "item_id": "offer:116",
                "item_type": "offer",
                "title": QUERY,
                "brand": None,
                "shop_name": "Test Shop",
                "price_rub": 490,
                "min_price_rub": None,
                **RATING,
                "in_stock": True,
                "url": None,
                "image_url": IMAGE,
            },
        ],
    ),
    "youla": (
        YoulaSearchResponse,
        [
            {
                "item_id": YOULA_ID,
                "title": QUERY,
                "price_rub": 570,
                "url": f"https://youla.ru/p{YOULA_ID}",
                "image_url": IMAGE,
            }
        ],
    ),
    "kns": (
        KnsSearchResponse,
        [
            {
                "product_id": "108",
                "slug": "model-108",
                "title": QUERY,
                "price_rub": None,
                "club_price_rub": 6,
                **RATING,
                "in_stock": True,
                "url": "https://www.kns.ru/product/model-108/",
                "image": IMAGE,
            }
        ],
    ),
    "nix": (
        NixSearchResponse,
        [
            {
                "good_id": "109",
                "title": QUERY,
                "price_rub": 520,
                "superprice_rub": 7,
                "in_stock": True,
                "url": "https://www.nix.ru/catalog/model_109.html",
            }
        ],
    ),
    "onlinetrade": (
        OnlinetradeSearchResponse,
        [
            {
                **RETAIL,
                "product_id": "110",
                "club_price_rub": 8,
                "url": "https://www.onlinetrade.ru/catalog/model-110.html",
            }
        ],
    ),
    "vseinstrumenti": (
        VseinstrumentiSearchResponse,
        [{**RETAIL, "product_id": "111", "url": "https://www.vseinstrumenti.ru/product/model-111/"}],
    ),
}


def _answers() -> dict[str, Any]:
    tile = {"title": QUERY, "price_rub": 500}
    answers = {
        "wildberries": WbSearchResponse(items=[{"name": QUERY, "nm_id": 100001, "price_rub": 500}]),
        "ozon": OzonSearchResponse(items=[{"title": QUERY, "sku": 100002, "price": 420, "price_kind": "card"}]),
        "yandex_market": YandexSearchResponse(items=[{**tile, "product_id": "100003"}]),
        "avito": AvitoSearchResponse(items=[{**tile, "item_id": 100004}]),
        "taobao": TaobaoSearchResponse(items=[{"title": QUERY, "item_id": "100005", "price_cny": 10}]),
        "megamarket": MegamarketSearchResponse(items=[{**tile, "item_id": "100006"}]),
        "lamoda": LamodaSearchResponse(items=[{**tile, "sku": "100007"}]),
        "dns": DnsSearchResponse(items=[{**tile, "product_id": "100008"}]),
        "citilink": CitilinkSearchResponse(items=[{**tile, "product_id": "100009"}]),
        "aliexpress": AliSearchResponse(items=[{**tile, "item_id": "100010"}]),
    }
    for source, (model, expected) in CATALOGUE.items():
        rows = [dict(row) for row in expected]
        for row in rows:
            if source == "youla":
                row.update(
                    city=PRIVATE, distance_text=PRIVATE, url=f"https://youla.ru/{PRIVATE}/phones/model-{YOULA_ID}"
                )
            if row["url"]:
                row["url"] += f"?city={PRIVATE}#{PRIVATE}"
            for image in ("image", "image_url"):
                if image in row:
                    row[image] += f"&region_id={PRIVATE}#{PRIVATE}"
        extra = {
            "priceru": {"region_id": 834731},
            "youla": {"city_id": "a" * 24, "next_cursor": PRIVATE},
            "nix": {"store": PRIVATE},
        }
        answers[source] = model(items=rows, **extra.get(source, {}))
    return answers


def _tool(answer: Any) -> Any:
    async def respond(**kwargs: Any) -> Any:
        if isinstance(answer, Exception):
            raise answer
        return answer

    return respond


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch, ali_quote_without_fx: None) -> Any:
    monkeypatch.syspath_prepend(str(replay.ROOT / "scripts"))
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.delenv("MCP_PRICE_HISTORY_DB", raising=False)
    monkeypatch.delenv("MARKETPLACE_PRICE_HISTORY_DB", raising=False)
    import live_audit

    monkeypatch.setattr(live_audit.compare_recording, "now", lambda: STAMP)
    return live_audit


async def _record(
    audit: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: dict, cards: dict
) -> tuple[Any, dict]:
    cases = audit.load_cases()
    modules = {}
    for source, response in answers.items():
        case = cases["fixed_queries"][source]
        tools = {case["listing"]["tool"]: _tool(response)}
        if source in cards:
            tools[case["card"]["tool"]] = _tool(cards[source])
        modules[source] = SimpleNamespace(**tools)
    captures = tmp_path / "answers"
    replay.RECORDING.capture_sources(captures, modules)
    monkeypatch.setattr(replay.server, "SOURCES", modules)
    args = {"query": QUERY, "sources": list(answers)}
    original = await replay.server.compare_prices(**args)
    call = {"key": "C:1", "args": args}
    row = {"result": original.model_dump(mode="json")}
    path = audit._record_comparison(call, captures, set(), row, tmp_path / "records", "synthetic-")
    assert path is not None
    assert not list(captures.glob("*.json"))
    text = path.read_text(encoding="utf-8")
    assert PRIVATE not in text and "834731" not in text and "a" * 24 not in text
    return original, json.loads(text)


# END_BLOCK_NATIVE_ANSWERS
# START_BLOCK_BENCHMARK_REPLAY


@pytest.mark.req("R-COMPARE-BENCHMARK-REPLAY.record", "R-COMPARE-BENCHMARK-REPLAY.replay")
async def test_all_phase_c_searches_round_trip_through_the_benchmark(audit, tmp_path, monkeypatch) -> None:
    """All planned sources must have real typed answers, not error entries synthesized from success."""
    cases = audit.load_cases()
    answers = _answers()
    assert len(answers) == 21
    for cycle in (1, 2):
        for run in range(1, 9):
            call = audit.plan_run(cases, {}, {}, "C", run, cycle=cycle)[0]
            assert call["args"]["sources"] == list(answers)
    cards = {
        "ozon": OzonCardResponse(price=460, card_price=420),
        "compday": CompdayCardResponse(
            product_id="102",
            price_rub=350,
            price_cash_rub=75,
            in_stock=True,
            description=PRIVATE,
            specs={PRIVATE: PRIVATE},
        ),
    }
    original, recording = await _record(audit, tmp_path, monkeypatch, answers, cards)
    sources = recording["sources"]
    assert original.complete and len(original.source_outcomes) == 21
    assert recording["schema"] == 1 and list(sources) == sorted(answers)
    assert {s: entry["error"] for s, entry in sources.items() if "error" in entry} == {}
    assert set(replay.RECORDING.SOURCE_PLANS) == set(answers)
    assert sources["compday"]["cards"] == {
        "102": {"response": {"product_id": "102", "price_rub": 350, "price_cash_rub": 75, "in_stock": True}}
    }
    assert sources["ozon"]["cards"] == {"100002": {"response": {"price": 460, "card_price": 420}}}
    for source, (_, expected) in CATALOGUE.items():
        payload = sources[source]["response"]
        assert payload["items"] == expected
        typed = replay.rebuild(source, payload)
        assert type(typed) is type(answers[source])
        assert type(typed.items[0]) is type(answers[source].items[0])
        assert replay.RECORDING.cut_response(source, typed) | {"observed_at": payload["observed_at"]} == payload
    result = await replay.replay(recording)
    assert result.complete and result.sources_queried == list(sources)
    assert result.total_offers == original.total_offers == 22
    outcomes = {o.source: o for o in result.source_outcomes}
    assert {s: (o.status, o.error_code, o.offers_returned) for s, o in outcomes.items()} == {
        name: ("ok", None, len(answer.items)) for name, answer in answers.items()
    }
    assert outcomes["priceru"].region == "R1" and outcomes["youla"].region == "R2"
    assert not any(w.startswith("info:mixed_regions") for w in result.warnings)
    for answer in (original, result):
        assert (answer.cheapest.source, answer.cheapest.product_id, answer.cheapest.price_rub) == (
            "compday",
            "102",
            350,
        )
        assert answer.cheapest.in_stock is True


@pytest.mark.req("R-COMPARE-BENCHMARK-REPLAY.record")
@pytest.mark.parametrize("status", ["ok", "unhealthy"])
def test_answered_search_without_capture_is_not_an_error_code(status: str) -> None:
    outcomes = [{"source": "bit28", "status": status, "offers_returned": 0}]
    with pytest.raises(ValueError, match="bit28"):
        replay.RECORDING.assemble_recording(QUERY, STAMP, [], outcomes)


@pytest.mark.req("R-COMPARE-BENCHMARK-REPLAY.replay")
@pytest.mark.parametrize("entry", [{}, {"response": {}}, {"error": {"code": "ok", "message": "1 result"}}])
async def test_a_missing_search_cannot_replay_as_an_empty_or_failed_source(audit, entry: dict) -> None:
    recording = replay.RECORDING.build_recording(QUERY, STAMP, {"dns": entry})
    with pytest.raises(replay.UnrecordedRequest, match="dns"):
        await replay.replay(recording)


@pytest.mark.req("R-COMPARE-BENCHMARK-REPLAY.record", "R-COMPARE-BENCHMARK-REPLAY.replay")
@pytest.mark.parametrize("problem", ["identity_mismatch", "not_found"])
async def test_compday_replays_the_requested_card_or_fails_closed(audit, tmp_path, monkeypatch, problem) -> None:
    search = _answers()["compday"]
    search.items[0].url = ""  # The adapter uses the bare id if no page URL was returned.
    card = (
        CompdayCardResponse(product_id="999", price_rub=11)
        if problem == "identity_mismatch"
        else ToolError(json.dumps({"error": problem, "message": "not found"}))
    )
    original, recording = await _record(audit, tmp_path, monkeypatch, {"compday": search}, {"compday": card})
    result = await replay.replay(recording)
    assert result.offers[0].price_rub is None and result.offers[0].price_native == 80
    assert result.warnings == original.warnings and any(problem in note for note in result.warnings)
    del recording["sources"]["compday"]["cards"]["102"]
    with pytest.raises(replay.UnrecordedRequest, match="card 102"):
        await replay.replay(recording)


@pytest.mark.req("R-COMPARE-BENCHMARK-REPLAY.record", "R-COMPARE-BENCHMARK-REPLAY.replay")
@pytest.mark.parametrize(("duty", "ranked"), [(25, 485), (None, None)])
async def test_ozon_stock_and_duty_survive_without_private_card_text(
    audit, tmp_path, monkeypatch, duty, ranked
) -> None:
    warnings = [f"customs_duty: {PRIVATE}", PRIVATE] if duty is None else [PRIVATE]
    card = OzonCardResponse(
        price=460, card_price=420, is_available=False, customs_duty_rub=duty, meta={"warnings": warnings}
    )
    original, recording = await _record(audit, tmp_path, monkeypatch, {"ozon": _answers()["ozon"]}, {"ozon": card})
    result = await replay.replay(recording)
    for answer in (original, result):
        row = answer.offers[0]
        assert (row.price_rub, row.customs_duty_rub, row.in_stock) == (ranked, duty, False)
    assert result.warnings == original.warnings


@pytest.mark.req("R-COMPARE-BENCHMARK-REPLAY.record", "R-COMPARE-BENCHMARK-REPLAY.replay")
async def test_numeric_context_does_not_redact_prices_or_result_counts(audit, tmp_path, monkeypatch) -> None:
    """A small Price.ru city id is not every equal number in another diagnostic."""
    notice = "info: page 1, priced offers: 1; region_id=1"
    search = PriceRuSearchResponse(region_id=1, items=[], meta={"warnings": [notice]})
    _, recording = await _record(audit, tmp_path, monkeypatch, {"priceru": search}, {})
    payload = recording["sources"]["priceru"]["response"]
    assert payload["meta"]["warnings"] == ["info: page 1, priced offers: 1; region_id=R1"]
    assert replay.rebuild("priceru", payload).region_id is None
    result = await replay.replay(recording)
    assert result.source_outcomes[0].region == "R1"
    assert result.source_outcomes[0].warnings == payload["meta"]["warnings"]


@pytest.mark.req("R-COMPARE-BENCHMARK-REPLAY.record", "R-COMPARE-BENCHMARK-REPLAY.replay")
async def test_numeric_region_preceding_counts_keeps_the_rest_of_the_diagnostic(audit, tmp_path, monkeypatch) -> None:
    """Only the labelled id is numeric context, even before another key or a multi-word city."""
    warnings = [
        "info: region_id=1 page=1 priced_offers=1 price_rub=490",
        "region_id=1 city=1 Test Town",
        "1 Test Town: delivery unknown",
    ]
    search = PriceRuSearchResponse(
        region_id=1,
        items=[{"item_id": "offer:71", "item_type": "offer", "title": QUERY, "price_rub": 490}],
        meta={"warnings": warnings},
    )
    original, recording = await _record(audit, tmp_path, monkeypatch, {"priceru": search}, {})
    expected = [
        "info: region_id=R1 page=1 priced_offers=1 price_rub=490",
        "region_id=R1 city=R2",
        "R2: delivery unknown",
    ]
    payload = recording["sources"]["priceru"]["response"]
    assert payload["meta"]["warnings"] == expected
    assert payload["region"] == "R1"
    result = await replay.replay(recording)
    assert result.source_outcomes[0].region == "R1"
    assert result.source_outcomes[0].warnings == expected
    assert result.offers[0].price_rub == original.offers[0].price_rub == 490


@pytest.mark.req("R-COMPARE-BENCHMARK-REPLAY.record", "R-COMPARE-BENCHMARK-REPLAY.replay")
async def test_classified_links_do_not_retain_private_keys_or_point_at_other_items(
    audit, tmp_path, monkeypatch
) -> None:
    rows = [
        {
            "item_id": YOULA_ID,
            "title": QUERY,
            "price_rub": 500,
            "url": "https://youla.ru/p" + "b" * 24,
            "image_url": f"{IMAGE}&phone={PRIVATE}",
        },
        {
            "item_id": "c" * 24,
            "title": QUERY,
            "price_rub": 510,
            "url": "https://foreign.example/p" + "c" * 24,
            "image_url": f"{IMAGE}&sig={PRIVATE}",
        },
    ]
    _, recording = await _record(audit, tmp_path, monkeypatch, {"youla": YoulaSearchResponse(items=rows)}, {})
    result = await replay.replay(recording)
    assert [(o.product_id, o.url, o.image_url) for o in result.offers] == [(YOULA_ID, "", ""), ("c" * 24, "", "")]


# END_BLOCK_BENCHMARK_REPLAY
