"""Exercise grocery discovery, bindings and local consent through an isolated in-memory MCP client."""

# START_MODULE_CONTRACT
# PURPOSE: Prove exact opt-in inventory, guide contracts, real validation, and isolated catalog/queue effects.
# SCOPE: In-process FastMCP servers, pinned Globus captures, one simulated blocked store, temporary SQLite only.
# REQUIREMENTS: R-GROCERY-TOOLS.opt-in; R-GROCERY-TOOLS.dispatch; R-GROCERY-TOOLS.guides; R-OFFLINE.
# DEPENDS: fastmcp, mcp_core registry/resources, compare_connector, pytest, pydantic.
# LINKS: M-GROCERY-TOOLS; M-GROCERY-GUIDES; M-GROCERY-ADVISOR; M-COMPARE-DEALS; M-COMPARE-FEEDBACK.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _ReplayHost: Inject captured public reads at the host boundary; no patched tools or network.
# _app / _guide: Exercise the production registration and compaction sequence and read the listed resources.
# Inventory tests: Exact opt-in, per-instance guide isolation and optional watch callback.
# Dispatch tests: Real advisor, deals, typed errors, scope, no input echo and temporary feedback storage.
# END_MODULE_MAP

from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path
from typing import Annotated

import pytest
from compare_connector import isolation, server
from compare_connector.advisor_models import AdvisorResponse
from compare_connector.deal_adapters import observe_native
from compare_connector.deal_models import DealResult
from compare_connector.models_output import MarketOffer, SourceOutcome
from fastmcp import Client, FastMCP
from mcp_core.feedback import FeedbackInput, FeedbackReceipt, FeedbackStore
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import HostCooldowns
from mcp_core.resources import ERROR_REFERENCE_URI, guide_pointer, guide_uri, register_reference_resources
from mcp_core.sources import BY_NAME
from pydantic import BaseModel, Field

ADVISOR = "compare_grocery_advisor"
DEALS = "compare_grocery_deals"
FEEDBACK = "compare_feedback"
SCAN = "compare_watchlist_scan"
FLAG = "MARKETPLACE_GROCERY_TOOLS"
REPORT = {
    "source": "globus",
    "operation": "recommendation",
    "category": "poor_product_recommendation",
    "product_id": "713696_ST",
    "observed": {"recommendation_ok": False},
    "comment": "PRIVATE_CONTENT",
}


# START_BLOCK_OFFLINE_HOST
def _capture(filename: str) -> str:
    fixture = Path(__file__).resolve().parents[2] / BY_NAME["globus"].package / "tests" / "fixtures" / filename
    return fixture.read_text(encoding="utf-8")


class _ReplayHost:
    """Real configured-scope resolver; replace only the two operations that would query a store."""

    _resolve_compare_sources = staticmethod(server._resolve_compare_sources)
    selected = staticmethod(server.selected)
    SOURCE_TIMEOUT_S = server.SOURCE_TIMEOUT_S
    OVERALL_TIMEOUT_S = None

    def __init__(self) -> None:
        self.searches: list[tuple[str, str, int]] = []
        self.cards: list[tuple[str, str]] = []
        self.parser = import_module(BY_NAME["globus"].module).parser

    async def _run_source(self, source: str, query: str, limit: int):
        self.searches.append((source, query, limit))
        if source == "metro":
            return SourceOutcome(source=source, status="blocked", error_code="rate_limited", retry_after_s=45), []
        if source != "globus":
            pytest.fail("an unauthorized store was queried")
        topic = {"молоко": "milk", "кофе": "coffee"}.get(query, "empty")
        items, _, _, store, _ = self.parser.parse_search_html(_capture(f"search_{topic}_live.html"))
        # For milk the second product is the one with a corresponding captured card.
        rows = items[1:2] if topic == "milk" else items
        offers = []
        for item in rows[:limit]:
            offer = MarketOffer(
                source=source,
                product_id=item.product_id,
                title=item.title,
                store_key=str(store),
                price_rub=item.price_rub,
                price_kind="regular",
                in_stock=item.in_stock,
                url=item.url,
            )
            offers.append(offer)
            observe_native(offer, item)
        return SourceOutcome(source=source, status="ok", offers_returned=len(offers)), offers

    async def _call_card_tool(self, source: str, handle: str):
        self.cards.append((source, handle))
        if (source, handle) != ("globus", "713696_ST"):
            pytest.fail("unexpected card read")
        card, _ = self.parser.parse_card_html(_capture("card_viola_live.html"))
        return card.model_dump(mode="json", by_alias=False), ""


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> _ReplayHost:
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus,metro")
    monkeypatch.delenv("MCP_FEEDBACK_DB", raising=False)
    return _ReplayHost()


