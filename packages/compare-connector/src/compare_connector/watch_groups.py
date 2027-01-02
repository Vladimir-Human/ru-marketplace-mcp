"""Disjoint, bounded reads for injected watch comparers with public answer-size limits.

START_MODULE_CONTRACT
PURPOSE: Preserve complete listing evidence from adapters without an untrimmed host entry point.
SCOPE: One dispatch per source, shared caller deadline. Never split a card verification budget.
DEPENDS: asyncio; compare_connector.models_output, source_error; mcp_core.grocery_watch.
LINKS: M-WATCH-GROUPS; M-WATCH-SCAN; R-GROCERY-WATCH.coverage; R-OFFER-FRESHNESS.verification.
END_MODULE_CONTRACT
START_MODULE_MAP
  grouped_comparison: Validate group ownership, retain native rows and failures for one global watch decision.
END_MODULE_MAP
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from mcp_core.grocery_watch import WatchGap

from compare_connector.models_output import CompareResponse, SourceOutcome
from compare_connector.source_error import _source_error

# At five offers per source, three sources leave headroom for clocks, diagnostics and two winners.
# This is a request shape, not a guarantee: the caller still rejects any actual truncation.
_GROUP_SIZE = 3


async def grouped_comparison(
    sources: list[str], read: Callable[[list[str]], Awaitable[CompareResponse]], *, allow_groups: bool
) -> CompareResponse:
    """Only the watch passes here; never expose these unranked intermediate rows to a client."""
    if not allow_groups or len(sources) <= _GROUP_SIZE:
        return await read(sources)

    async def collect(names: list[str]) -> CompareResponse:
        try:
            reply = await read(names)
            if not isinstance(reply, CompareResponse):
                raise WatchGap("invalid_comparison")
            return reply
        except Exception as exc:
            # Explicit failed calls only; keep an independent sibling challenge even
            # if the adapter raises instead of returning an error outcome for this group.
            fields = _source_error(exc)
            fields.pop("detail", None)
            if isinstance(exc, TimeoutError):
                fields = {"status": "timeout", "error_code": "timeout"}
            return CompareResponse(
                sources_queried=names, source_outcomes=[SourceOutcome(source=n, **fields) for n in names]
            )

    groups = [sources[i : i + _GROUP_SIZE] for i in range(0, len(sources), _GROUP_SIZE)]
    replies = await asyncio.gather(*(collect(group) for group in groups))
    # No per-group cheapest or spread is authoritative. The caller checks the full
    # response and applies its existing identity, unit and outlier rules to the union.
    return CompareResponse(
        query=replies[0].query,
        complete=all(
            r.complete
            and r.query == replies[0].query
            and sorted(r.sources_queried) == sorted(names)
            and sorted(r.sources_ok) == sorted(names)
            and r.total_offers == len(r.offers)
            and sorted(o.source for o in r.source_outcomes) == sorted(names)
            and all(o.source in names for o in r.offers)
            for names, r in zip(groups, replies, strict=True)
        ),
        sources_queried=[name for r in replies for name in r.sources_queried],
        sources_ok=[name for r in replies for name in r.sources_ok],
        source_outcomes=[outcome for r in replies for outcome in r.source_outcomes],
        offers=[row for r in replies for row in r.offers],
        total_offers=sum(r.total_offers for r in replies),
        warnings=[note for r in replies for note in r.warnings],
    )
