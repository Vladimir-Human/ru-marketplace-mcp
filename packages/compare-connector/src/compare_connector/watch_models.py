"""Types shared by the one-shot watchlist tool, CLI and comparison adapters.

START_MODULE_CONTRACT
PURPOSE: Validate all controls before storage or marketplace access. Exclude manual quotes and credentials.
SCOPE: Request, response and same-search promotion evidence only; no I/O.
DEPENDS: compare_connector.basket_lines, checkout_context, deal_models, freshness; mcp_core.grocery_watch,
         grocery_location, sources; Pydantic.
LINKS: M-WATCH-MODELS; M-WATCH-SCAN; R-GROCERY-WATCH.identity; R-GROCERY-WATCH.coverage; R-TOOL-SCHEMA.
END_MODULE_CONTRACT
START_MODULE_MAP
  WatchScanRequest, WatchScanOptions: One saved watch or the next bounded page; strict evidence filters.
  WatchPromotion: Internal same-search proof, not a price input to MCP or the CLI.
  WatchCheck, WatchScanResponse: New events separate from incomplete, failed and paused checks.
END_MODULE_MAP
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Self

from mcp_core.grocery_location import normalize_location
from mcp_core.grocery_watch import Promotion, SourcePause, TriggerPolicy, Unit, WatchEvent
from mcp_core.sources import CATEGORY_PRESETS
from pydantic import BaseModel, ConfigDict, Field, model_validator

from compare_connector.basket_lines import Attribute, BasketLine, Label
from compare_connector.checkout_context import CheckoutRequest, parse_checkout
from compare_connector.deal_models import DealProfile
from compare_connector.freshness import FreshnessPolicy

# START_BLOCK_REQUEST
WatchId = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
NativeKey = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,199}$")]
EdaHandle = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,119}/[a-zA-Z0-9][a-zA-Z0-9_-]{4,80}$")]
Confirmation = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class WatchScanOptions(TriggerPolicy):
    """Optional filter overlay for this invocation. It does not rewrite the saved watch."""

    model_config = ConfigDict(str_strip_whitespace=True)

    after_watch_id: WatchId | None = None
    product_id: NativeKey | EdaHandle | None = None
    variant_id: NativeKey | None = None
    store_key: NativeKey | None = None
    region: NativeKey | None = None
    location: str | dict[str, Any] | None = Field(default=None, repr=False)
    freshness: FreshnessPolicy | None = None
    checkout: CheckoutRequest | None = Field(default=None, repr=False)
    brand: Label | None = None
    category: Label | None = None
    required_attributes: dict[Attribute, Label] = Field(default_factory=dict)
    package_size: Label | None = None
    unit: Unit | None = None
    confirmed_pauses: dict[str, Confirmation] = Field(default_factory=dict, max_length=20)

    def line(self, query: str) -> BasketLine:
        return BasketLine(
            query=query,
            quantity=1,
            unit="package",
            allow_substitutes=False,
            required_attributes=self.required_attributes,
            preferred_package_size=self.package_size,
            preferred_brands=[self.brand] if self.brand else [],
        )

    @model_validator(mode="after")
    def _check_filters(self) -> Self:
        # Reuse the existing pack, fat and egg-grade validators even for an empty database.
        self.line("validation")
        if not set(self.confirmed_pauses).issubset(CATEGORY_PRESETS["grocery"]):
            raise ValueError("unknown pause source")
        if self.location is not None:
            normalize_location(self.location)
        if self.checkout is not None:
            if self.loyalty_cards or self.subscriptions or self.first_order_sources:
                raise ValueError("use one eligibility profile")
            parse_checkout(self.checkout, basket=False)
            if self.checkout.profile is not None:
                DealProfile.model_validate(self.checkout.profile.model_dump())
        return self

    def comparison_options(self) -> dict[str, Any]:
        """Never pass watch filters or the local database path to the comparison tool."""
        return self.model_dump(
            mode="json", include={"freshness", "location", "checkout"}, exclude_unset=True, exclude_none=True
        )

    @property
    def policy(self) -> FreshnessPolicy:
        # Public comparisons may show old quotes. A watch may only TIGHTEN its age ceiling.
        requested = self.freshness or FreshnessPolicy()
        return requested.model_copy(update={"max_age_s": min(300, requested.max_age_s), "require_fresh": True})


class WatchScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    watch_id: WatchId | None = None
    options: WatchScanOptions = Field(default_factory=WatchScanOptions)

    @model_validator(mode="after")
    def _one_or_page(self) -> Self:
        if self.watch_id is not None and self.options.after_watch_id is not None:
            raise ValueError("choose a watch or a cursor, not both")
        return self


# END_BLOCK_REQUEST
# START_BLOCK_RESULTS
class _ListingProof(BaseModel):
    """Evidence must concern this exact listing in this invocation, not an earlier search."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    source: str
    store_key: str
    product_id: str
    variant_id: str
    observed_at: str
    fresh: bool


class NoPromotion(_ListingProof):
    """The source positively reported a regular period. Missing data is not this verdict."""


class WatchPromotion(Promotion, _ListingProof):
    """Confirmed conditions and price of one current campaign."""


class WatchCheck(BaseModel):
    watch_id: int
    status: Literal["checked", "inconclusive", "skipped", "error"]
    matched: int = 0
    last_evaluated_at: datetime | None = None
    last_triggered_at: datetime | None = None
    unscoped_history_count: int = 0
    source_errors: dict[str, str] = Field(default_factory=dict)
    paused_sources: dict[str, SourcePause] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class WatchScanResponse(BaseModel):
    enabled: bool
    complete: bool = False
    events: list[WatchEvent] = Field(default_factory=list)
    checks: list[WatchCheck] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    next_after_watch_id: int | None = None


# END_BLOCK_RESULTS
