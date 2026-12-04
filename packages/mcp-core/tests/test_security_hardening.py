"""Security, chaos, ReDoS, overflow, homoglyph, recursion, and Windows CDP hardening tests."""

from __future__ import annotations

import asyncio
import json
import math
import os
import threading
import time
import urllib.request
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp_core.cache import normalize_cache_key
from mcp_core.challenge import detect_challenge_html, detect_challenge_page_payload, detect_rate_limit_html
from mcp_core.kit import page_link, url_on_hosts
from mcp_core.pacing import HostCooldowns
from mcp_core.redact import redact_value
from mcp_core.resilience import (
    coerce_count,
    coerce_int,
    coerce_price,
    coerce_rating,
    flatten_text,
    is_conditional_price_text,
    is_decoy_price_text,
    price_from_texts,
    validate_review_block,
)
from mcp_core.transport import cdp_port, chrome_cdp

# ------------------------------------------------------------------ ReDoS ----


def test_coerce_price_no_quadratic_redos() -> None:
    payload = " " * 15000 + "a 100 ₽"
    t0 = time.perf_counter()
    assert coerce_price(payload) == 100.0
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.30, f"coerce_price took {elapsed:.3f}s"


def test_coerce_rating_no_quadratic_redos() -> None:
    payload = "9" * 15000
    t0 = time.perf_counter()
    assert coerce_rating(payload) is None
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.30, f"coerce_rating took {elapsed:.3f}s"


def test_challenge_html_no_quadratic_redos() -> None:
    qrator_attack = "<html>" + '<script src="' * 2400
    title_attack = "<html>" + "<title>" * 4000
    script_attack = "<html>" + "<script>" * 4000

    t0 = time.perf_counter()
    assert detect_challenge_html(qrator_attack) is None
    assert detect_challenge_html(title_attack) is None
    assert detect_challenge_html(script_attack) is None
    assert detect_rate_limit_html(script_attack) is False
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.50, f"challenge HTML detection took {elapsed:.3f}s"


def test_detect_challenge_page_payload_handles_non_mapping() -> None:
    assert detect_challenge_page_payload(None) is None  # type: ignore[arg-type]
    assert detect_challenge_page_payload([]) is None  # type: ignore[arg-type]
    assert detect_challenge_page_payload("invalid") is None  # type: ignore[arg-type]
    match = detect_challenge_page_payload(None, url="https://market.yandex.ru/showcaptcha")  # type: ignore[arg-type]
    assert match is not None and match.challenge_type == "smartcaptcha"


# ------------------------------------------------ 4300-digit int & overflow ----


def test_resilience_coercers_survive_4300_digit_strings() -> None:
    huge = "9" * 5000
    assert coerce_price(huge) is None
    assert coerce_int(huge) is None
    assert coerce_count(huge) is None
    assert coerce_rating(huge) is None


def test_host_cooldowns_record_survives_huge_int_overflow() -> None:
    cd = HostCooldowns()
    assert cd.record("example.com", 10**400) == 0.0
    assert cd.active("example.com") is None


# ---------------------------------------------------- host & link hardening ----


@pytest.mark.parametrize(
    ("url", "hosts"),
    [
        ("https://regard.ru/\r\nX-Injected: 1", ("regard.ru",)),
        ("https://reg\r\nard.ru/p/1", ("regard.ru",)),
        ("https://regard.ru/\t/p/1", ("regard.ru",)),
        ("https://regard.ru/\x00/p/1", ("regard.ru",)),
        ("https://.regard.ru/p/1", (".regard.ru",)),
        ("https://..regard.ru/p/1", (".regard.ru",)),
        ("https://a..regard.ru/p/1", (".regard.ru",)),
        ("https://regard.ru.../p/1", ("regard.ru",)),
        ("https://evil.com:80@regard.ru/p/1", ("regard.ru",)),
        ("https://user:pass@regard.ru/p/1", ("regard.ru",)),
        ("https://@regard.ru/p/1", ("regard.ru",)),
    ],
)
def test_url_on_hosts_rejects_crlf_leading_multi_dots_and_userinfo(url: str, hosts: tuple[str, ...]) -> None:
    assert url_on_hosts(url, hosts) is False


@pytest.mark.parametrize(
    "raw",
    [
        "https://user:pass@regard.ru/p/1",
        "https://evil.com:80@regard.ru/p/1",
        "/\r\nX-Injected: 1",
        "/catalog/\x00item",
        "/catalog/\titem",
        "https://regard.ru/\r\nX-Injected: 1",
        "https://.regard.ru/p/1",
        "https://regard.ru.../p/1",
    ],
)
def test_page_link_rejects_control_chars_userinfo_and_malformed_hosts(raw: str) -> None:
    assert page_link(raw, "https://regard.ru", ("regard.ru", ".regard.ru")) == ""


# ---------------------------------------------- validate_review_block crash ----


