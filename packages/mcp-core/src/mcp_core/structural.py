"""Task-local observation points for the operator canary. No payload storage or I/O."""
# START_MODULE_CONTRACT
# PURPOSE: Let doctor inspect payloads already passing through parser checks, without a second fetch.
# SCOPE: Synchronous, re-entrancy-safe callbacks only within the calling canary context.
# DEPENDS: stdlib collections.abc,contextlib,contextvars,typing.
# LINKS: M-STRUCTURAL; M-RESILIENCE; M-BASELINES; R-GOLDEN-BASELINES.selfcheck.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# watching: Scope a receiver to one task and restore its predecessor even on cancellation.
# observing: Keep the normal data path allocation-free.
# observe: Deliver the current payload once; never recursively report the comparison itself.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_receiver: ContextVar[Callable[[str, Any], None] | None] = ContextVar("structural_receiver", default=None)


@contextmanager
def watching(receiver: Callable[[str, Any], None]) -> Iterator[None]:
    token = _receiver.set(receiver)
    try:
        yield
    finally:
        _receiver.reset(token)


def observing() -> bool:
    return _receiver.get() is not None


def observe(layer: str, payload: Any) -> None:
    receiver = _receiver.get()
    if receiver is None:
        return
    # A receiver itself uses shape_signature. Do not turn its filtered projection
    # into another canary observation, or change the context of a sibling task.
    token = _receiver.set(None)
    try:
        receiver(layer, payload)
    finally:
        _receiver.reset(token)
