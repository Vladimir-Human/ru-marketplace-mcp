"""Submission-only MCP adapter and pure, offline offer replay. No registration side effects."""
# START_MODULE_CONTRACT
# PURPOSE: Accept a closed, opt-in feedback signal without exposing local queue controls or raw text.
# SCOPE: Local intake only; project selected comparison facts into an already approved offline case.
# DEPENDS: mcp_core.feedback,errors; compare_connector.models_output; pydantic; stdlib typing.
# LINKS: M-COMPARE-FEEDBACK; M-FEEDBACK; M-COMPARE; R-FEEDBACK; R-ERRORS; R-SECRET-REDACTION.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# submit_feedback: Strict opt-in submission with no path, approval, read or export parameters.
# replay_offer: Extract only the reviewed facts from an existing MarketOffer; never fetch a card.
# END_MODULE_MAP

from __future__ import annotations

from typing import Annotated

from mcp_core.errors import BadRequestError, PermissionDeniedError, raise_tool_error
from mcp_core.feedback import (
    FeedbackDisabled,
    FeedbackInput,
    FeedbackReceipt,
    FeedbackReferences,
    FeedbackStorageError,
    FeedbackStore,
    RegressionCase,
    ReplayRow,
)
from pydantic import BeforeValidator, Field

from compare_connector.models_output import MarketOffer

__all__ = ["FeedbackInput", "FeedbackReceipt", "replay_offer", "submit_feedback"]


# START_BLOCK_SUBMISSION
def _validate_signal(raw: object) -> FeedbackInput:
    # Map failures before the framework can quote an invalid field or its value.
    try:
        return FeedbackInput.model_validate(raw)
    except ValueError:
        pass
    raise_tool_error(BadRequestError("Invalid feedback: check source, operation, category, IDs and typed facts."))


def submit_feedback(
    feedback: Annotated[
        FeedbackInput,
        BeforeValidator(_validate_signal),
        Field(
            description="One disputed result and its IDs. Do not send queries, addresses, credentials or source text."
        ),
    ],
) -> FeedbackReceipt:
    """Submit a structured report only with consent to save it locally (MCP_FEEDBACK_DB).

    Returns a pending receipt. Only pseudonymous links and typed facts are retained;
    comments are discarded. Never publishes a review, contacts a marketplace or changes ranking.
    """
    try:
        return FeedbackStore().submit(feedback)
    except (FeedbackDisabled, FeedbackStorageError):
        raise_tool_error(
            PermissionDeniedError("Local feedback unavailable; the operator must configure MCP_FEEDBACK_DB.")
        )
    except ValueError:
        raise_tool_error(BadRequestError("Invalid feedback: supply only supported facts and opaque IDs."))


# END_BLOCK_SUBMISSION


# START_BLOCK_OFFLINE_REPLAY
def _pack_ref(product: str, offer: MarketOffer, case: RegressionCase) -> str | None:
    """A different fixed size is counterevidence, even if no variant ID was exposed."""
    terms = offer.sale_terms
    sizes: list[tuple[float | None, str | None]] = [(terms.weight_g, "g"), (terms.volume_ml, "ml")]
    # A prediction under test is not independent evidence of subject identity.
    if "package_quantity" not in case.expected:
        sizes.append((offer.package_quantity, offer.unit_price_unit))
    refs = {FeedbackReferences.pack_reference(product, amount, unit) for amount, unit in sizes if amount is not None}
    if len(refs) > 1:
        raise ValueError("conflicting fixed package measurements")
    return next(iter(refs), None)


def replay_offer(case: RegressionCase, offer: MarketOffer) -> ReplayRow:
    """Score what the offer actually says, not an inferred match or an invented price."""
    case = RegressionCase.model_validate(case)
    fields = set(case.expected)
    if offer.source != case.source or not fields <= {
        "price_rub",
        "price_native",
        "price_kind",
        "unit_price_rub",
        "package_quantity",
        "in_stock",
    }:
        raise ValueError("offer cannot supply the approved case facts")
    product = FeedbackReferences.product_reference(offer.source, offer.product_id) if offer.product_id else None
    if offer.variant_id and not product:
        raise ValueError("a variant needs a product ID")
    return ReplayRow(
        **case.model_dump(),
        actual=offer.model_dump(include=fields),
        binding=case.binding,
        product_ref=product,
        pack_ref=_pack_ref(product, offer, case) if product else None,
        variant_ref=FeedbackReferences.variant_reference(product, offer.variant_id)
        if product and offer.variant_id
        else None,
        store_ref=FeedbackReferences.store_reference(offer.source, offer.store_key) if offer.store_key else None,
    )


# END_BLOCK_OFFLINE_REPLAY