def test_validate_review_block_handles_malformed_reviews() -> None:
    w1 = validate_review_block({"reviews": "not-a-list", "returned": 5})
    assert any("reviews_malformed" in w for w in w1)
    w2 = validate_review_block({"reviews": [None] * 10})
    assert any("all_review_texts_empty" in w or "reviews_malformed" in w for w in w2)
    w3 = validate_review_block("not-a-dict")  # type: ignore[arg-type]
    assert any("reviews_malformed" in w for w in w3)


# ----------------------------------- homoglyph / ZWSP / bidi / cash-only ----


@pytest.mark.parametrize(
    "text",
    [
        "1 990 ₽/м\u200bес",
        "1 990 ₽/мec",
        "1 990 ₽/M\u0415C",
        "Сп\u200bлит 2 500 ₽",
        "Дoлями 1 250 ₽",
        "Бoнусы 500",
        "1 990 ₽/\u202eсем",
        "1 990 ₽/м\ufe0fес",
        "1 990 ₽/м\U000e0100ес",
    ],
)
def test_coerce_price_rejects_homoglyph_zwsp_and_bidi_decoys(text: str) -> None:
    assert coerce_price(text) is None
    assert is_decoy_price_text(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "10 000 ₽ только наличными",
        "10 000 ₽ при оплате наличными",
        "10 000 ₽ тoлькo нaличными",
        "10 000 ₽ с к\u200bартой",
    ],
)
def test_conditional_price_catches_cash_only_and_homoglyphs(text: str) -> None:
    assert is_conditional_price_text(text) is True
    assert price_from_texts(text) is None


# ------------------------------------------- coerce_rating sign / currency ----


@pytest.mark.parametrize("text", ["-4.9", "-1", "−4.5", "-\n4.9", "-\r\n4.9", "цена 4 ₽", "4,500", "\u202e9.4"])
def test_coerce_rating_rejects_signed_currency_and_comma_counts(text: str) -> None:
    assert coerce_rating(text) is None


# ------------------------------------------------------- recursion caps ----


def test_recursion_depth_caps_prevent_recursion_error() -> None:
    deep_list: object = "leaf"
    deep_dict: object = {"secret": "Bearer sk-1234567890abcdef"}
    for _ in range(1200):
        deep_list = [deep_list]
        deep_dict = {"nested": deep_dict}

    assert flatten_text(deep_list) is None
    redacted = redact_value(deep_dict)
    assert isinstance(redacted, dict)
    key = normalize_cache_key(deep_list, deep_dict)
    assert isinstance(key, tuple)
    assert normalize_cache_key(float("nan")) == normalize_cache_key(float("nan"))
    assert not math.isnan(0.0)


# ------------------------------------ cdp_port NTFS, bool port, host_from_env ----


@pytest.mark.parametrize("raw", ["127.0.0.1?evil", "127.0.0.1#frag", r"127.0.0.1\evil", "127.0.0.1\r\nX"])
def test_cdp_host_from_env_rejects_query_fragment_backslash_and_crlf(raw: str) -> None:
    assert cdp_port.host_from_env({"CHROME_CDP_HOST": raw}) == "127.0.0.1"


def test_write_persisted_port_rejects_bool_port(tmp_path: Path) -> None:
    assert cdp_port.write_persisted_port(tmp_path, True) is False  # type: ignore[arg-type]
    assert cdp_port.write_persisted_port(tmp_path, False) is False  # type: ignore[arg-type]
    assert not cdp_port.port_file_path(tmp_path).exists()


def test_write_persisted_port_retries_permission_error_on_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: object, dst: object) -> None:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise PermissionError("simulated NTFS sharing violation")
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(cdp_port.os, "replace", flaky_replace)
    assert cdp_port.write_persisted_port(tmp_path, 9225) is True
    assert attempts["count"] == 3
    assert cdp_port.read_persisted_port(tmp_path) == 9225


def test_write_persisted_port_concurrent_ntfs_stress(tmp_path: Path) -> None:
    """100-iteration concurrent writer/reader stress test: 0 write losses, 0 corrupt reads, 0 leftover .tmp."""
    write_failures: list[int] = []
    read_corrupt: list[object] = []
    stop = threading.Event()
    valid_ports = set(range(9223, 9323))

    def writer(offset: int) -> None:
        for i in range(100):
            port = 9223 + ((offset + i) % 100)
            if not cdp_port.write_persisted_port(tmp_path, port):
                write_failures.append(port)

    def reader() -> None:
        while not stop.is_set():
            got = cdp_port.read_persisted_port(tmp_path)
            if got is not None and got not in valid_ports:
                read_corrupt.append(got)

    readers = [threading.Thread(target=reader) for _ in range(4)]
    writers = [threading.Thread(target=writer, args=(idx * 17,)) for idx in range(4)]
    for t in readers:
        t.start()
    for t in writers:
        t.start()
    for t in writers:
        t.join(timeout=30)
    stop.set()
    for t in readers:
        t.join(timeout=10)

    assert write_failures == [], f"{len(write_failures)} writes failed under concurrent NTFS access"
    assert read_corrupt == []
    assert list(tmp_path.glob("*.tmp")) == []
    assert cdp_port.read_persisted_port(tmp_path) in valid_ports


