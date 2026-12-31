"""Offline CI gate and isolated, read-only fixture reader for `marketplace-mcp baseline`."""
# START_MODULE_CONTRACT
# PURPOSE: Replay registered tools and canaries using the existing captured fixtures, not a second parser.
# SCOPE: Checkout/dev dependencies only. Transport fakes and hard guards stay in this process.
# DEPENDS: pytest; mcp_core.baselines,sources,official_api,output_schema,transport; conformance sample adapters.
# LINKS: M-CHECK-BASELINES; M-CLI-BASELINE; R-GOLDEN-BASELINES.replay; R-OFFLINE; R-FIXTURES.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _isolated: Refuse escaped network or browser access in addition to installing the fixture transports.
# _declared: Type-only fallback for endpoints with no safe upstream capture.
# _source: Measure the actual registry tools, a native canary and companion price/review captures.
# main: Default CI validation or structure-only candidate for the checkout CLI.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import socket
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, get_type_hints

import pytest
from mcp_core.baselines import FIELDS, Shape, fingerprint, observations
from mcp_core.official_api import bypass_official
from mcp_core.output_schema import registered_tools
from mcp_core.sources import BY_NAME, SOURCES, SourceSpec
from mcp_core.transport import chrome_cdp

ROOT = Path(__file__).resolve().parents[1]


# START_BLOCK_ISOLATION
@contextmanager
def _isolated() -> Iterator[None]:
    attempted = False

    def blocked(*args: Any, **kwargs: Any) -> Any:
        nonlocal attempted
        attempted = True
        raise ConnectionError("network or browser outside fixture adapter")

    with pytest.MonkeyPatch.context() as mp, bypass_official():
        mp.syspath_prepend(str(ROOT / "scripts"))
        mp.syspath_prepend(str(ROOT / "packages/marketplace-connector/tests"))
        import check_provenance as provenance

        # Reuse the gate's exact pin/line-ending rules and its documented
        # legacy exceptions, not a second, looser acceptance policy.
        if provenance._sidecar_problems() or provenance._pin_problems():
            raise ValueError("fixture provenance check failed")
        for method in ("connect", "connect_ex"):
            mp.setattr(socket.socket, method, blocked)
        mp.setattr(socket, "getaddrinfo", blocked)
        for name in ("_start_chrome_with_cdp", "_ensure_cdp_running", "_cdp_http_json", "async_playwright"):
            mp.setattr(chrome_cdp, name, blocked)
        mp.setattr(chrome_cdp, "_websockets", None)
        yield
        if attempted:
            raise ConnectionError("offline transport guard triggered")


# END_BLOCK_ISOLATION
# START_BLOCK_REPLAY
def _declared(tool: Any) -> Shape:
    """Public response model, explicitly NOT evidence of a captured upstream response."""
    schema = get_type_hints(tool)["return"].model_json_schema(mode="serialization")
    types = {"integer": "number", "string": "str", "boolean": "bool"}
    tags: dict[str, set[str]] = {}

    def visit(node: dict, path: str, depth: int) -> None:
        if depth > 6:
            return
        if "$ref" in node:
            node = schema["$defs"][node["$ref"].rsplit("/", 1)[1]]
        for alt in node.get("anyOf", ()):
            visit(alt, path, depth + 1)
        kind = node.get("type")
        if path and kind:
            tags.setdefault(path, set()).add(types.get(kind, kind))
        if kind == "array":
            visit(node.get("items", {}), path + "[]", depth + 1)
        for name, child in node.get("properties", {}).items():
            if name in FIELDS:
                visit(child, f"{path}.{name}" if path else name, depth + 1)

    visit(schema, "", 0)
    return {path: "|".join(sorted(kinds)) for path, kinds in sorted(tags.items())}


def _read_capture(spec: SourceSpec, name: str) -> Any:
    base = ROOT / "packages" / spec.package / "tests/fixtures"
    path = base / name
    if (
        path.is_symlink()
        or path.resolve().parent != base.resolve()
        or not path.with_suffix(".provenance.json").is_file()
    ):
        raise ValueError("capture missing provenance")
    if path.suffix == ".json":
        return json.loads(path.read_text(encoding="utf-8"))
    return None  # HTML is always passed through the real extractor in install_sample.


