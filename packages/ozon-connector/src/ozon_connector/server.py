"""Ozon MCP connector.

Two-tier strategy (Nov 2026 verified on the operator's residential IP):
  Tier 1: curl_cffi impersonate=chrome124 — usually 403 because Cloudflare __cf_bm
    JS challenge. Tried first since 0 setup cost.
  Tier 2: Chrome CDP — connect to the operator's logged-in browser at 127.0.0.1:9222,
    fetch composer-api.bx from inside live session. Required Chrome started
    via scripts/start_chrome_cdp.ps1 (Windows) or scripts/start_chrome_cdp.sh (Linux/macOS).

SECURITY: Tier-2 fetch() runs INSIDE the operator's authenticated ozon.ru session.
sku_or_path inputs are normalized + allowlisted to prevent SSRF that would
exfiltrate /api/v3/personal/orders or navigate to /i/logout.

NEVER use print() in stdio MCP — corrupts JSON-RPC. Use log_event (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose Ozon product cards, reviews and search through composer data.
# SCOPE: Read-only tools; allowlisted paths; bounded impersonated HTTP/CDP fallback; opt-in Ozon-owned Windows identity.
# INVARIANTS: Require a dict widgetStates before any success; keep later-page drift partial; preserve valid empty containers.
# DEPENDS: FastMCP; httpx; curl_cffi; mcp_core process/CDP/kit; models_output; settings; shape_reference.
# LINKS: R-NO-PERSONAL-DATA; R-NO-MCP-LOGGING; M-OZON; M-KIT; M-COMPARE; M-MARKETPLACE; R-OZON-SEARCH-NUMERIC; R-OZON-CDP-FAILURE-HINT; R-OZON-CUSTOMS-DUTY; R-OZON-CHROME-COMPAT; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; packages/ozon-connector/tests; M-SOURCES; R-NAV-HOSTS.invariant; R-CDP-QUEUE-CREDIT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _sync_call_in_process: Bound synchronous work in a scrubbed, terminable child.
# _canonical_composer_path: Restrict browser fetch routes and query keys.
# _cdp_fetch_json: Fetch through an owned Ozon tab, requesting Windows OS identity only when explicitly configured.
# _fetch_composer: Select paced impersonated HTTP or operator-browser fetch.
# _parse_widgets: Normalize card widget fields without inventing missing prices.
# _safe_review_page_path: Rebuild pagination from validated review components.
# _coerce_review_item_id: Normalize positive int or ASCII decimal-string review itemId to int.
# _parse_review_item: Normalize review text, score and variant item_id without author identity.
# _parse_search_tile: Preserve identity/stock; coerce RUB prices, rating and count with raw-value warnings.
# ozon_card: Read a validated SKU/product path with a required widgetStates object.
# ozon_reviews: Raise on first-page widgetStates drift; later-page failures return partial data;
#               warn when returned reviews lose item_id provenance.
# ozon_search: Search and normalize composer result tiles from a required widgetStates object,
#              publish count as the number of returned items, name the parsed total
#              separately and warn when the 30-item cap cut the page; a runtime
#              shape-drift warning fires when a required key family vanishes.
# ozon_selfcheck: Report operator transport/parser health; not an MCP tool.
# _cacheable_composer: Keep rejected responses out of the cache (R-CACHE-VALIDATED).
# _all_tiers_failed_error: Say "start Chrome" only when Chrome was not reached (R-OZON-CDP-FAILURE-HINT).
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import pickle
import posixpath
import re
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import httpx
from curl_cffi import requests as cffi
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from mcp_core import challenge as _challenge
from mcp_core import resilience as R
from mcp_core.cache import TTLCache
from mcp_core.challenge import classify_nav_blocked, classify_non_json_response, detect_challenge_url
from mcp_core.errors import (
    BadRequestError,
    ChallengeRequiredError,
    ParserDriftError,
    RateLimitedError,
    TransportDownError,
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.kit import bounded_attempt, polite_wait, sync_curl_get, url_on_hosts
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.process import (
    safe_child_env,
    terminate_process_tree,
    worker_process_kwargs,
)
from mcp_core.redact import redact_error_text as _redact
from mcp_core.redact import safe_block_detail as _safe_block_detail
from mcp_core.resources import register_reference_resources
from mcp_core.sources import BY_NAME
from mcp_core.transport import proxy_from_env
from mcp_core.transport.chrome_cdp import NavBlocked, cdp_setup_hint, open_page
from pydantic import Field

from ozon_connector import official_api
from ozon_connector.customs import customs_duty, customs_warning
from ozon_connector.models_output import (
    OzonCardResponse,
    OzonReviewsResponse,
    OzonSearchResponse,
    OzonSelfcheckResponse,
    OzonSellerResponse,
)
from ozon_connector.parse import (
    _coerce_review_item_id as _coerce_review_item_id,
)
from ozon_connector.parse import (
    _parse_review_item as _parse_review_item,
)
from ozon_connector.parse import (
    _parse_widgets as _parse_widgets,
)
from ozon_connector.parse import (
    _price_str_to_float as _price_str_to_float,
)
from ozon_connector.parse import (
    _ts_to_iso as _ts_to_iso,
)
from ozon_connector.seller import MAX_SELLER_ID
from ozon_connector.seller import seller_id as parse_seller_id
from ozon_connector.seller_tool import read_seller
from ozon_connector.settings import get_settings
from ozon_connector.shape_reference import SEARCH_REQUIRED_FAMILIES

SERVER_VERSION = "3.0.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

mcp = FastMCP(
    name="ozon-connector",
    version=SERVER_VERSION,
    instructions=(
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

# Strict allowlist for paths we are willing to navigate inside the operator's authenticated
# ozon.ru session. /product/<digits>/ and /search/?text=... are the only routes
# the tools actually need; everything else is a potential SSRF vector.
PRODUCT_PATH_RE = re.compile(r"^/product/\d+/?$")
PRODUCT_REVIEWS_PATH_RE = re.compile(r"^/product/\d+/reviews/?$")
# Paginated reviews path is built INTERNALLY from validated components (never the
# raw upstream nextButton string) before it reaches fetch() in the operator's session.
# Two accepted shapes: first page with optional ?sort=, and deep page with
# ?page=&page_key=&sort=.
PRODUCT_REVIEWS_PAGED_RE = re.compile(
    r"^/product/\d+/reviews/"
    r"(\?sort=[a-z_]+|\?page=\d+&page_key=[A-Za-z0-9_=\-]+&sort=[a-z_]+)?$"
)
_REVIEW_PAGE_KEY_RE = re.compile(r"^[A-Za-z0-9_=\-]+$")
# Read live from webListReviews.sortings[].value. On 2026-11-06 the product page
# offered exactly usefulness_desc / score_desc / score_asc, and its paging
# nextButton carried sort=usefulness_desc. published_at_desc (the value seen
# earlier) stays accepted as a legacy alias of the default order, so callers
# that pass it keep working. Friendly aliases map onto these.
_ALLOWED_REVIEW_SORTS = {
    "usefulness_desc",  # "новые и полезные" (default)
    "published_at_desc",  # legacy value of the same default order
    "score_desc",  # "с высокой оценкой"
    "score_asc",  # "с низкой оценкой" — surfaces 1-star complaints first
}
_DEFAULT_REVIEW_SORT = "usefulness_desc"
_REVIEW_SORT_ALIASES = {
    "recent": _DEFAULT_REVIEW_SORT,
    "default": _DEFAULT_REVIEW_SORT,
    "published_at_desc": _DEFAULT_REVIEW_SORT,
    "best": "score_desc",
    "highest": "score_desc",
    "worst": "score_asc",
    "lowest": "score_asc",
    "complaints": "score_asc",
}
PRODUCT_SLUG_RE = re.compile(r"^/product/(?:[^/]*-)?([0-9]+)/?$")

# How many search tiles one answer carries. The composer page holds more, so
# the answer names the parsed total separately and says when it cut the page.
SEARCH_ITEM_LIMIT = 30

OZON_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
    "Referer": "https://www.ozon.ru/",
    "x-o3-app-name": "dweb_client",
    "x-o3-app-version": "release_2-7-1",
    "x-o3-page-type": "detail",
}
_settings = get_settings()
# auto-latest WITHIN the installed curl-cffi version; uv.lock pins that version.
# Run `uv lock --upgrade-package curl-cffi --project ozon` quarterly to refresh
# the JA3/JA4 fingerprint pool. Override via OZON_IMPERSONATE.
IMPERSONATE = _settings.impersonate
TIMEOUT = _settings.timeout
ALLOWED_HOSTS = BY_NAME["ozon"].page_hosts
MAX_BODY_BYTES = _settings.max_body_bytes  # 50 MB hard cap default; OZON_MAX_BODY_BYTES
_SELFCHECK_SKU = _settings.selfcheck_sku  # golden-fixture baseline SKU; OZON_SELFCHECK_SKU

# Polite rate limit (Ozon Cloudflare more aggressive than WB v4)
_min_gap = _settings.min_gap
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()  # serialize CDP tab creation

# Caches the (status, body) of successful composer reads, keyed by canonical path.
# Small by design: Ozon bodies are large, and an agent revisits a handful of
# products, not hundreds. OZON_CACHE_TTL=0 disables.
_cache: TTLCache[tuple[int, str]] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=64)


def _proxy() -> str | None:
    """Resolve Ozon's tier-1 proxy: explicit ``OZON_PROXY`` first, then the standard vars.

    Tier 2 is intentionally unaffected. That tier runs inside a Chrome instance
    the operator started themselves, so its egress is that browser's business —
    routing it from here would silently contradict the user's own browser config.
    """
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("OZON_PROXY")


class _SyncCallTimeout(TimeoutError):
    pass


class _SyncCallError(RuntimeError):
    pass


_SYNC_WORKER_CODE = r"""
import importlib
import pickle
import re
import sys
from urllib.parse import urlsplit, urlunsplit