# ------------------------------------ chrome_cdp Windows Chrome 158 stealth ----


@pytest.mark.parametrize(
    ("platform", "headless", "expect_background"),
    [
        ("win32", False, False),
        ("darwin", True, False),
        ("linux", True, False),
        ("darwin", False, True),
        ("linux", False, True),
    ],
)
async def test_chrome_cdp_create_target_omits_background_on_windows_and_headless(
    monkeypatch: pytest.MonkeyPatch, platform: str, headless: bool, expect_background: bool
) -> None:
    """Windows Chrome 158+ and headless omit background=True in both _new_tab and _raw_cdp_page."""
    sent_new_tab: list[tuple[str, dict[str, object] | None]] = []

    class FakeCdp:
        async def send(self, method: str, params: dict[str, object] | None = None) -> dict[str, object]:
            sent_new_tab.append((method, params))
            return {"targetId": "T1"}

        async def detach(self) -> None:
            pass

    class FakePageCdp:
        async def send(self, method: str, params: object = None) -> dict[str, object]:
            return {"targetInfo": {"targetId": "T1"}}

        async def detach(self) -> None:
            pass

    class FakeContext:
        def __init__(self) -> None:
            self.browser = SimpleNamespace(new_browser_cdp_session=self._browser_cdp)
            self.pages = ["page-1"]

        async def _browser_cdp(self) -> FakeCdp:
            return FakeCdp()

        async def new_cdp_session(self, page: object) -> FakePageCdp:
            return FakePageCdp()

    monkeypatch.setattr(chrome_cdp, "STEALTH", True)
    monkeypatch.setattr(chrome_cdp, "HEADLESS", headless)
    monkeypatch.setattr(chrome_cdp.sys, "platform", platform)

    page = await chrome_cdp._new_tab(FakeContext())  # type: ignore[arg-type]
    assert page == "page-1"
    expected = {"url": "about:blank", "background": True} if expect_background else {"url": "about:blank"}
    assert sent_new_tab == [("Target.createTarget", expected)]

    # Also verify _raw_cdp_page sends the exact same createTarget params.
    sent_raw: list[tuple[str, dict[str, object]]] = []

    class RawSocket:
        def __init__(self) -> None:
            self.responses: asyncio.Queue[str] = asyncio.Queue()

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            sent_raw.append((msg["method"], msg.get("params", {})))
            result = {"targetId": "T1"} if msg["method"] == "Target.createTarget" else {}
            await self.responses.put(json.dumps({"id": msg["id"], "result": result}))
            if msg["method"] == "Page.navigate":
                await self.responses.put(
                    json.dumps(
                        {
                            "method": "Network.responseReceived",
                            "params": {"type": "Document", "response": {"status": 200}},
                        }
                    )
                )
                await self.responses.put(json.dumps({"method": "Page.loadEventFired"}))

        async def recv(self) -> str:
            return await self.responses.get()

    @asynccontextmanager
    async def fake_connect(_url: str, **_opts: object):
        yield RawSocket()

    monkeypatch.setattr(chrome_cdp, "_browser_ws_url", lambda: "ws://127.0.0.1:9222/devtools/browser/x")
    monkeypatch.setattr(chrome_cdp, "_websockets", SimpleNamespace(connect=fake_connect))
    monkeypatch.setattr(chrome_cdp, "_hide_chrome_windows", lambda: None)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda _url, timeout=3: BytesIO(
            json.dumps([{"id": "T1", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T1"}]).encode()
        ),
    )

    async with chrome_cdp._raw_cdp_page("https://example.com", 0):
        pass

    create_calls = [params for method, params in sent_raw if method == "Target.createTarget"]
    assert create_calls == [expected]


@pytest.mark.req("R-NO-FABRICATION")
def test_coerce_price_handles_sub_unit_decimals_without_inflating() -> None:
    from mcp_core import resilience as R

    assert R.coerce_price("0.001 ₽") == pytest.approx(0.001)
    assert R.coerce_price("0.004 ₽") == pytest.approx(0.004)
    assert R.coerce_price("0,004 ₽") == pytest.approx(0.004)
    assert R.coerce_price("0.0053 ₽") == pytest.approx(0.0053)
    assert R.coerce_price("0,000001 ₽") == pytest.approx(0.000001)
    assert R.coerce_price("0 004 ₽") is None
    assert R.coerce_price("0.000 ₽") is None
    assert R.coerce_price("0.00 ₽") is None
    assert R.coerce_price("1.234 ₽") == 1234.0
    assert R.coerce_price("1 234.50 ₽") == 1234.5