def _companions(spec: SourceSpec, module: Any, fixtures: dict[str, str], layers: dict[str, Shape]) -> None:
    # The existing transport adapters bind a multi-endpoint answer. Pin its
    # contributing inputs too, including the dedicated captured reviews page.
    extra = {
        "mvideo": {"prices": "prices.json", "details": "details_list.json", "ids": "search_ids.json"},
        "priceru": {"offers": "model_offers_live.json", "reviews": "model_reviews_live.json"},
        "funpay": {"categories": "promo_filter_steam.json"},
        "baucenter": {"article": "search_by_article_live.html"},
    }
    for role, name in extra.get(spec.name, {}).items():
        raw = _read_capture(spec, name)
        fixtures[role] = name
        if role == "reviews":
            layers["reviews"] = fingerprint({"reviews": module.parser.parse_reviews(raw)})
            layers["input.reviews"] = fingerprint(raw)
        elif role == "categories":
            layers[role] = fingerprint({"categories": module.parser.parse_promo_filter_games(raw["html"])})
        elif role == "article":
            path = ROOT / "packages" / spec.package / "tests/fixtures" / name
            layers[role] = fingerprint(module.parser.parse_search_html(path.read_text(encoding="utf-8")))
        else:
            layers[role] = fingerprint(raw)


async def _source(spec: SourceSpec) -> dict[str, Any]:
    from conformance.test_output_size import ADAPTER_BY_SOURCE, SAMPLES, install_sample

    module = importlib.import_module(spec.module)
    adapter = ADAPTER_BY_SOURCE[spec.name]
    fixtures: dict[str, str] = {}
    layers: dict[str, Shape] = {}
    measured: set[str] = set()
    for sample in SAMPLES:
        if sample.source != spec.name or sample.tool in measured:
            continue
        if sample.kind == "listing" and sample.fixture != adapter.fixture:
            continue
        role = "search" if sample.kind == "listing" else sample.tool.removeprefix(spec.tool_prefix)
        raw = _read_capture(spec, sample.fixture)
        fixtures[role] = sample.fixture
        if raw is not None and (shape := fingerprint(raw)):
            layers["input." + role] = shape
        with pytest.MonkeyPatch.context() as mp:
            args = install_sample(sample, mp)
            with observations() as signals:
                result = await getattr(module, sample.tool)(**args)
            layers[role] = fingerprint(result)
            if role == "search":
                if not result.items or not spec.selfcheck:
                    raise ValueError("empty listing or absent canary")
                # The existing adapter guarantees this listing. Its companion
                # replies may be placeholders; never learn card shapes from them.
                with observations() as canary:
                    check = await getattr(module, spec.selfcheck)()
                if check.checks[adapter.check].state != adapter.baseline:
                    raise ValueError("native canary did not reproduce the captured listing")
                for layer in ("probe.search", "probe.raw"):
                    if canary.get(layer):
                        layers[layer] = canary[layer]
            elif role == "card":
                # Only a real, separately replayed card can supply the reference.
                if signals.get("probe.card"):
                    layers["probe.card"] = signals["probe.card"]
                elif spec.name in {"compday", "bit28", "uteka", "zdravcity", "eapteka", "apteka"}:
                    layers["probe.card"] = layers[role]
        measured.add(sample.tool)
    _companions(spec, module, fixtures, layers)
    for tool in registered_tools(module.mcp):
        if tool.name not in measured:
            role = tool.name.removeprefix(spec.tool_prefix)
            if shape := _declared(getattr(module, tool.name)):
                layers["schema." + role] = shape
    return {"fixtures": fixtures, "layers": layers}


# END_BLOCK_REPLAY
# START_BLOCK_CLI
async def _candidates(source: str | None) -> dict[str, Any]:
    rows = {}
    with _isolated():
        for spec in SOURCES:
            if not spec.selfcheck or (source and spec.name != source):
                continue
            try:
                rows[spec.name] = await _source(spec)
            except (Exception, pytest.skip.Exception) as exc:
                # Upstream text, guard exceptions and node stderr are private.
                raise ValueError(f"{spec.name}: fixture replay failed ({type(exc).__name__})") from None
    return rows


def main(argv: list[str]) -> int:
    if not argv:
        from marketplace_connector.cli_baseline import run_baseline_cli

        out, err, code = run_baseline_cli(["validate"])
        sys.stdout.write(out)
        sys.stderr.write(err)
        return code
    if argv[0] != "--candidate" or len(argv) > 2:
        return 2
    source = argv[1] if len(argv) == 2 else None
    if source is not None and (source not in BY_NAME or not BY_NAME[source].selfcheck):
        return 2
    logging.disable(logging.CRITICAL)
    try:
        rows = asyncio.run(_candidates(source))
    except (ValueError, ConnectionError) as exc:
        sys.stderr.write(str(exc) + "\n")
        return 2
    sys.stdout.write(json.dumps(rows, ensure_ascii=True, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

# END_BLOCK_CLI
