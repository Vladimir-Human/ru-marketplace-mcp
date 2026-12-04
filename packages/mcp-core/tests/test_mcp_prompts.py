"""Offline tests for built-in reusable MCP workflow prompts (R-MCP-PROMPTS)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from mcp_core.mcp_prompts import (
    PROMPT_BY_NAME,
    PROMPT_SPECS,
    best_price_hunt,
    diy_materials_estimate,
    fake_discount_audit,
    pc_build_compare,
    pharmacy_price_check,
    register_prompts,
    weekly_grocery_basket,
)

_EXPECTED_NAMES = (
    "best_price_hunt",
    "weekly_grocery_basket",
    "fake_discount_audit",
    "pc_build_compare",
    "pharmacy_price_check",
    "diy_materials_estimate",
)


@pytest.mark.req("R-MCP-PROMPTS.catalog")
def test_prompt_specs_exact_six_and_pure_rendering() -> None:
    assert tuple(spec.name for spec in PROMPT_SPECS) == _EXPECTED_NAMES
    assert set(PROMPT_BY_NAME.keys()) == set(_EXPECTED_NAMES)

    p1 = best_price_hunt("RTX 5070 12GB", category="hardware", budget_rub="70000")
    assert "RTX 5070 12GB" in p1
    assert "@hardware" in p1
    assert "70000" in p1
    assert "landed_price_rub" in p1
    assert "price_rub" in p1

    p2 = weekly_grocery_basket("молоко 3.2%, сыр, яйца", mode="unit_price")
    assert "@grocery" in p2
    assert "compare_basket" in p2
    assert "₽/кг" in p2 and "₽/л" in p2

    p3 = fake_discount_audit("https://www.wildberries.ru/catalog/123456/detail.aspx")
    assert "compare_from_url" in p3
    assert "compare_price_history" in p3
    assert "review" in p3.lower()

    p4 = pc_build_compare("Ryzen 7 7800X3D, RTX 5070, 32GB DDR5")
    assert "@hardware" in p4
    assert "OEM" in p4 and "BOX" in p4
    assert "compare_basket" in p4

    p5 = pharmacy_price_check("Ибупрофен 400 мг №20")
    assert "@pharmacy" in p5
    assert "Ибупрофен 400 мг №20" in p5

    p6 = diy_materials_estimate("ламинат 33 класс, клей плиточный 25 кг")
    assert "@diy" in p6
    assert "compare_basket" in p6
    assert "₽/м²" in p6 and "₽/шт" in p6

    # Invalid category/mode values fall back safely instead of injecting arbitrary strings.
    fallback_hunt = best_price_hunt("SSD 1TB", category="bad;drop")
    assert "all available comparison sources" in fallback_hunt
    fallback_grocery = weekly_grocery_basket("хлеб", mode="unknown_sort")
    assert 'sort_by="unit_price"' in fallback_grocery

    # All 5 source-scoped prompts instruct list-typed `sources=["@..."]` (never string `sources="@..."`).
    assert 'sources=["@hardware"]' in p1 and 'sources="@hardware"' not in p1
    assert 'sources=["@grocery"]' in p2 and 'sources="@grocery"' not in p2
    assert 'sources=["@hardware"]' in p4 and 'sources="@hardware"' not in p4
    assert 'sources=["@pharmacy"]' in p5 and 'sources="@pharmacy"' not in p5
    assert 'sources=["@diy"]' in p6 and 'sources="@diy"' not in p6
    hyphen_hunt = best_price_hunt("earbuds", category="cross-border")
    assert 'sources=["@cross_border"]' in hyphen_hunt


@pytest.mark.req("R-MCP-PROMPTS.safety-boundaries")
def test_pharmacy_prompt_explicitly_forbids_medical_advice() -> None:
    rendered = pharmacy_price_check("Парацетамол 500 мг")
    lowered = rendered.lower()
    assert "price" in lowered
    assert "no medical advice" in lowered or "zero medical advice" in lowered
    assert "doctor" in lowered or "pharmacist" in lowered


@pytest.mark.req("R-MCP-PROMPTS.safety-boundaries")
def test_all_prompts_strip_control_chars_and_enforce_untrusted_data_boundary() -> None:
    dirty = "test\x00item\x1b[31m\u202eevil"
    outputs = [
        best_price_hunt(dirty),
        weekly_grocery_basket(dirty),
        fake_discount_audit("https://ozon.ru/product/123\x00\x07"),
        pc_build_compare(dirty),
        pharmacy_price_check(dirty),
        diy_materials_estimate(dirty),
    ]
    for text in outputs:
        assert "\x00" not in text
        assert "\x1b" not in text
        assert "\u202e" not in text
        assert "None" in text or "missing" in text.lower()
        assert "untrusted" in text.lower() or "data only" in text.lower()


@pytest.mark.req("R-MCP-PROMPTS.safety-boundaries")
def test_mcp_prompts_module_is_100_percent_pure() -> None:
    src = Path(__file__).resolve().parents[1] / "src" / "mcp_core" / "mcp_prompts.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    banned = {"asyncio", "httpx", "fastmcp", "subprocess", "socket"}
    for node in ast.walk(tree):
        assert not isinstance(node, ast.Await), "mcp_prompts.py must contain no await"
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in banned
            assert not node.module.startswith("mcp_core.transport")
            assert not node.module.startswith("mcp_core.http")


@pytest.mark.req("R-MCP-PROMPTS.fastmcp-register")
async def test_register_prompts_end_to_end_on_fastmcp_server_and_client() -> None:
    server = FastMCP("prompt-test")
    names = register_prompts(server)
    assert names == _EXPECTED_NAMES

    listed = await server.list_prompts()
    assert tuple(p.name for p in listed) == _EXPECTED_NAMES

    # Verify get_prompt + render_prompt directly on FastMCP server.
    hunt = await server.get_prompt("best_price_hunt")
    assert hunt is not None
    arg_map = {arg.name: arg.required for arg in (hunt.arguments or [])}
    assert arg_map == {"query": True, "category": False, "budget_rub": False}

    rendered = await server.render_prompt("best_price_hunt", {"query": "AirPods Pro 2", "budget_rub": "25000"})
    assert rendered.messages
    first_text = getattr(rendered.messages[0].content, "text", "")
    assert "AirPods Pro 2" in first_text
    assert "25000" in first_text

    # Verify full MCP wire round-trip via in-memory FastMCP Client for all 6 prompts.
    sample_args = {
        "best_price_hunt": {"query": "Sony WH-1000XM5"},
        "weekly_grocery_basket": {"items": "молоко 1л, хлеб"},
        "fake_discount_audit": {"product_url": "https://www.ozon.ru/product/12345/"},
        "pc_build_compare": {"parts": "RTX 5070, Ryzen 7 9700X"},
        "pharmacy_price_check": {"medicine": "Нурофен 200 мг"},
        "diy_materials_estimate": {"items": "гипсокартон 12.5мм, шпаклевка 25кг"},
    }
    async with Client(server) as client:
        wire_prompts = await client.list_prompts()
        assert tuple(p.name for p in wire_prompts) == _EXPECTED_NAMES
        for name, kwargs in sample_args.items():
            res = await client.get_prompt(name, kwargs)
            assert res.messages
            msg_text = getattr(res.messages[0].content, "text", "")
            assert len(msg_text) > 100
