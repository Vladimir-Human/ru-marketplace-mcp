from pathlib import Path

import pytest
from fastmcp import Client
from mcp_core.cache import TTLCache
from mcp_core.domtest import JsdomUnavailable, run_extractor
from taobao_connector import server

FIXTURE = Path(__file__).parent / "fixtures" / "item_card_live.html"


@pytest.mark.req("R-TAOBAO-CARD-PRICE")
@pytest.mark.parametrize(
    "css,inline,widget,price,challenge",
    [
        (".priceWrap--tE_ZpfEc{display:none}", "", "", None, False),
        (".priceWrap--tE_ZpfEc{content-visibility:hidden}", "", "", None, False),
        (".priceWrap--tE_ZpfEc{opacity:0}", "", "", None, False),
        (".text--jyiUrkMu{opacity:0}", "", "", None, False),
        (".priceWrap--tE_ZpfEc{opacity:.5}", "", "", 83.6, False),
        (
            "",
            "",
            '<div style="opacity:0"><i style="opacity:1">Please complete CAPTCHA</i></div>',
            83.6,
            False,
        ),
        (
            "",
            "",
            '<div style="content-visibility:hidden"><i>PLEASE COMPLETE CAPTCHA</i></div>',
            83.6,
            False,
        ),
        (".text--jyiUrkMu{text-decoration:line-through}", "", "", None, False),
        ("", ' style="display :  none"', "", None, False),
        (
            ".priceWrap--tE_ZpfEc{visibility:hidden}.highlightPrice--asfw5V1e{visibility:visible}",
            "",
            "",
            83.6,
            False,
        ),
        (
            "",
            "",
            '<div style="visibility:hidden"><i style="visibility:visible">Please complete CAPTCHA</i></div>',
            83.6,
            True,
        ),
        (
            "",
            "",
            '<div style="display:none"><i style="visibility:visible">Please complete CAPTCHA</i></div>',
            83.6,
            False,
        ),
        (
            "",
            "",
            '<div aria-hidden="true"><i style="visibility:visible">Please complete CAPTCHA</i></div>',
            83.6,
            False,
        ),
    ],
)
async def test_rendered_price_and_challenge_through_mcp(tmp_path, monkeypatch, css, inline, widget, price, challenge):
    html = FIXTURE.read_text(encoding="utf-8")
    html = html.replace("</head>", f"<style>{css}</style></head>").replace("</body>", f"{widget}</body>")
    html = html.replace('class="priceWrap--tE_ZpfEc"', f'class="priceWrap--tE_ZpfEc"{inline}')
    path = tmp_path / "card.html"
    path.write_text(html, encoding="utf-8")
    try:
        payload = run_extractor(
            server._CARD_EXTRACT_JS, path, page_url="https://item.taobao.com/item.htm?id=1048008062319"
        )
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))

    async def render(*args, **kwargs):
        return payload

    cache = TTLCache(ttl_s=300)
    monkeypatch.setattr(server, "_cache", cache)
    monkeypatch.setattr(server, "_cdp_render", render)
    async with Client(server.mcp) as client:
        result = await client.call_tool("taobao_card", {"item_id_or_url": "1048008062319"}, raise_on_error=False)
    assert result.is_error is challenge
    if challenge:
        assert "challenge_required" in result.content[0].text
        assert len(cache) == 0
    else:
        assert result.structured_content["price_cny"] == price
        assert result.structured_content["_meta"]["healthy"] is (price is not None)
        assert len(cache) == (price is not None)
