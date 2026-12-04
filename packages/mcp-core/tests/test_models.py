"""Direct Pydantic behavior tests for shared response envelopes in mcp_core.models.

START_MODULE_CONTRACT
PURPOSE: Prove MetaOutBase, SelfCheckEntryBase and SelfCheckResponseBase defaults, extra preservation, isolation and subclassing.
SCOPE: Pure Pydantic model validation, serialization and subclass extensibility (no network, no mocks).
DEPENDS: mcp_core.models; pydantic; pytest.
LINKS: M-MODELS; R-DRIFT; R-TOOL-SCHEMA.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_meta_out_base_defaults_isolation_and_subclassing: Verify defaults, mutable-list isolation and subclass fields.
  test_selfcheck_entry_base_preserves_extra_diagnostics_on_round_trip: Verify extra="allow" retains per-endpoint fields.
  test_selfcheck_response_base_defaults_and_typed_subclass_round_trip: Verify envelope defaults and narrowed subclass checks.
END_MODULE_MAP
"""

from __future__ import annotations

import pytest
from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from pydantic import Field


@pytest.mark.req("R-TOOL-SCHEMA")
def test_meta_out_base_defaults_isolation_and_subclassing() -> None:
    first = MetaOutBase()
    second = MetaOutBase()
    assert first.source == ""
    assert first.healthy is True
    assert first.warnings == []
    first.warnings.append("drift:test")
    assert second.warnings == [], "warnings default_factory must isolate instances"

    class ConnectorMeta(MetaOutBase):
        extraction: str = "ssr"
        cached: bool = False

    meta = ConnectorMeta(source="yandex_search", healthy=False, warnings=["price_unparseable"], cached=True)
    dumped = meta.model_dump()
    assert dumped == {
        "source": "yandex_search",
        "healthy": False,
        "warnings": ["price_unparseable"],
        "extraction": "ssr",
        "cached": True,
    }
    restored = ConnectorMeta.model_validate_json(meta.model_dump_json())
    assert restored == meta


@pytest.mark.req("R-DRIFT")
def test_selfcheck_entry_base_preserves_extra_diagnostics_on_round_trip() -> None:
    default_entry = SelfCheckEntryBase()
    assert default_entry.state == ""
    assert default_entry.notes == []

    entry = SelfCheckEntryBase.model_validate(
        {
            "state": "drift",
            "notes": ["prices missing"],
            "reason": "no_prices",
            "missing_widgets": ["priceV2"],
            "max_pages": 3,
        }
    )
    dumped = entry.model_dump()
    assert dumped["state"] == "drift"
    assert dumped["notes"] == ["prices missing"]
    assert dumped["reason"] == "no_prices"
    assert dumped["missing_widgets"] == ["priceV2"]
    assert dumped["max_pages"] == 3

    restored = SelfCheckEntryBase.model_validate_json(entry.model_dump_json())
    assert restored.model_dump() == dumped


@pytest.mark.req("R-DRIFT", "R-TOOL-SCHEMA")
def test_selfcheck_response_base_defaults_and_typed_subclass_round_trip() -> None:
    base = SelfCheckResponseBase()
    assert base.status == ""
    assert base.connector == ""
    assert base.checks == {}
    assert base.server_version == ""
    assert base.server_started_at == ""
    assert base.process_id == 0
    assert base.config_loaded is False
    assert base.tool_count == 0

    class DemoSelfCheckResponse(SelfCheckResponseBase):
        connector: str = "demo"
        checks: dict[str, SelfCheckEntryBase] = Field(default_factory=dict)

    response = DemoSelfCheckResponse(
        status="inconclusive",
        checks={"search": SelfCheckEntryBase(state="inconclusive", notes=["http 403"], reason="blocked")},
        server_version="2.12.0",
        server_started_at="2026-12-03T00:00:00Z",
        process_id=4321,
        config_loaded=True,
        tool_count=2,
    )
    assert response.connector == "demo"
    restored = DemoSelfCheckResponse.model_validate_json(response.model_dump_json())
    assert restored == response
    assert restored.checks["search"].model_dump()["reason"] == "blocked"