def _resolve(module_name, qualname):
    obj = importlib.import_module(module_name)
    for part in qualname.split("."):
        obj = getattr(obj, part)
    return obj

def _redact_url(url):
    try:
        parts = urlsplit(url)
        if not parts.scheme or not parts.netloc:
            return "<redacted-url>"
        path = parts.path or "/"
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port is not None else host
        return urlunsplit((parts.scheme, netloc, path, "<redacted-query>" if parts.query else "", ""))
    except Exception:
        return "<redacted-url>"

def _redact(text):
    return re.sub(r"https?://[^\s'\"<>]+", lambda m: _redact_url(m.group(0)), str(text or ""))

try:
    out_path = sys.argv[1]
    module_name, qualname, args = pickle.loads(sys.stdin.buffer.read())
    result = _resolve(module_name, qualname)(*args)
    payload = ("ok", result)
except BaseException as exc:
    payload = ("error", (exc.__class__.__name__, _redact(exc)))
with open(out_path, "wb") as fh:
    fh.write(pickle.dumps(payload))
"""


def _sync_call_in_process(func: Any, args: tuple[Any, ...], timeout_s: float) -> Any:
    if not _can_process_call(func):
        raise _SyncCallError(
            f"{getattr(func, '__module__', '')}.{getattr(func, '__qualname__', '')} is not subprocess-callable"
        )
    timeout = max(0.01, float(timeout_s))
    payload = pickle.dumps((func.__module__, func.__qualname__, args))
    fd, out_path = tempfile.mkstemp(prefix="ozon-sync-worker-", suffix=".pkl")
    os.close(fd)
    proc = subprocess.Popen(
        [sys.executable, "-c", _SYNC_WORKER_CODE, out_path],
        cwd=str(Path(__file__).resolve().parent),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=safe_child_env(),
        **worker_process_kwargs(),
    )
    try:
        assert proc.stdin is not None
        proc.stdin.write(payload)
        proc.stdin.close()
        proc.wait(timeout=timeout)
        if proc.returncode != 0:
            raise _SyncCallError(f"child exited {proc.returncode}")
        try:
            out = Path(out_path).read_bytes()
            kind, payload = pickle.loads(out)
        except Exception as exc:
            raise _SyncCallError("child returned malformed payload") from exc
    except subprocess.TimeoutExpired as exc:
        terminate_process_tree(proc)
        raise _SyncCallTimeout(f"sync child exceeded {timeout_s}s") from exc
    finally:
        try:
            os.remove(out_path)
        except Exception:
            pass
    if kind == "ok":
        return payload
    name, message = payload
    raise _SyncCallError(f"{name}: {message}")


def _can_process_call(func: Any) -> bool:
    return (
        bool(getattr(func, "__module__", ""))
        and bool(getattr(func, "__qualname__", ""))
        and "<locals>" not in getattr(func, "__qualname__", "")
    )


async def _run_sync_bounded(func: Any, *args: Any, timeout_s: float) -> Any:
    if _can_process_call(func):
        return await asyncio.to_thread(_sync_call_in_process, func, args, timeout_s)
    raise _SyncCallError(f"{getattr(func, '__qualname__', repr(func))} is not subprocess-callable")


async def _polite_wait() -> None:
    """Space this source's requests out, and back off if it refused us.

    Reads ``_min_gap`` at call time so an operator or a test can retune the
    pace without rebuilding the pacer. The pacing itself is shared
    (mcp_core.kit.polite_wait); this module-level name stays because the tools
    call it and the tests patch it.
    """
    await polite_wait(_pacer, _min_gap)


def _sync_curl_get(url: str, proxy: str | None = None) -> tuple[int, str]:
    """Tier-1: curl_cffi sync GET with INCREMENTAL body cap.

    Streams the response and aborts mid-download once MAX_BODY_BYTES is
    exceeded. Defense-in-depth match for httpx-based connectors which all
    stream rather than buffer-then-check. The loop is the shared one
    (mcp_core.kit.sync_curl_get); this wrapper keeps the module-level name the
    fetch path and its tests patch.

    Maintenance note: IMPERSONATE='chrome' is auto-latest WITHIN the
    installed curl-cffi version; uv.lock pins that version. Run
    `uv lock --upgrade-package curl-cffi --project ozon` quarterly to
    keep the JA3/JA4 fingerprint pool current with Chrome stable.
    """
    return sync_curl_get(
        url,
        get=cffi.get,
        headers=OZON_HEADERS,
        impersonate=IMPERSONATE,
        timeout=TIMEOUT,
        max_body_bytes=MAX_BODY_BYTES,
        proxy=proxy,
    )


def _canonical_composer_path(api_path: str) -> str:
    parts = urllib.parse.urlsplit(api_path)
    if parts.scheme or parts.netloc or parts.fragment:
        raise ValueError("composer path must be a relative ozon route")
    if parts.path == "/modal/shop-in-shop-info" and parts.query.startswith("seller_id="):
        if sid := parse_seller_id(parts.query.removeprefix("seller_id=")):
            return f"/modal/shop-in-shop-info?seller_id={sid}"
        raise ValueError("invalid seller disclosure path")
    normalized_path = posixpath.normpath(parts.path or "/")
    if not normalized_path.startswith("/"):
        normalized_path = "/" + normalized_path
    if normalized_path == "/search":
        normalized_path = "/search/"
    if normalized_path.startswith("/product/"):
        if normalized_path.endswith("/reviews") or not normalized_path.endswith("/"):
            normalized_path += "/"
        candidate = urllib.parse.urlunsplit(("", "", normalized_path, parts.query, ""))
        slug_match = PRODUCT_SLUG_RE.match(normalized_path)
        if slug_match and not parts.query:
            return f"/product/{slug_match.group(1)}/"
        if PRODUCT_REVIEWS_PAGED_RE.match(candidate):
            return candidate
        raise ValueError("unsupported product composer path")
    if normalized_path != "/search/":
        raise ValueError("unsupported composer path")
    query_items = urllib.parse.parse_qsl(parts.query, keep_blank_values=True, strict_parsing=False)
    allowed_keys = {"text", "page"}
    if not query_items or any(k not in allowed_keys for k, _ in query_items):
        raise ValueError("unsupported search query keys")
    text_values = [v for k, v in query_items if k == "text"]
    if len(text_values) != 1 or not text_values[0].strip():
        raise ValueError("search composer path requires one non-empty text parameter")
    page_values = [v for k, v in query_items if k == "page"]
    if len(page_values) > 1 or any(not v.isdigit() or int(v) < 1 for v in page_values):
        raise ValueError("search page must be a positive integer")
    canonical_items = [("text", text_values[0])]
    if page_values:
        canonical_items.append(("page", page_values[0]))
    return "/search/?" + urllib.parse.urlencode(canonical_items)


async def _cdp_fetch_json(api_url: str, ctx: Context | None) -> tuple[int, str]:
    """Tier-2: open ozon.ru in the operator's logged-in Chrome, fetch JSON from inside.

    Receives FULL api_url (composer-api.bx URL with ?url= query), not raw path.
    Serialized via _cdp_lock to prevent burst-call tab spam in the operator's Chrome.

    The fetch JS enforces the same MAX_BODY_BYTES cap as Tier-1 to defend
    against an upstream / MITM serving an inflated response that would
    OOM the connector through the CDP -> Python serialization pipeline.
    page.evaluate is wrapped in asyncio.wait_for to bound JS hangs.
    """

    async def _attempt() -> tuple[int, str]:
        page_options: dict[str, Any] = {"wait_ms": 4000}
        if _settings.chrome_compat == "windows":
            page_options["ozon_windows_compat"] = True
        async with _cdp_lock, open_page("https://www.ozon.ru/", allowed_hosts=ALLOWED_HOSTS, **page_options) as page:
            if match := detect_challenge_url(getattr(page, "url", "")):
                raise_tool_error(
                    ChallengeRequiredError(
                        f"Ozon landing page hit a {match.challenge_type} challenge ({match.reason}).",
                        provider="ozon",
                        challenge_type=match.challenge_type,
                    )
                )
            raw = await asyncio.wait_for(
                page.evaluate(
                    """async (args) => {
                    const url = args.url;
                    const cap = args.cap;
                    const res = await fetch(url, {
                        credentials: 'include',
                        redirect: url.includes('/entrypoint-api.bx/') ? 'error' : 'follow',
                        headers: {
                            'Accept': 'application/json',
                            'x-o3-app-name': 'dweb_client',
                            'x-o3-app-version': 'release_2-7-1',
                            'x-o3-page-type': 'detail'
                        }
                    });
                    // Stream-bounded read: stop accumulating once we exceed cap.
                    const reader = res.body.getReader();
                    let total = 0;
                    let chunks = [];
                    while (true) {
                        const {done, value} = await reader.read();
                        if (done) break;
                        total += value.length;
                        if (total > cap) {
                            return JSON.stringify({status: 0, text: 'BODY_CAP_EXCEEDED'});
                        }
                        chunks.push(value);
                    }
                    const buf = new Uint8Array(total);
                    let off = 0;
                    for (const c of chunks) { buf.set(c, off); off += c.length; }
                    const text = new TextDecoder().decode(buf);
                    return JSON.stringify({status: res.status, text: text});
                }""",
                    {"url": api_url, "cap": MAX_BODY_BYTES},
                ),
                timeout=30.0,
            )
        result = json.loads(raw) if isinstance(raw, str) else raw
        return result["status"], result["text"]

    try:
        return await bounded_attempt(_attempt(), timeout_s=max(0.01, float(TIMEOUT)))
    except TimeoutError:
        return 0, f"CDP timeout after {TIMEOUT}s"


# START_BLOCK_VALIDATED_CACHE


def _cacheable_composer(body: str, path: str) -> bool:
    """Use the public parsers and output types before storing composer data."""
    if path.startswith("/modal/"):
        return False  # The raw disclosure can contain unrelated seller contact data.
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict) or not isinstance(payload.get("widgetStates"), dict):
            return False
        if "/reviews/" in path:
            return False  # Paginated reviews commit after their final output validates.
        if path.startswith("/search/"):
            items = _search_items_from_payload(payload)[:SEARCH_ITEM_LIMIT]
            if not items or R.health_warnings(_aggregate_offer_warnings(items)):
                return False
            OzonSearchResponse.model_validate(
                {"status": "success", "query": "", "page": 1, "tier_used": "cache", "count": len(items), "items": items}
            )
        else:
            parsed = _parse_widgets(payload)
            if R.health_warnings(
                R.validate_offer({**parsed, "in_stock": parsed.get("is_available")}, require_title=False)
            ):
                return False
            OzonCardResponse(
                **{**parsed, "status": "success", "url": f"https://www.ozon.ru{path}", "tier_used": "cache"}
            )
        return True
    except Exception:
        return False


# END_BLOCK_VALIDATED_CACHE


async def _fetch_composer(api_path: str, ctx: Context | None) -> tuple[int, str, str]:
    """Try Tier-1 (curl_cffi); fall back to Tier-2 (CDP) on block/non-200, never retrying 429."""
    try:
        safe_path = _canonical_composer_path(api_path)
    except ValueError as exc:
        return 0, str(exc), "invalid_path"
    is_disclosure = safe_path.startswith("/modal/")
    api = "entrypoint-api.bx" if is_disclosure else "composer-api.bx"
    encoded_path = urllib.parse.quote(safe_path, safe="" if is_disclosure else "/")
    api_url = f"https://www.ozon.ru/api/{api}/page/json/v2?url={encoded_path}"

    cached = _cache.get(safe_path)
    if cached is not None:
        return cached[0], cached[1], "cache"

    active_cd = host_cooldowns().active("www.ozon.ru")
    if active_cd is not None:
        return 429, f"Ozon host cooldown active ({active_cd.reason})", "cooldown"

    async with _cache.single_flight(safe_path):
        cached = _cache.get(safe_path)
        if cached is not None:
            return cached[0], cached[1], "cache"
        active_cd = host_cooldowns().active("www.ozon.ru")
        if active_cd is not None:
            return 429, f"Ozon host cooldown active ({active_cd.reason})", "cooldown"
        await _polite_wait()
        try:
            status, body = await _run_sync_bounded(
                _sync_curl_get, api_url, _proxy(), timeout_s=max(0.01, float(TIMEOUT))
            )
            if is_disclosure and status == 404:
                return status, "", "curl_cffi"
            if status == 429:
                _pacer.record_refusal()
                host_cooldowns().record("www.ozon.ru", 30.0, reason="http 429", status_code=429)
                return status, body, "curl_cffi"
            if (
                status == 200
                and body
                and not body.lstrip().startswith("<")
                and (
                    _challenge.classify_http_challenge(200, body, provider="ozon", what="composer", tier="curl_cffi")
                    is None
                )
            ):
                host_cooldowns().clear("www.ozon.ru")
                if _cacheable_composer(body, safe_path):
                    _cache.set(safe_path, (status, body))
                return status, body, "curl_cffi"
            if status == 403:
                log_event("Ozon Tier-1 403 (Cloudflare __cf_bm); trying CDP", level=logging.DEBUG, logger_name=__name__)
        except Exception as exc:
            log_event(_redact(f"Ozon Tier-1 exception: {exc}; trying CDP"), level=logging.DEBUG, logger_name=__name__)

        try:
            status, body = await _cdp_fetch_json(api_url, ctx)
            if status == 429:
                _pacer.record_refusal()
                host_cooldowns().record("www.ozon.ru", 30.0, reason="cdp 429", status_code=429)
            elif status == 200 and body and not body.lstrip().startswith("<"):
                host_cooldowns().clear("www.ozon.ru")
                if _cacheable_composer(body, safe_path):
                    _cache.set(safe_path, (status, body))
            return status, body, "cdp"
        except NavBlocked as exc:
            if err := classify_nav_blocked(exc, provider="ozon", allow_rate_limit=False):
                raise_tool_error(err)
            return (exc.status, str(exc), "cdp_blocked") if exc.status else (0, str(exc), "cdp_failed")
        except ToolError:
            raise
        except Exception as exc:
            return 0, str(exc), "cdp_failed"


def _raise_non_widget_challenge(payload: Any, *, what: str, tier: str) -> None:
    if isinstance(payload, dict) and (m := _challenge.detect_challenge_json(payload)):
        msg = f"ozon returned a {m.challenge_type} challenge payload for {what} via {tier} ({m.reason})."
        raise_tool_error(ChallengeRequiredError(msg, provider="ozon", challenge_type=m.challenge_type))


def _raise_composer_status(status_code: int, tier: str, body: str, preview_len: int, *, what: str = "composer") -> None:
    """Raise a typed ToolError when composer fetch returned a non-200 status."""
    if status_code == 200:
        return
    if status_code == 0:
        raise_tool_error(_all_tiers_failed_error(tier, body, preview_len))
    if status_code == 403:
        if err := _challenge.classify_http_challenge(403, body, provider="ozon", what=what, tier=tier):
            raise_tool_error(err)
        raise_tool_error(_ozon_blocked_error(tier, body))
    if status_code == 429:
        cd = host_cooldowns().active("www.ozon.ru")
        raise_tool_error(RateLimitedError("ozon", retry_after_s=round(cd.remaining_s, 1) if cd else 30.0))
    raise_tool_error(TransportDownError(f"Ozon returned HTTP {status_code} via {tier}", status_code=status_code))


def _ozon_blocked_error(tier: str, detail: str = "") -> TransportDownError:
    """Build the actionable 403-blocked TransportDownError for the current tier."""
    message = (
        f"Ozon returned HTTP 403 via {tier}. "
        "CDP may be reachable, but the browser session is blocked by Ozon/Cloudflare. "
        "Open ozon.ru in the Chrome CDP profile, solve any captcha/challenge, then retry."
    )
    if safe := _safe_block_detail(detail, 160):
        message += f" Detail: {safe}"
    return TransportDownError(message, status_code=403)


def _all_tiers_failed_error(tier: str, body: str, limit: int) -> TransportDownError:
    """R-OZON-CDP-FAILURE-HINT: tier "cdp" means Chrome answered and the request in the Ozon tab failed or timed
    out (audit cycle 2: a parallel comparison, Chrome running, was told to start Chrome); others: no browser."""
    if tier == "cdp":
        return TransportDownError(
            "Tier-1 (curl_cffi) blocked, and the request inside the Chrome Ozon tab failed or timed out "
            "(Chrome is running; do not restart it). Retry once, alone if this ran beside other "
            f"marketplaces. Last error: {body[:limit]}"
        )
    return TransportDownError(
        "Tier-1 (curl_cffi) blocked AND Tier-2 (CDP) unreachable. "
        f"Start Chrome ({cdp_setup_hint()}) and ensure the CDP port is open. "
        f"Last error: {body[:limit]}"
    )


def _decode_composer_json(status_code: int, body: str, tier: str, what: str, *, err_limit: int = 200) -> dict[str, Any]:
    """Validate composer HTTP status and decode JSON, classifying blocks/429 before parser_drift."""
    _raise_composer_status(status_code, tier, body, err_limit, what=what)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        if err := classify_non_json_response(body, provider="ozon", what=what, tier=tier):
            raise_tool_error(err)
        raise_tool_error(ParserDriftError(f"non-JSON response body via {tier}; preview: {body[:200]}"))
    if not isinstance(payload, dict) or not isinstance(payload.get("widgetStates"), dict):
        _raise_non_widget_challenge(payload, what=what, tier=tier)
        raise_tool_error(ParserDriftError("expected object payload with widgetStates object"))
    return payload


def _canonical_product_path_from_input(raw_input: str) -> tuple[str | None, dict[str, Any] | None]:
    raw = raw_input.strip()
    if raw.isascii() and raw.isdigit():
        if len(raw) > 64 or int(raw) <= 0:
            return None, {"status": "error", "type": "invalid_arguments", "message": "Ozon product id must be positive"}
        return f"/product/{raw}/", None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None, {"status": "error", "type": "invalid_arguments", "message": "Invalid Ozon URL"}
    if parts.scheme or parts.netloc:
        if parts.scheme != "https" or not url_on_hosts(raw, ALLOWED_HOSTS):
            return None, {"status": "error", "type": "invalid_arguments", "message": "URL must be on ozon.ru"}
        raw = parts.path
    else:
        raw = parts.path
    if not raw.startswith("/product/"):
        return None, {
            "status": "error",
            "type": "invalid_arguments",
            "message": "Pass SKU, /product/<digits>/ path, or full ozon.ru URL",
        }

    normalized = posixpath.normpath(raw)
    if not normalized.startswith("/"):
        normalized = "/" + normalized
    if not normalized.endswith("/"):
        normalized += "/"
    match = PRODUCT_SLUG_RE.match(normalized)
    if not match or len(match.group(1)) > 64 or int(match.group(1)) <= 0:
        return None, {
            "status": "error",
            "type": "invalid_arguments",
            "message": f"path must match /product/<digits>/ or /product/<slug>-<digits>/ — got {normalized!r} (SSRF protection)",
        }
    return f"/product/{match.group(1)}/", None


def _search_tile_product_link(link: str) -> tuple[str, str] | None:
    link = link.strip()
    if not link:
        return None
    if link.startswith("/"):
        canonical, _error = _canonical_product_path_from_input(link)
        if not canonical:
            return None
        return f"https://www.ozon.ru{link}", canonical
    parts = urllib.parse.urlsplit(link)
    if parts.scheme != "https" or "@" in parts.netloc or not url_on_hosts(link, ALLOWED_HOSTS):
        return None
    canonical, _error = _canonical_product_path_from_input(parts.path)
    if not canonical:
        return None
    return f"https://www.ozon.ru{canonical}", canonical


@mcp.tool(
    name="ozon_card",
    annotations=ToolAnnotations(
        title="Ozon Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def ozon_card(
    sku_or_path: Annotated[
        str,
        Field(
            description="SKU integer-as-string, full Ozon URL, or /product/<digits>/ path. "
            "Other paths are rejected (SSRF prevention).",
        ),
    ],
    ctx: Context | None = None,
) -> OzonCardResponse:
    """Fetch Ozon product card data via composer-api.bx.

    Tier-1 (curl_cffi) tried first. Falls back to Tier-2 (Chrome CDP at port
    9222) when Tier-1 hits Cloudflare 403. Tier-2 requires the operator running Chrome
    via scripts/start_chrome_cdp.ps1 (Windows) or scripts/start_chrome_cdp.sh (Linux/macOS) first.

    fields the page does not carry are None, never 0; an empty payload is a healthy response, not an error.

    Full field list and error codes: `guide://ozon/ozon_card`.
    """
    log_event("ozon_card.start", sku=str(sku_or_path)[:120])
    try:
        target_path, error = _canonical_product_path_from_input(sku_or_path)
        if error:
            log_event("ozon_card.invalid_input", error=error.get("type"))
            raise_tool_error(BadRequestError(error.get("message", "invalid sku_or_path")))

        assert target_path is not None
        log_event(f"ozon_card: {target_path}", logger_name=__name__)
        sku = target_path.strip("/").split("/")[1]
        official, official_note = await official_api.try_card(_settings, sku, target_path, proxy=_proxy())
        if official is not None:
            return official
        status_code, body, tier = await _fetch_composer(target_path, ctx)
        payload = _decode_composer_json(status_code, body, tier, "card", err_limit=200)

        parsed = _parse_widgets(payload)
        duty_shown, parsed["customs_duty_rub"] = customs_duty(payload["widgetStates"])
        parsed["status"] = "success"
        parsed["url"] = f"https://www.ozon.ru{target_path}"
        parsed["tier_used"] = tier
        warnings = R.validate_offer({**parsed, "in_stock": parsed.get("is_available")}, require_title=False)
        warnings += [customs_warning(parsed["customs_duty_rub"])] if duty_shown else []
        result = R.attach_meta(parsed, [*warnings, *([official_note] if official_note else [])], source="ozon_card")
        log_event("ozon_card.done", tier=tier, status="success")
        return OzonCardResponse(**result)
    except ToolError:
        raise
    except Exception as exc:
        log_event("ozon_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"ozon_card failed: {exc}"))


def _safe_review_page_path(sku: str, next_button: str) -> str | None:
    """Rebuild a paginated reviews path from VALIDATED components of the upstream
    nextButton. The raw upstream string is never forwarded to fetch() — page,
    page_key and sort are parsed out, each checked against a strict allowlist,
    and the path is reassembled then matched against PRODUCT_REVIEWS_PAGED_RE.
    Returns None if anything is missing or fails validation.
    """
    if not isinstance(next_button, str) or not next_button or not next_button.startswith("?"):
        return None
    qs = urllib.parse.parse_qs(next_button[1:])
    page = (qs.get("page") or [""])[0]
    page_key = (qs.get("page_key") or [""])[0]
    sort = (qs.get("sort") or [_DEFAULT_REVIEW_SORT])[0]
    if not page.isdigit() or int(page) < 1 or int(page) > 1000:
        return None
    if not _REVIEW_PAGE_KEY_RE.match(page_key):
        return None
    if sort not in _ALLOWED_REVIEW_SORTS:
        return None
    path = f"/product/{sku}/reviews/?page={page}&page_key={page_key}&sort={sort}"
    return path if PRODUCT_REVIEWS_PAGED_RE.match(path) else None


@mcp.tool(
    name="ozon_reviews",
    annotations=ToolAnnotations(
        title="Ozon Product Reviews",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def ozon_reviews(
    sku_or_path: Annotated[
        str,
        Field(
            description="SKU integer-as-string, full Ozon URL, or /product/<digits>/ path. "
            "Normalized to /product/<digits>/reviews/ (SSRF-allowlisted).",
        ),
    ],
    limit: Annotated[
        int,
        Field(
            default=20,
            description="Max review texts to return (1..100). Distribution+total always full.",
        ),
    ] = 20,
    sort: Annotated[
        str,
        Field(
            default="recent",
            description='Review ordering. Aliases: "recent"/"default" -> Ozon\'s new-and-helpful order '
            "(not strict chronology), "
            '"best"/"highest" -> highest rated first, '
            '"worst"/"lowest"/"complaints" -> LOWEST rated first. '
            "Raw API values usefulness_desc/score_desc/score_asc also accepted.",
        ),
    ] = "recent",
    ctx: Context | None = None,
) -> OzonReviewsResponse:
    """Fetch Ozon product review texts + star distribution via composer-api.bx.

    Tier-1 (curl_cffi) tried first, Tier-2 (Chrome CDP) fallback — same path
    as ozon_card. Returns review texts (comment/positive/negative), per-review
    score, helpfulness votes, date, plus the overall star
    distribution and total count.

    Pages are walked automatically (30/page) until `limit` texts are collected
    or pages run out, deduplicating by review uuid. Hard cap of 10 pages.

    ## Reviews are pooled per card family, not per product

    Ozon shows one shared pool for every variant of a card, and those variants
    are frequently different products — different wattage, different brand. So
    `rating_score` and `distribution` describe the POOL, not the SKU asked for.
    Each review carries `item_id`, the SKU it is really about; `own_reviews`
    counts the returned reviews whose `item_id` matches `requested_item_id`, and
    `pool_variants` names every SKU in the pool. Filter by `item_id` before
    drawing any conclusion about a product, and say so when `own_reviews` is 0 —
    a headline 4.8 can be borrowed entirely from neighbours.

    a later page that fails after reviews were collected is a PARTIAL SUCCESS (partial=True, stop_reason set), not an error.

    Full field list and error codes: `guide://ozon/ozon_reviews`.
    """
    log_event("ozon_reviews.start", sku=str(sku_or_path)[:120], limit=limit, sort=sort)
    try:
        result = await _ozon_reviews_impl(sku_or_path, limit, sort, ctx)
        log_event("ozon_reviews.done", status=result.status, returned=result.returned)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("ozon_reviews.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"ozon_reviews failed: {exc}"))


async def _ozon_reviews_impl(
    sku_or_path: str,
    limit: int,
    sort: str,
    ctx: Context | None,
) -> OzonReviewsResponse:
    """ozon_reviews implementation — kept separate so the public tool can wrap
    it in a catch-all that converts unexpected exceptions to a typed ToolError.

    First-page failures raise ToolError (BadRequestError / TransportDownError /
    ParserDriftError). Once at least one review is collected, a later-page
    failure (including a missing widgetStates object) degrades to
    a partial-success return (partial=True, stop_reason set). Valid empty
    containers remain successful no-results responses.
    """
    if limit < 1 or limit > 100:
        raise_tool_error(BadRequestError("limit must be an integer from 1 to 100"))

    sort_norm = (sort or "recent").strip().lower()
    api_sort = _REVIEW_SORT_ALIASES.get(sort_norm, sort_norm)
    if api_sort not in _ALLOWED_REVIEW_SORTS:
        raise_tool_error(
            BadRequestError(
                f"sort must be one of {sorted(_REVIEW_SORT_ALIASES)} or {sorted(_ALLOWED_REVIEW_SORTS)} — got {sort!r}"
            )
        )

    canonical_path, error = _canonical_product_path_from_input(sku_or_path)
    if error:
        raise_tool_error(BadRequestError(error.get("message", "invalid sku_or_path")))
    # Same contract as above: the error branch raises, so the path is set.
    assert canonical_path is not None
    sku = canonical_path.strip("/").split("/")[1]
    base_reviews = f"/product/{sku}/reviews/"
    if not PRODUCT_REVIEWS_PATH_RE.match(base_reviews):
        raise_tool_error(BadRequestError("SSRF guard: bad reviews path"))
    # First-page path carries ?sort= directly (verified: works without page_key).
    target_path = base_reviews if api_sort == _DEFAULT_REVIEW_SORT else f"{base_reviews}?sort={api_sort}"
    if not PRODUCT_REVIEWS_PAGED_RE.match(target_path):
        raise_tool_error(BadRequestError("SSRF guard: bad reviews path"))
    log_event(f"ozon_reviews: {target_path} (limit={limit}, sort={api_sort})", logger_name=__name__)
    official, official_note = await official_api.try_reviews(
        _settings, sku, target_path, limit, api_sort, proxy=_proxy()
    )
    if official is not None:
        return official

    def _widget(widgets: dict, prefix: str) -> dict:
        for k, v in widgets.items():
            if k.startswith(prefix):
                try:
                    parsed = json.loads(v) if isinstance(v, str) else v
                except (json.JSONDecodeError, TypeError):
                    return {}
                # a drifted widget body (null/list/scalar) must yield {} so the
                # caller's .get() chain can't crash (audit wave-2 DRIFT).
                return parsed if isinstance(parsed, dict) else {}
        return {}

    MAX_PAGES = 10  # 10 * 30 ≈ 300 reviews ceiling regardless of limit
    collected: list[dict[str, Any]] = []
    pending_cache: list[tuple[str, str]] = []
    pool_variants: dict[str, str] = {}
    seen_uuids: set[str] = set()
    score_first: dict[str, Any] = {}
    total_from_paging: Any = None
    tier_used: str | None = None
    next_path: str | None = target_path
    pages = 0
    partial = False
    stop_reason: str | None = None
    last_error: dict[str, Any] | None = None

    while next_path and len(collected) < limit and pages < MAX_PAGES:
        status_code, body, tier = await _fetch_composer(next_path, ctx)
        tier_used = tier
        if status_code != 200:
            if not collected:
                _raise_composer_status(status_code, tier, body, 300, what="reviews")
            partial = True
            if status_code == 0:
                stop_reason = "all_tiers_failed"
                last_error = {"type": "all_tiers_failed", "message": _redact(body[:300])}
            elif status_code == 403:
                stop_reason = "blocked"
                ch = _challenge.classify_http_challenge(403, body, provider="ozon", what="reviews", tier=tier)
                last_error = {"type": "blocked", "code": 403, "tier": tier, "message": _safe_block_detail(body, 200)}
                if ch is not None:
                    last_error["challenge_type"] = ch.challenge_type
            elif status_code == 429:
                stop_reason = "rate_limited"
                last_error = {"type": "rate_limited", "code": 429, "tier": tier}
            else:
                stop_reason = "http"
                last_error = {"type": "http", "code": status_code, "tier": tier, "preview": _redact(body[:200])}
            break
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            non_json_err = classify_non_json_response(body, provider="ozon", what="reviews", tier=tier)
            if not collected:
                if non_json_err is not None:
                    raise_tool_error(non_json_err)
                raise_tool_error(ParserDriftError(f"non-JSON response body via {tier}; preview: {body[:200]}"))
            partial, stop_reason = True, ("blocked" if non_json_err is not None else "parse")
            last_error = {"type": stop_reason, "tier": tier, "preview": _redact(body[:200])}
            break
        if not isinstance(payload, dict) or not isinstance(payload.get("widgetStates"), dict):
            if not collected:
                _raise_non_widget_challenge(payload, what="reviews", tier=tier)
                raise_tool_error(ParserDriftError("expected object payload with widgetStates object"))
            # A later page without widgetStates is drift or a throttle page; keep
            # what was read and say so instead of discarding it.
            partial = True
            stop_reason = "parse"
            last_error = {"type": "parse", "tier": tier, "message": "expected object payload with widgetStates object"}
            break

        widgets = payload.get("widgetStates") or {}
        pages += 1
        if not score_first:
            score_first = _widget(widgets, "webReviewProductScore")

        list_w = _widget(widgets, "webListReviews")
        # products maps every SKU sharing this pool to its name, which is what
        # turns a foreign item_id into something a caller can act on.
        raw_products = list_w.get("products")
        if isinstance(raw_products, dict):
            for variant_sku, info in raw_products.items():
                if isinstance(info, dict) and isinstance(info.get("name"), str):
                    pool_variants.setdefault(str(variant_sku), info["name"][:200])
        paging = list_w.get("paging")
        if not isinstance(paging, dict):
            paging = {}  # a non-dict paging drift must not crash the nested .get
        if total_from_paging is None:
            total_from_paging = paging.get("total")

        reviews_list = list_w.get("reviews")
        for r in reviews_list if isinstance(reviews_list, list) else []:
            if len(collected) >= limit:
                break
            if not isinstance(r, dict):
                continue
            raw_uuid = r.get("uuid")
            uuid = str(raw_uuid) if isinstance(raw_uuid, (str, int)) and not isinstance(raw_uuid, bool) else ""
            if uuid and uuid in seen_uuids:
                continue
            if uuid:
                seen_uuids.add(uuid)
            collected.append(_parse_review_item(r))

        pending_cache.append((next_path, body))
        if len(collected) >= limit:
            # Enough texts: the next page will not be fetched, so its cursor is
            # not validated either — a cursor we never follow is not a partial.
            next_path = None
            break
        nb = paging.get("nextButton")
        if nb:
            candidate_next = _safe_review_page_path(sku, nb)
            if not candidate_next:
                pending_cache.pop()
                partial = True
                stop_reason = "invalid_next_button"
                last_error = {"type": "invalid_next_button"}
                next_path = None
            else:
                next_path = candidate_next
        else:
            next_path = None

    if next_path and len(collected) < limit and pages >= MAX_PAGES:
        partial = True
        stop_reason = "max_pages"
        last_error = {"type": "max_pages", "max_pages": MAX_PAGES}

    distribution: dict[str, Any] = {}
    score_rows = score_first.get("score") or []
    if not isinstance(score_rows, list):
        score_rows = []
    for row in score_rows:
        if isinstance(row, dict) and row.get("title"):
            stars = re.sub(r"[^\d]", "", str(row["title"]))
            if stars:
                distribution[stars] = row.get("value")

    requested_item_id = _coerce_review_item_id(sku)
    review_warnings = R.validate_review_block(
        {
            "returned": len(collected),
            "reviews": collected,
            "reviews_count": score_first.get("reviewsCount") or total_from_paging,
            "rating_score": score_first.get("totalScore"),
        }
    )
    if collected:
        unattributed = sum(1 for r in collected if r.get("item_id") is None)
        if unattributed == len(collected):
            review_warnings.append(
                f"review_item_id_missing: all {len(collected)} returned reviews have item_id=None; "
                "own_reviews=0 is unverified (itemId drift?)"
            )
        elif unattributed > 0:
            review_warnings.append(
                f"info:review_item_id_missing: {unattributed}/{len(collected)} returned reviews have item_id=None"
            )

    result = OzonReviewsResponse(
        **R.attach_meta(
            {
                "status": "success",
                "url": f"https://www.ozon.ru{target_path}",
                "tier_used": tier_used,
                "sort": api_sort,
                "rating_score": score_first.get("totalScore"),
                "reviews_count": score_first.get("reviewsCount") or total_from_paging,
                "distribution": distribution,
                "pages_fetched": pages,
                "returned": len(collected),
                "partial": partial,
                "stop_reason": stop_reason,
                "last_error": last_error,
                "requested_limit": limit,
                "reviews": collected,
                "requested_item_id": requested_item_id,
                "own_reviews": sum(
                    1 for r in collected if requested_item_id is not None and r.get("item_id") == requested_item_id
                ),
                "pool_variants": pool_variants,
            },
            [*review_warnings, *([official_note] if official_note else [])],
            source="ozon_reviews",
        )
    )
    for cache_path, cache_body in pending_cache:
        if _cache.get(cache_path) is None:
            _cache.set(cache_path, (200, cache_body))
    return result


# START_BLOCK_SEARCH
# R-OZON-SEARCH-NUMERIC: normalize tile values with shared helpers, retaining raw-value diagnostics.


def _atom_text(atom: dict, type_key: str) -> str | None:
    """Extract text from a mainState atom of given type."""
    if atom.get("type") != type_key:
        return None
    inner = atom.get(type_key) or {}
    if isinstance(inner, dict) and "text" in inner:
        v = inner["text"]
        if isinstance(v, str):
            return v
        if isinstance(v, dict) and "text" in v:
            nested = v["text"]
            return nested if isinstance(nested, str) else None
        if isinstance(v, list) and v:
            first = v[0]
            if isinstance(first, dict) and "text" in first:
                nested = first["text"]
                return nested if isinstance(nested, str) else None
    return None


def _is_search_stock_label(text: str) -> bool:
    """Retain stock messages without requiring them to contain a unit count."""
    label = " ".join(text.casefold().split()).rstrip(".! ")
    return (
        "осталось" in label
        or "шт" in label
        or label
        in {
            "нет в наличии",
            "нет на складе",
            "товар закончился",
            "распродано",
            "в наличии",
            "есть в наличии",
        }
    )


def _parse_search_tile(item: Any) -> dict[str, Any]:
    """Parse a single tileGridDesktop item (Ozon search result, Nov 2026 schema).

    Top-level keys: action, brandLogo, id, isAdult, mainState, multiButton, sku, tileImage,
    topRightButtons, trackingInfo. Title and price live as atoms inside mainState (priceV2, textAtom, etc.).
    """
    if not isinstance(item, dict):
        return {}
    raw_sku = item.get("sku") or item.get("id")
    out: dict[str, Any] = {"price_kind": None}
    if isinstance(raw_sku, (str, int)) and not isinstance(raw_sku, bool):
        out["sku"] = raw_sku
    action = item.get("action") or {}
    link = action.get("link") if isinstance(action, dict) else None
    if isinstance(link, str) and link:
        normalized_link = _search_tile_product_link(link)
        if normalized_link:
            url, canonical = normalized_link
            out["url"] = url
            out["canonical_path"] = canonical
            out["card_input"] = canonical
    tile_image = item.get("tileImage")
    images = tile_image.get("items") if isinstance(tile_image, dict) else None
    first = images[0] if isinstance(images, list) and images else None
    image = first.get("image") if isinstance(first, dict) and first.get("type") == "image" else None
    out["image_url"] = image.get("link") if isinstance(image, dict) and isinstance(image.get("link"), str) else ""
    main_state = item.get("mainState") or []
    if not isinstance(main_state, list):
        main_state = []
    title = None
    price_text = None
    price_original_text = None
    rating = None
    rating_count = None
    stock_label = None
    for atom in main_state:
        if not isinstance(atom, dict):
            continue
        t = atom.get("type")
        if t == "textAtom":
            inner = atom.get("textAtom") or {}
            if not isinstance(inner, dict):
                continue
            text = inner.get("text")
            if not title and isinstance(text, str):
                title = text
        elif t == "textDS":
            inner = atom.get("textDS") or {}
            if not isinstance(inner, dict):
                continue
            text = inner.get("text")
            test_info = inner.get("testInfo") or {}
            test_id = test_info.get("automatizationId") if isinstance(test_info, dict) else None
            if isinstance(text, str) and not title and (atom.get("id") == "name" or test_id == "tile-name"):
                title = text
            elif isinstance(text, str) and not stock_label and _is_search_stock_label(text):
                stock_label = text
        elif t == "priceV2":
            pv = atom.get("priceV2") or {}
            if not isinstance(pv, dict):
                continue
            raw_price_entries = pv.get("price") or []
            if not isinstance(raw_price_entries, list):
                continue
            entries = [
                e for e in raw_price_entries if isinstance(e, dict) and isinstance(e.get("text"), str) and e.get("text")
            ]
            # Tile price first, struck original second; skip adjacent split/conditional siblings.
            style = pv.get("priceStyle")
            card_styled = isinstance(style, dict) and style.get("styleType") == "CARD_PRICE"
            struck = [e for e in entries if e.get("textStyle") == "ORIGINAL_PRICE"]
            skip = {"ORIGINAL_PRICE", "INSTALLMENT_PRICE", "SPLIT_PRICE", "CREDIT_PRICE"}
            if not card_styled:
                skip.add("CARD_PRICE")
            non_orig = [e for e in entries if e.get("textStyle") not in skip]
            is_cond, is_decoy = R.is_conditional_price_text, R.is_decoy_price_text
            regular = [e for e in non_orig if not is_cond(e["text"]) and not is_decoy(e["text"])]
            picked = regular or ([] if not card_styled and all(is_cond(e["text"]) for e in non_orig) else non_orig)
            if picked and not price_text:
                price_text = picked[0].get("text")
                if price_text and card_styled:
                    out["price_kind"] = "card"
            if not price_original_text:
                fallback_orig = regular[1].get("text") if len(regular) >= 2 else None
                price_original_text = struck[0].get("text") if struck else fallback_orig
        elif t == "labelList":
            ll = atom.get("labelList") or {}
            if not isinstance(ll, dict):
                continue
            raw_items = ll.get("items") or []
            if not isinstance(raw_items, list):
                continue
            for it in raw_items:
                if not isinstance(it, dict):
                    continue  # a non-object label item must not crash the tile
                tit = it.get("title") or ""
                if isinstance(tit, str) and _is_search_stock_label(tit):
                    stock_label = tit
        elif t == "labelListV2":
            llv2 = atom.get("labelListV2") or {}
            if not isinstance(llv2, dict):
                continue
            # A tile carries TWO labelListV2 atoms: "tile-list-labels" (badges like
            # "Оригинал") and "tile-list-rating" (star rating + review count). Only
            # the rating list holds what we want, so badge text can't be a rating.
            test_info = llv2.get("testInfo") or {}
            auto_id = (test_info.get("automatizationId") if isinstance(test_info, dict) else None) or ""
            if auto_id and auto_id != "tile-list-rating":
                continue
            raw_items = llv2.get("items") or []
            if not isinstance(raw_items, list):
                continue
            for sub in raw_items:
                if not isinstance(sub, dict) or sub.get("type") != "text":
                    continue
                txt_obj = sub.get("text") or {}
                txt = txt_obj.get("text") if isinstance(txt_obj, dict) else None
                if not isinstance(txt, str) or not txt:
                    continue
                # A plain decimal score is the rating, not a counter/magnitude.
                if rating is None and re.fullmatch(r"\d[.,]\d+", txt.strip()):
                    rating = txt
                # Every other rating-list text goes to the shared strict count
                # parser: отзывов/оценок, grouped digits and parentheses are supported,
                # magnitude forms refused (the old filter dropped supported counters, #226).
                elif rating_count is None:
                    rating_count = R.coerce_count(txt)
    out["title"] = title
    out["price"] = price_text
    out["price_original"] = price_original_text
    out["rating"] = rating
    out["rating_count"] = rating_count
    out["stock"] = stock_label
    # Validate raw values before coercion so a refused price/rating does not
    # silently become a healthy null. This internal key is not in the wire model.
    validation_warnings = R.validate_offer(out, require_title=True)
    if validation_warnings:
        out["_validation_warnings"] = validation_warnings
    out["price"] = R.coerce_price(price_text)
    orig = R.coerce_price(price_original_text)
    out["price_original"] = orig if (out["price"] is None or orig is None or orig > out["price"]) else None
    out["rating"] = R.coerce_rating(rating)
    return out


def _aggregate_offer_warnings(items: list[dict]) -> list[str]:
    """Roll per-item validation into connector-level warnings. Reports the COUNT
    of items hitting each invariant so a systemic drift (every tile missing a
    price) is loud, while a single odd listing stays quiet-ish.
    """
    if not items:
        return ["no_items: search returned zero parseable product tiles (grid widget drift?)"]
    from collections import Counter

    tally: Counter = Counter()
    for it in items:
        for w in it.get("_validation_warnings") or R.validate_offer(it, require_title=True):
            tally[w.split(":")[0]] += 1
    n = len(items)
    out: list[str] = []
    # half the items = systemic drift, but a 1-item result must still warn
    # (parity with wb fix, audit 2026-06-01: max(2,...) suppressed n==1 drift).
    threshold = max(1, n // 2)
    for code, hits in tally.items():
        if hits >= threshold:
            out.append(f"{code}: {hits}/{n} items affected (likely schema drift)")
    return out


@mcp.tool(
    name="ozon_search",
    annotations=ToolAnnotations(
        title="Ozon Catalog Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def ozon_search(
    query: Annotated[
        str,
        Field(
            description="Russian search text.",
        ),
    ],
    page: Annotated[
        int,
        Field(
            default=1,
            description="Result page (1..10).",
        ),
    ] = 1,
    ctx: Context | None = None,
) -> OzonSearchResponse:
    """Search Ozon catalog. Tier-1 curl_cffi → Tier-2 CDP fallback.

    Returns sku/title/price/rating per item. Schema parses Nov 2026
    `tileGridDesktop-*` widgets with `mainState` atom structure.

    zero parsed items is NOT an error, but not healthy either: count=0 carries a
    `no_items` warning (meta.healthy=false).

    Full field list and error codes: `guide://ozon/ozon_search`.
    """
    log_event("ozon_search.start", query=str(query)[:100], page=page)
    try:
        result = await _ozon_search_impl(query, page, ctx)
        log_event("ozon_search.done", status=result.status, count=result.count)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("ozon_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"ozon_search failed: {exc}"))


def _search_items_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse ``tileGridDesktop-*`` widgets of a composer payload into tile dicts.

    Split out of the tool so an offline fixture runs the exact parse path —
    the live capture of 2026-08-07 lives in
    ``tests/fixtures/search_composer_live.json``.
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    widgets = payload.get("widgetStates") or {}
    # Nov 2026 schema: tileGridDesktop-* contains items array of product tiles.
    for key, val in widgets.items():
        if not key.startswith("tileGridDesktop-"):
            continue
        try:
            data = json.loads(val) if isinstance(val, str) else val
        except (json.JSONDecodeError, TypeError):
            continue
        # widget body or its items may drift to a non-object — must not crash
        # the slice/loop before per-item guards (audit wave-2 round-2 DRIFT).
        if not isinstance(data, dict):
            continue
        tile_items = data.get("items")
        if not isinstance(tile_items, list):
            continue
        for item in tile_items[:50]:
            if not isinstance(item, dict):
                continue  # a null/non-object tile must not crash the search
            parsed = _parse_search_tile(item)
            sku = parsed.get("sku")
            if not isinstance(sku, (str, int)) or isinstance(sku, bool):
                continue
            sku_key = str(sku)
            if not sku_key or sku_key in seen:
                continue
            if not parsed.get("title"):
                continue  # skip non-product tiles (banners, ads)
            seen.add(sku_key)
            items.append(parsed)
    return items


async def _ozon_search_impl(
    query: str,
    page: int,
    ctx: Context | None,
) -> OzonSearchResponse:
    """ozon_search implementation — kept separate so the public tool can wrap
    it in a catch-all that converts unexpected exceptions to a typed ToolError.
    """
    if not (query or "").strip():
        raise_tool_error(BadRequestError("query must not be empty"))
    if page < 1 or page > 10:
        raise_tool_error(BadRequestError("page must be an integer from 1 to 10"))
    official, official_note = await official_api.try_search(_settings, query, page, proxy=_proxy())
    if official is not None:
        return official
    search_params = httpx.QueryParams({"text": query, "page": str(page)})
    search_path = f"/search/?{search_params}"
    log_event(f"ozon_search: {query} page={page}", logger_name=__name__)

    status_code, body, tier = await _fetch_composer(search_path, ctx)

    if tier == "invalid_path":
        raise_tool_error(BadRequestError(body))
    payload = _decode_composer_json(status_code, body, tier, "search", err_limit=300)

    items = _search_items_from_payload(payload)
    # The tool returns at most 30 items, so the delivered answer and the parsed
    # page are two different numbers. `count` is the delivered one (it always
    # equals len(items)); the parsed one travels as parsed_count and the
    # answer says so in a truncation warning — the old code published the
    # parsed total as `count` and called a cut page complete (R06).
    delivered = items[:SEARCH_ITEM_LIMIT]
    parsed_count = len(items)

    # The selfcheck compares this payload against the captured family
    # registry; the tool's own answer now carries the same drift signal, so
    # an agent does not need a human running doctor to learn the shape moved.
    # A tile parser that stopped reading action.link still yields titled,
    # priced tiles — but every result silently lost its url/card_input, and
    # only this family check notices. The health check runs on exactly the
    # items the agent receives, never on the ones the cap dropped. Zero items
    # stay out: every per-item family is vacuously absent there and the
    # no_items warning covers it.
    warnings = _aggregate_offer_warnings(delivered)
    if delivered:
        drift = R.shape_drift_warning({"items": delivered}, SEARCH_REQUIRED_FAMILIES, source="ozon_search")
        if drift:
            warnings.append(drift)
    if parsed_count > len(delivered):
        warnings.append(
            f"info:truncated: {parsed_count} tiles parsed from the page, {len(delivered)} returned "
            f"(this tool returns at most {SEARCH_ITEM_LIMIT} items); count is the returned number"
        )

    return OzonSearchResponse(
        **R.attach_meta(
            {
                "status": "success",
                "query": query,
                "page": page,
                "tier_used": tier,
                "count": len(delivered),
                "parsed_count": parsed_count,
                "truncated": parsed_count > len(delivered),
                "items": delivered,
            },
            [*warnings, *([official_note] if official_note else [])],
            source="ozon_search",
        )
    )


# END_BLOCK_SEARCH


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls ozon_selfcheck()
# directly. It is deliberately NOT registered as an MCP tool — selfchecks are
# operator diagnostics, and their input/output schemas would be billed in every
# client request.
async def ozon_selfcheck(ctx: Context | None = None) -> OzonSelfcheckResponse:
    """Structural drift canary for Ozon (tri-state: success / drift_detected /
    inconclusive). Fetches live search/card/reviews + a non-default reviews sort
    and compares the widget-prefix SHAPE against the critical set, plus a parse
    smoke. Detects "a widget we depend on vanished" BEFORE it silently breaks a
    parser.

    Tri-state (audit 2026-06-01): a Cloudflare 403 / CDP-down / non-200 / non-JSON
    body is `inconclusive` (transport — Ozon's tier-1 curl_cffi is often blocked),
    NEVER drift. Only a reached-200 JSON body missing a critical widget or failing
    the parse smoke is `drift`. The reviews_sort subcheck exercises the
    sort-param path (score_asc) that ozon_reviews pagination depends on.

    ## Return Format

    OzonSelfcheckResponse: {status, healthy, connector, checks, server_version,
    server_started_at, process_id} — tri-state per subcheck
    (healthy/drift/inconclusive). Inconclusive and drift_detected are NOT errors;
    they are valid canary verdicts returned as a normal response.

    ## Error Format

    Raises ToolError (TransportDownError) ONLY on an unexpected internal bug that
    prevents the canary from producing any verdict. Transport/block/parse
    failures of individual sub-checks map to inconclusive entries, not errors.
    """
    log_event("ozon_selfcheck.start")
    try:
        result = await _ozon_selfcheck_impl(ctx)
        log_event("ozon_selfcheck.done", status=result.status)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("ozon_selfcheck.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"ozon_selfcheck failed: {exc}"))


def _selfcheck_status_entry(status: int, body: str, tier: str, name: str, baseline: str) -> dict:
    ch = (
        _challenge.classify_http_challenge(status, body, provider="ozon", what=name, tier=tier)
        if status == 403
        else None
    )
    reason = (
        "rate_limited"
        if status == 429
        else ("challenge_required" if ch else ("blocked" if status in (403, 401, 407) else "transport_down"))
    )
    note = f"http {status} ({ch.challenge_type}) via {tier}" if ch else f"http {status} via {tier}"
    return R.selfcheck_entry("inconclusive", baseline=baseline, reason=reason, notes=[note], code=status)


async def _ozon_selfcheck_impl(ctx: Context | None) -> OzonSelfcheckResponse:
    """ozon_selfcheck implementation — kept separate so the public tool can wrap
    it in a catch-all that converts unexpected exceptions to a typed ToolError.
    """
    checks: dict[str, dict] = {}

    async def _check(name: str, path: str, expected_prefixes: set[str], smoke: Callable[[dict], dict], baseline: str):
        # Whole subcheck under a hard wall-clock bound + catch-all: _fetch_composer
        # (curl_cffi thread + CDP fallback) has no total-time deadline and could
        # wedge, and a transport/decode exception must map to inconclusive, never
        # crash or hang the canary (audit 2026-06-01 CRASH_HANG).
        try:
            async with asyncio.timeout(60):
                status, body, tier = await _fetch_composer(path, ctx)
        except TimeoutError:
            checks[name] = R.selfcheck_entry(
                "inconclusive", baseline=baseline, reason="timeout", notes=[f"{name} fetch exceeded 60s wall-clock"]
            )
            return
        except Exception as exc:
            checks[name] = R.selfcheck_error_entry(
                exc, baseline=baseline, notes=[f"fetch raised {type(exc).__name__}: {str(exc)[:120]}"]
            )
            return
        if status != 200:
            checks[name] = _selfcheck_status_entry(status, body, tier, name, baseline)
            return
        try:
            payload = json.loads(body) if isinstance(body, str) else json.loads(bytes(body).decode("utf-8", "replace"))
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError, ValueError):
            raw = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
            err = classify_non_json_response(raw, provider="ozon", what=name)
            reason = err.code.value if err else "transport_down"
            note = str(err)[:160] if err else "payload not JSON (interstitial / challenge body)"
            checks[name] = R.selfcheck_entry("inconclusive", baseline=baseline, reason=reason, notes=[note])
            return
        if not isinstance(payload, dict):
            checks[name] = R.selfcheck_entry(
                "inconclusive",
                baseline=baseline,
                reason="transport_down",
                notes=[f"payload JSON not an object (got {type(payload).__name__})"],
            )
            return
        if not isinstance(payload.get("widgetStates"), dict) and (match := _challenge.detect_challenge_json(payload)):
            note = f"{match.challenge_type} JSON challenge via {tier}"
            checks[name] = R.selfcheck_entry(
                "inconclusive", baseline=baseline, reason="challenge_required", notes=[note]
            )
            return
        live_prefixes = R.widget_prefixes(payload.get("widgetStates") or {})
        d = R.diff_keys(expected_prefixes, live_prefixes)
        try:
            sm = smoke(payload)
        except Exception as exc:
            checks[name] = R.selfcheck_entry(
                "drift",
                baseline=baseline,
                missing_widgets=d["missing"],
                notes=[f"smoke raised {type(exc).__name__}: {str(exc)[:120]}"],
            )
            return
        if d["missing"]:
            checks[name] = R.selfcheck_entry(
                "drift",
                baseline=baseline,
                missing_widgets=d["missing"],
                added_widgets=d["added"][:10],
                smoke=sm,
                notes=[f"critical widget(s) vanished: {d['missing']}"],
            )
        elif not sm.get("ok"):
            notes = ["widgets present but the parse smoke found nothing to report (shape drift, or no readable price)"]
            if sm.get("shape_drift"):
                notes.insert(0, sm["shape_drift"])
            checks[name] = R.selfcheck_entry(
                "drift",
                baseline=baseline,
                missing_widgets=[],
                smoke=sm,
                notes=notes,
                reason=(
                    R.price_gate(sm.get("parsed_items", 0), sm.get("priced", 0))
                    if name == "search" and not sm.get("shape_drift")
                    else None
                ),
            )
        else:
            checks[name] = R.selfcheck_entry("healthy", baseline=baseline, added_widgets=d["added"][:10], smoke=sm)

    def _smoke_card(payload: dict) -> dict:
        p = _parse_widgets(payload)
        w = R.validate_offer({**p, "in_stock": p.get("is_available")}, require_title=False)
        return {
            "ok": bool(p.get("price") and p.get("rating_score")) and not w,
            "warnings": w,
            "price": p.get("price"),
            "rating": p.get("rating_score"),
        }

    def _smoke_search(payload: dict) -> dict:
        items = _search_items_from_payload(payload)
        # Tiles parsing is not enough: the search tool's own answer warns
        # through the same required-family registry, and the canary must
        # fail the same way when a parser-critical family vanishes.
        drift = R.shape_drift_warning({"items": items}, SEARCH_REQUIRED_FAMILIES, source="ozon_search")
        # R-SELFCHECK-GATES-PRICE: the search tool's own price (the tile parser's
        # "price"), not a second reader, and a listing with no priced tile is drift.
        n_priced = sum(1 for it in items if it.get("price") is not None)
        return {
            "ok": bool(items) and drift is None and R.price_gate(len(items), n_priced) is None,
            "parsed_items": len(items),
            "priced": n_priced,
            "shape_drift": drift,
        }

    def _smoke_reviews(payload: dict) -> dict:
        widgets = payload.get("widgetStates") or {}
        wlr: dict[str, Any] = next(
            (json.loads(v) if isinstance(v, str) else v for k, v in widgets.items() if k.startswith("webListReviews")),
            {},
        )
        revs = [r for r in (wlr.get("reviews") or []) if isinstance(r, dict)]
        parsed = [_parse_review_item(r) for r in revs]
        texts = sum(1 for r in parsed if r.get("text") or r.get("positive") or r.get("negative"))
        with_item_id = sum(1 for r in parsed if r.get("item_id") is not None)
        shape_drift = (
            "shape_drift: ozon_reviews: missing reviews[].item_id" if (texts > 0 and with_item_id == 0) else None
        )
        return {
            "ok": texts > 0 and with_item_id > 0,
            "reviews_in_page": len(revs),
            "with_text": texts,
            "with_item_id": with_item_id,
            "shape_drift": shape_drift,
        }

    await _check(
        "search", "/search/?text=сетевой фильтр&page=1", {"tileGridDesktop"}, _smoke_search, baseline="сетевой фильтр"
    )
    await _check(
        "card",
        f"/product/{_SELFCHECK_SKU}/",
        {"webPrice", "webReviewProductScore"},
        _smoke_card,
        baseline=_SELFCHECK_SKU,
    )
    await _check(
        "reviews",
        f"/product/{_SELFCHECK_SKU}/reviews/",
        {"webListReviews", "webReviewProductScore"},
        _smoke_reviews,
        baseline=_SELFCHECK_SKU,
    )
    # reviews_sort: the non-default sort-param path ozon_reviews pagination uses.
    # A drift in how Ozon honours ?sort= (or the widget under it) would silently
    # break sorted/paged review fetches — covered separately from first-page.
    await _check(
        "reviews_sort",
        f"/product/{_SELFCHECK_SKU}/reviews/?sort=score_asc",
        {"webListReviews", "webReviewProductScore"},
        _smoke_reviews,
        baseline=f"{_SELFCHECK_SKU}?sort=score_asc",
    )

    try:
        settings = get_settings()
        config_loaded = bool(settings)
    except Exception:
        config_loaded = False
    try:
        tool_count = len(await mcp.list_tools())
    except Exception:
        tool_count = 0

    result = R.selfcheck_result(
        "ozon",
        checks,
        required=("search", "card", "reviews", "reviews_sort"),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
    )
    result["config_loaded"] = config_loaded
    result["tool_count"] = tool_count
    return OzonSelfcheckResponse(**result)


@mcp.tool(
    name="ozon_seller",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
    ),
)
async def ozon_seller(
    seller_id: Annotated[
        int, Field(gt=0, le=MAX_SELLER_ID, strict=True, description="Public seller ID from ozon_card.")
    ],
    ctx: Context | None = None,
) -> OzonSellerResponse:
    """Read an Ozon seller's public legal disclosure.

    Full field list and error codes: `guide://ozon/ozon_seller`.
    """
    return await read_seller(
        seller_id, ctx, api_mode=_settings.api_mode, fetch=_fetch_composer, check_status=_raise_composer_status
    )


# Advertised output schemas are the dominant constant cost of an MCP mount:
# replace the full Pydantic tree with top-level field names (~64 % fewer
# wire tokens on the unified server).
apply_compact_output_schemas(mcp)

# The reference half of every tool description is served as an MCP resource
# (guide://<source>/<tool>) and the error taxonomy as marketplace://errors, so
# the agent pays for them when it reads them instead of on every request.
register_reference_resources(mcp)


if __name__ == "__main__":
    mcp.run(transport="stdio")