def _app(host, *, scan=None, existing=False):
    from compare_connector.grocery_tools import register_grocery_tools

    app = FastMCP("grocery-tools-test")
    if existing:
        app.tool(name="compare_review_signals")(server.compare_review_signals)
    register_grocery_tools(app, host, watch_scan=scan)
    apply_compact_output_schemas(app)
    register_reference_resources(app)
    return app


async def _guide(client, name: str, output: type[BaseModel]) -> str:
    [part] = await client.read_resource(guide_uri(name))
    text = part.text
    assert text.startswith(f"# {name}\n\n## Return Format")
    assert "## Error Format" in text and ERROR_REFERENCE_URI in text
    schema = text.partition("## Serialized output fields")[2].split("```json\n")[1].split("\n```")[0]
    assert json.loads(schema) == output.model_json_schema(mode="serialization", by_alias=True)
    return text


class _ScanReceipt(BaseModel):
    watch_id: int


async def _scan(watch_id: Annotated[int, Field(description="Local watch number.")]) -> _ScanReceipt:
    """Registration probe only; does not inspect watches or start any work."""
    return _ScanReceipt(watch_id=watch_id)


# END_BLOCK_OFFLINE_HOST


# START_BLOCK_INVENTORY
@pytest.mark.req("R-GROCERY-TOOLS.opt-in", "R-TOOL-RESOURCES")
@pytest.mark.parametrize("value", [None, "", "0", "yes", "true", " 1"])
async def test_exact_switch_keeps_existing_inventory_unchanged(host, value, monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_FEEDBACK_DB", str(tmp_path / "feedback.sqlite"))
    if value is None:
        monkeypatch.delenv(FLAG)
    else:
        monkeypatch.setenv(FLAG, value)
    async with Client(_app(host, scan=_scan, existing=True)) as client:
        assert [t.name for t in await client.list_tools()] == ["compare_review_signals"]
        assert {str(r.uri) for r in await client.list_resources()} == {
            ERROR_REFERENCE_URI,
            guide_uri("compare_review_signals"),
        }
    assert not list(tmp_path.iterdir()) and not host.cards and not host.searches


@pytest.mark.req(
    "R-GROCERY-TOOLS.opt-in", "R-GROCERY-TOOLS.guides", "R-GUIDE-CONTRACTS", "R-INTERFACE-GUARDS.descriptions"
)
async def test_guides_and_optional_callbacks_are_confined_to_their_own_server(host, monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_FEEDBACK_DB", str(tmp_path / "feedback.sqlite"))
    expanded = _app(host, scan=_scan)
    monkeypatch.setenv("MCP_FEEDBACK_DB", "relative-path-not-enabled")
    basic = _app(host)
    async with Client(expanded) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert set(tools) == {ADVISOR, DEALS, FEEDBACK, SCAN}
        uris = [str(res.uri) for res in await client.list_resources()]
        assert sorted(uris) == sorted([ERROR_REFERENCE_URI, *(guide_uri(n) for n in tools)])
        for name, tool in tools.items():
            assert tool.title and tool.annotations.title is None and tool.annotations.read_only_hint
            assert tool.annotations.destructive_hint is False
            assert tool.annotations.idempotent_hint is (name in {ADVISOR, DEALS})
            assert tool.annotations.open_world_hint is (name != FEEDBACK)
            assert guide_pointer(name) in tool.description and len(tool.description) <= 1600
            assert all(p.get("description") for p in tool.input_schema["properties"].values())
            assert "$defs" not in tool.output_schema and all(p == {} for p in tool.output_schema["properties"].values())
        assert set(tools[ADVISOR].input_schema["properties"]) == {"query", "options"}
        assert set(tools[DEALS].input_schema["properties"]) == {"query", "options"}
        assert set(tools[FEEDBACK].input_schema["properties"]) == {"feedback"}
        assert "exclude_ingredients" in await _guide(client, ADVISOR, AdvisorResponse)
        assert "loyalty_profile" in await _guide(client, DEALS, DealResult)
        assert "pending" in await _guide(client, FEEDBACK, FeedbackReceipt)
        assert "after_watch_id" in await _guide(client, SCAN, _ScanReceipt)
        assert (await client.call_tool(SCAN, {"watch_id": 42})).structured_content == {"watch_id": 42}
    async with Client(basic) as client:
        assert {t.name for t in await client.list_tools()} == {ADVISOR, DEALS}
        assert {str(r.uri) for r in await client.list_resources()} == {
            guide_uri(ADVISOR),
            guide_uri(DEALS),
            ERROR_REFERENCE_URI,
        }
    assert not list(tmp_path.iterdir()) and not host.cards and not host.searches


@pytest.mark.req("R-GROCERY-TOOLS.guides", "R-PRICE-WATCHLIST.opt-in", "R-GROCERY-WATCH.storage")
@pytest.mark.parametrize("name", ["compare_watchlist", SCAN])
@pytest.mark.parametrize("share", ["0", "1"])
async def test_watch_guides_match_local_history_consent(name, share, host, monkeypatch, tmp_path):
    from compare_connector.grocery_tools import register_grocery_tools
    from compare_connector.watch_scan import compare_watchlist_scan
    from mcp_core.watchlist import resolve_watchlist_db_path

    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("MCP_PRICE_HISTORY_DB", "MARKETPLACE_PRICE_HISTORY_DB"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MCP_PRICE_HISTORY", "1")
    monkeypatch.setenv("MARKETPLACE_DSH_WATCHLIST_HISTORY", share)
    path = resolve_watchlist_db_path()
    if share == "1":
        assert path is not None and path.is_relative_to(tmp_path)
    else:
        assert path is None

    app = FastMCP("watch-guide-test")
    app.tool(name="compare_watchlist")(server.compare_watchlist)
    register_grocery_tools(app, host, watch_scan=compare_watchlist_scan)
    apply_compact_output_schemas(app)
    register_reference_resources(app)
    async with Client(app) as client:
        answer = (await client.call_tool(name, {})).structured_content
        assert answer["enabled"] is (share == "1")
        assert not answer["checks" if name == SCAN else "watches"]
        [part] = await client.read_resource(guide_uri(name))
    assert not list(tmp_path.iterdir()) and not host.searches and not host.cards
    assert "MARKETPLACE_DSH_WATCHLIST_HISTORY=1" in part.text
    assert "MARKETPLACE_GROCERY_TOOLS=1" in part.text and "MCP_PRICE_HISTORY=1" in part.text
    assert "MARKETPLACE_PRICE_HISTORY_DB" in part.text and "MCP_PRICE_HISTORY_DB" in part.text
    assert "history alone" in part.text.lower() and str(tmp_path) not in part.text


@pytest.mark.req("R-GROCERY-TOOLS.guides", "R-TOOL-SCHEMA", "R-FEEDBACK.privacy")
async def test_compact_feedback_arguments_stay_closed_and_the_guide_carries_all_validation_details(
    host, monkeypatch, tmp_path
):
    monkeypatch.setenv("MCP_FEEDBACK_DB", str(tmp_path / "feedback.sqlite"))
    async with Client(_app(host)) as client:
        tool = next(t for t in await client.list_tools() if t.name == FEEDBACK)
        compact = tool.input_schema["properties"]["feedback"]
        full = FeedbackInput.model_json_schema(mode="validation")
        assert len(json.dumps(compact)) < len(json.dumps(full)) / 2
        assert set(compact["properties"]) == set(full["properties"]) and compact["additionalProperties"] is False
        observed = compact["properties"]["observed"]
        assert set(observed["properties"]) == set(full["properties"]["observed"]["properties"])
        assert observed["additionalProperties"] is False and compact["required"] == full["required"]
        guide = await _guide(client, FEEDBACK, FeedbackReceipt)
        assert "poor_product_recommendation" in guide and "recommendation_ok" in guide


# END_BLOCK_INVENTORY


# START_BLOCK_CALLS
@pytest.mark.req("R-GROCERY-TOOLS.dispatch", "R-GROCERY-ADVISOR.exclusions", "R-GROCERY-ADVISOR.sources")
async def test_advisor_reads_identified_card_and_does_not_send_exclusions(host):
    options = {"sources": ["globus.ru"], "per_source_limit": 1}
    async with Client(_app(host)) as client:
        answer = await client.call_tool(ADVISOR, {"query": "молоко", "options": options})
        screened = await client.call_tool(
            ADVISOR, {"query": "молоко", "options": {**options, "exclude_ingredients": ["арахис"]}}
        )
    result = AdvisorResponse.model_validate(answer.structured_content)
    assert result.best_quality == result.products[0].ref and result.products[0].decision == "recommended"
    assert result.products[0].price_rub == 196.99 and result.products[0].facts["shelf_life"] == "120 дней"
    filtered = AdvisorResponse.model_validate(screened.structured_content)
    assert filtered.products[0].restriction.status == "unknown"
    assert filtered.best_quality is filtered.best_budget is filtered.best_value is None
    assert host.searches == [("globus", "молоко", 1)] * 2 and host.cards == [("globus", "713696_ST")] * 2


@pytest.mark.req(
    "R-GROCERY-TOOLS.dispatch",
    "R-COMPARE-GROCERY-DEALS.coverage",
    "R-COMPARE-GROCERY-DEALS.roles",
    "R-INTERFACE-GUARDS.output-size",
)
@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_deals_search_uses_native_terms_and_reports_partial_pages(host, monkeypatch):
    now = 1000.0
    # A shared production registry with a controlled clock; no sleeps or tool patches.
    cooldowns = HostCooldowns(clock=lambda: now)
    monkeypatch.setattr(isolation, "host_cooldowns", lambda: cooldowns)
    async with Client(_app(host)) as client:
        options = {"limit": 1, "include_conditional": True, "loyalty_profile": {"loyalty_programs": ["globus_card"]}}
        first = await client.call_tool(DEALS, {"query": "кофе", "options": options})
        page = DealResult.model_validate(first.structured_content)
        assert page.next_cursor == "1" and not page.complete and page.sources_failed == ["metro"]
        assert page.promotions[0].promotion_price_rub == 645.99 and page.promotions[0].advertised_savings_rub == 34
        assert page.promotions[0].history_status == "unknown" and page.promotions[0].savings_unknown
        assert page.filters["loyalty_profile_used"] is True and "loyalty_profile" not in page.filters
        now += 1
        later = await client.call_tool(
            DEALS, {"query": "кофе", "options": {**options, "limit": 50, "cursor": page.next_cursor}}
        )
        rest = DealResult.model_validate(later.structured_content)
        assert not rest.promotions and rest.catalog_sources == []
        loyalty = next(row for row in rest.alternatives if row.loyalty_program == "globus_card")
        assert loyalty.price_role == "conditional" and loyalty.conditional_price_rub == 299.99
        assert loyalty.regular_price_rub == 335.99 and loyalty.eligibility == "unknown"
        assert len(json.dumps(later.structured_content, ensure_ascii=False)) <= 40_000
        now += 1
        sample = await client.call_tool(DEALS, {})
    assert not sample.structured_content["complete"] and sample.structured_content["topics"] == [
        "кофе",
        "молоко",
        "сыр",
    ]
    for reply, delay in ((first, 45), (later, 44), (sample, 43)):
        [blocked] = [s for s in reply.structured_content["source_outcomes"] if s["source"] == "metro"]
        assert blocked["status"] == "blocked" and blocked["error_code"] == "rate_limited"
        assert blocked["retry_after_s"] == delay
        assert reply.structured_content["sources_failed"] == ["metro"]
    assert [q for s, q, _ in host.searches if s == "metro"] == ["кофе"]
    assert not host.cards


async def _error(client: Client, name: str, args: dict) -> str:
    result = await client.call_tool(name, args, raise_on_error=False)
    assert result.is_error and not result.structured_content
    assert "PRIVATE_CONTENT" not in result.content[0].text
    return json.loads(result.content[0].text)["error"]


@pytest.mark.req("R-GROCERY-TOOLS.dispatch", "R-INPUT-TRUST", "R-ERRORS")
async def test_strict_rejections_are_typed_and_precede_any_source_read(host, caplog):
    async with Client(_app(host)) as client:
        for name, args in [
            (ADVISOR, {"query": False}),
            (ADVISOR, {"query": "кофе", "options": {"per_source_limit": True}}),
            (ADVISOR, {"query": "кофе", "options": {"budget_rub": "100"}}),
            (ADVISOR, {"query": "кофе", "options": {"exclude_ingredients": "PRIVATE_CONTENT"}}),
            (ADVISOR, {"query": "кофе", "options": {"sources": ["vkusvill"]}}),
            (DEALS, {"options": {"min_discount_pct": True}}),
            (DEALS, {"options": {"include_conditional": "false"}}),
            (DEALS, {"options": {"loyalty_profile": {"number": "PRIVATE_CONTENT"}}}),
            (DEALS, {"options": {"sources": ["@hardware"]}}),
            (DEALS, {"options": {"query": "PRIVATE_CONTENT"}}),
            (DEALS, {"query": "кофе", "options": ["PRIVATE_CONTENT"]}),
        ]:
            assert await _error(client, name, args) == "bad_request"
    assert not host.cards and not host.searches and "PRIVATE_CONTENT" not in caplog.text


@pytest.mark.req("R-GROCERY-TOOLS.dispatch", "R-GROCERY-TOOLS.opt-in", "R-FEEDBACK.privacy", "R-SECRET-REDACTION")
async def test_feedback_requires_active_storage_and_returns_only_an_opaque_receipt(host, monkeypatch, tmp_path, caplog):
    path = tmp_path / "private-feedback.sqlite"
    monkeypatch.setenv("MCP_FEEDBACK_DB", str(path))
    async with Client(_app(host)) as client:
        assert not path.exists()
        for bad in ({"db_path": "PRIVATE_CONTENT"}, {"confirm": True}, {"observed": {"in_stock": "false"}}):
            assert await _error(client, FEEDBACK, {"feedback": {**REPORT, **bad}}) == "bad_request"
        assert not path.exists()
        reply = await client.call_tool(FEEDBACK, {"feedback": REPORT})
        receipt = FeedbackReceipt.model_validate(reply.structured_content)
        assert receipt.status == "pending" and not receipt.comment_stored
        [saved] = FeedbackStore().export()
        assert saved.feedback_id == receipt.feedback_id and saved.observed == REPORT["observed"]
        monkeypatch.delenv("MCP_FEEDBACK_DB")
        assert await _error(client, FEEDBACK, {"feedback": REPORT}) == "permission_denied"
    for private in ("PRIVATE_CONTENT", REPORT["product_id"], path.name):
        assert private not in str(reply.content) + saved.model_dump_json() + caplog.text
    assert not host.searches and not host.cards


# END_BLOCK_CALLS
