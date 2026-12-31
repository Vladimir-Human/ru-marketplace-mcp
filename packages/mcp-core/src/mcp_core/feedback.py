"""Opt-in, local-only defect queue. No connector, model, network or production writes.

The intake, persisted record and regression input are deliberately different schemas.
Users may supply opaque IDs, never a database path or a review decision. A reviewer
can check a trace or offer by recomputing FeedbackInput.references locally. The
digests are linkable pseudonyms, not proof of identity or an anonymity guarantee.
The reserved pack-<size>-<unit> form is a package label, never an inferred SKU.
"""
# START_MODULE_CONTRACT
# PURPOSE: R-FEEDBACK: retain only structured facts, require human review and judge pinned offline replays.
# SCOPE: Local SQLite on explicit opt-in; bounded reads of operator-provided evidence. No automatic ingestion or tuning.
# DEPENDS: mcp_core.sources,redact,kit; pydantic; stdlib contextlib,datetime,hashlib,json,os,pathlib,re,sqlite3,uuid.
# LINKS: M-FEEDBACK; M-SOURCES; M-REDACT; R-FEEDBACK; R-FIXTURES; R-NO-FABRICATION; R-READ-ONLY.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# FeedbackInput / FeedbackReferences / FeedbackReceipt: Closed intake, derived links and minimal acknowledgement.
# FeedbackRecord / FeedbackReview: Storage allowlist and one terminal human decision per report.
# RegressionCase / ReplayRow: Pinned v1 expectations and independently observed offline results.
# read_feedback_json / _verify_fixture: Bounded local input, duplicate-key refusal and provenance validation.
# feedback_enabled / FeedbackStore: Explicit opt-in, transactional queue, retention and approved promotion.
# assess_replays: Pair identical cases and labels, score old and new runs, fail on any outstanding regression.
# END_MODULE_MAP

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal, Self, get_args
from uuid import uuid4

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, WithJsonSchema, field_validator, model_validator

from mcp_core.redact import redact_error_text
from mcp_core.sources import BY_NAME

__all__ = [
    "FeedbackDisabled",
    "FeedbackInput",
    "FeedbackReceipt",
    "FeedbackRecord",
    "FeedbackReferences",
    "FeedbackReview",
    "FeedbackStorageError",
    "FeedbackStore",
    "QualityReport",
    "RegressionCase",
    "ReplayRow",
    "assess_replays",
    "feedback_enabled",
    "read_feedback_json",
]


# START_BLOCK_INTAKE
class _Strict(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


def _marketplace(value: str) -> str:
    if value not in BY_NAME or BY_NAME[value].kind != "marketplace":
        raise ValueError("use the canonical marketplace source")
    return value


def _digest(*parts: object) -> str:
    # Unambiguous framing, including absent IDs and the namespace of each link.
    return hashlib.sha256(json.dumps(parts, sort_keys=True, allow_nan=False).encode()).hexdigest()


Category = Literal[
    "wrong_product_match",
    "wrong_variant_or_package",
    "incorrect_price",
    "stale_price",
    "incorrect_availability",
    "wrong_store_or_region",
    "incorrect_promotion",
    "bad_substitution",
    "incorrect_basket_total",
    "poor_product_recommendation",
    "other",
]
Operation = Literal[
    "search",
    "card",
    "compare_prices",
    "compare_basket",
    "compare_verify_offer",
    "compare_from_url",
    "substitution",
    "recommendation",
    "other",
]
Reason = Literal[
    "card_mismatch",
    "listing_mismatch",
    "wrong_quantity",
    "different_item",
    "unavailable",
    "outdated",
    "different_location",
    "conditional_price",
    "calculation",
    "other",
]
_Source = Annotated[str, Field(min_length=1, max_length=60), AfterValidator(_marketplace)]
_Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*(/[A-Za-z0-9][A-Za-z0-9_.:-]*)?$", max_length=200)]
_Pin = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_FeedbackId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]

# Closed keys and scalar values only. In particular a missing key and an explicitly
# unknown value are different, and True cannot stand for one rouble (or 1 for True).
_FLAGS = (
    "product_match",
    "variant_match",
    "package_match",
    "in_stock",
    "store_match",
    "region_match",
    "promotion_applied",
    "substitution_ok",
    "recommendation_ok",
    "parser_ok",
    "price_verified",
    "fresh",
)
_AMOUNTS = (
    "price_rub",
    "price_native",
    "card_price_rub",
    "unit_price_rub",
    "package_quantity",
    "weight_g",
    "volume_ml",
    "basket_total_rub",
    "split_basket_total_rub",
    "best_single_store_total_rub",
)
_PriceKind = Literal["regular", "card", "loyalty_card", "wallet", "subscription", "bulk", "conditional"]
_Scalar = float | bool | _PriceKind | None


def _facts(values: dict[str, _Scalar]) -> dict[str, _Scalar]:
    for key, value in values.items():
        if key not in _AMOUNTS and key not in _FLAGS and key != "price_kind":
            raise ValueError("unknown fact")
        if value is None:
            continue
        if key == "price_kind":
            if not isinstance(value, str):
                raise ValueError("expected a price role or null")
        elif key in _AMOUNTS:
            if not isinstance(value, float) or not 0 < value <= 1e12:
                raise ValueError("amounts must be positive and finite or null")
        elif not isinstance(value, bool):
            raise ValueError("flags must be boolean or null")
    return values


# Dictionary validators alone would advertise arbitrary metadata to an MCP client.
Facts = Annotated[
    dict[str, _Scalar],
    AfterValidator(_facts),
    WithJsonSchema(
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                **{name: {"type": ["boolean", "null"]} for name in _FLAGS},
                **{name: {"type": ["number", "null"], "exclusiveMinimum": 0, "maximum": 1e12} for name in _AMOUNTS},
                "price_kind": {"enum": [*get_args(_PriceKind), None]},
            },
        }
    ),
]


class _Subject(_Strict):
    """The source scopes shops and products; the product scopes its variants."""

    product_ref: _Pin | None = None
    variant_ref: _Pin | None = None
    store_ref: _Pin | None = None
    pack_ref: _Pin | None = None

    @model_validator(mode="after")
    def _variant_scope(self) -> Self:
        if (self.variant_ref or self.pack_ref) and not self.product_ref:
            raise ValueError("a variant or pack reference requires its product")
        return self

    @property
    def identity(self) -> tuple[str | None, ...]:
        return self.product_ref, self.variant_ref, self.store_ref, self.pack_ref


class FeedbackReferences(_Subject):
    product_ref: _Pin | None = Field(...)
    variant_ref: _Pin | None = Field(...)
    trace_ref: _Pin | None
    offer_ref: _Pin | None
    package_label: bool = False

    @staticmethod
    def product_reference(source: str, product_id: str) -> str:
        """Let an offline replay identify the subject without retaining its native ID."""
        return _digest("product", source, product_id)

    @staticmethod
    def variant_reference(product_ref: str, variant_id: str) -> str:
        return _digest("variant", product_ref, variant_id)

    @staticmethod
    def store_reference(source: str, store_key: str) -> str:
        return _digest("store", source, store_key)

    @staticmethod
    def pack_reference(product_ref: str, amount: float, unit: str | None) -> str:
        """Compare exact physical quantities only. Never turn a measured size into an opaque SKU."""
        if unit not in ("g", "kg", "ml", "l", "pcs") or isinstance(amount, bool) or not 0 < amount < 1_000_000:
            raise ValueError("unsupported pack measurement")
        base = {"kg": "g", "l": "ml"}.get(unit, unit)
        factor = 1 if base == unit else 1000
        count = round(amount * factor)
        if count / factor != amount:
            raise ValueError("package requires an exact base measure")
        return _digest("measure", product_ref, count, base)

    @model_validator(mode="after")
    def _linked(self) -> Self:
        if self.package_label and not self.variant_ref:
            raise ValueError("a package label requires a variant reference")
        if not (self.trace_ref or self.offer_ref):
            raise ValueError("a trace or offer reference is required")
        return self


class _ReportFields(_Strict):
    source: _Source = Field(description="Canonical marketplace name, for example magnit or wildberries.")
    operation: Operation = Field(description="Operation that produced the disputed result.")
    category: Category = Field(description="What went wrong with this result.")
    reason: Reason | None = Field(default=None, description="Optional structured reason for disagreement.")
    observed: Facts = Field(
        default_factory=dict, description="Disputed output facts only; use null for an explicit unknown."
    )


class FeedbackInput(_ReportFields):
    """One structured disagreement. Supply a trace, an offer or a product ID."""

    trace_id: _Id | None = Field(
        default=None, exclude=True, repr=False, description="Trace ID when available, never its contents."
    )
    offer_id: _Id | None = Field(
        default=None, exclude=True, repr=False, description="Opaque offer or line ID, not a URL."
    )
    product_id: _Id | None = Field(
        default=None, exclude=True, repr=False, description="Native product ID when applicable."
    )
    variant_id: _Id | None = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Sellable SKU within product_id, or pack-<integer>-<unit> for an exact g, kg, ml, l or pcs package.",
    )
    store_key: _Id | None = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Opaque native store key on the actual offer, not a requested destination or an address.",
    )
    comment: str | None = Field(
        default=None,
        max_length=1000,
        exclude=True,
        repr=False,
        description="Optional text is discarded, not saved or returned. Do not include personal data.",
    )

    @field_validator("comment")
    @classmethod
    def _discard(cls, value: str | None) -> None:
        return None

    @model_validator(mode="after")
    def _linked(self) -> Self:
        if self.variant_id and not self.product_id:
            raise ValueError("variant_id requires product_id")
        if not (self.trace_id or self.offer_id or self.product_id):
            raise ValueError("supply trace_id, offer_id or product_id")
        return self

    @property
    def references(self) -> FeedbackReferences:
        product = FeedbackReferences.product_reference(self.source, self.product_id) if self.product_id else None
        variant = (
            FeedbackReferences.variant_reference(product, self.variant_id) if product and self.variant_id else None
        )
        store = FeedbackReferences.store_reference(self.source, self.store_key) if self.store_key else None
        offer = _digest("offer", self.source, self.offer_id, product, variant) if self.offer_id or product else None
        return FeedbackReferences(
            trace_ref=_digest("trace", self.trace_id) if self.trace_id else None,
            product_ref=product,
            variant_ref=variant,
            package_label=bool(self.variant_id and self.variant_id.startswith("pack-")),
            store_ref=store,
            offer_ref=_digest("store-offer", store, offer) if store and offer else offer,
        )


class FeedbackReceipt(_Strict):
    feedback_id: _FeedbackId = Field(description="Opaque ID for local follow-up or deletion.")
    status: Literal["pending"] = Field(default="pending", description="No defect has been established by submission.")
    comment_stored: Literal[False] = Field(default=False, description="Free text is never retained.")


# END_BLOCK_INTAKE


# START_BLOCK_REVIEW
class FeedbackReview(_Strict):
    """Operator decision. The original category and observations remain intact."""

    decision: Literal["confirmed", "dismissed"]
    severity: Literal["low", "medium", "high", "critical"] | None = None
    category: Category | None = None
    component: (
        Literal["parser", "adapter", "matching", "pricing", "availability", "basket", "ranking", "region", "other"]
        | None
    ) = None
    observed: Facts = Field(default_factory=dict)
    expected: Facts = Field(default_factory=dict)

    @model_validator(mode="after")
    def _classified(self) -> Self:
        if self.decision == "confirmed":
            if not (self.category and self.severity and self.component and self.expected):
                raise ValueError("classify the defect and enter independently verified expectations")
        elif self.category or self.severity or self.component or self.observed or self.expected:
            raise ValueError("a dismissed signal is not a classified defect")
        return self


class _ReplayBinding(_Strict):
    """Persist where evidence came from, not only the merged values.

    A runner assertion must recur in both runs. Only an independently pinned
    field can supply an omitted value, and neither may contradict the report.
    """

    case_id_ref: _Pin
    runner: _Subject
    pinned: _Subject

    def check_report(self, refs: FeedbackReferences) -> None:
        for claimed, replayed, pinned in zip(refs.identity, self.runner.identity, self.pinned.identity, strict=True):
            if replayed and pinned and replayed != pinned:
                raise ValueError("runner contradicts the reviewed item")
            if claimed and claimed != (replayed or pinned):
                raise ValueError("missing or conflicting product, variant or store evidence")
        if refs.package_label and refs.variant_ref != self.pinned.variant_ref:
            raise ValueError("package label requires matching reviewed evidence")

    def check_run(self, subject: _Subject) -> None:
        for actual, required, pinned in zip(subject.identity, self.runner.identity, self.pinned.identity, strict=True):
            if actual != required and (required is not None or actual != pinned):
                raise ValueError("replay changed or omitted the approved subject")


class FeedbackRecord(_ReportFields):
    """The complete storage and local-export allowlist, never the raw input model."""

    feedback_id: _FeedbackId
    created_at_utc: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{6}Z$")
    references: FeedbackReferences
    status: Literal["pending", "confirmed", "dismissed"] = "pending"
    review: FeedbackReview | None = None
    case_ref: _Pin | None = None
    binding: _ReplayBinding | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        datetime.fromisoformat(self.created_at_utc)
        if self.status != (self.review.decision if self.review else "pending"):
            raise ValueError("inconsistent decision")
        if self.case_ref and self.status != "confirmed":
            raise ValueError("only confirmed defects can have a case")
        if self.binding:
            if not self.case_ref:
                raise ValueError("subject binding without an approved case")
            self.binding.check_report(self.references)
        if self.review and self.status == "confirmed":
            for key, value in self.review.observed.items():
                if key in self.observed and value != self.observed[key]:
                    raise ValueError("a decision cannot overwrite reported facts")
            if self.disputed() == self.review.expected:
                raise ValueError("no difference between observed and expected facts")
        return self

    def disputed(self) -> Facts:
        """Bind every human expectation to a recorded observation, including nulls."""
        if not self.review or self.review.decision != "confirmed":
            raise ValueError("a confirmed defect is required")
        evidence = self.observed | self.review.observed
        if not self.review.expected.keys() <= evidence.keys():
            raise ValueError("supply the original observation for each expectation")
        return {key: evidence[key] for key in self.review.expected}


# END_BLOCK_REVIEW


# START_BLOCK_CASES
def _safe_label(value: str) -> str:
    if redact_error_text(value) != value:
        raise ValueError("unsafe benchmark label")
    return value


_CaseId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{2,63}$"), AfterValidator(_safe_label)]


class RegressionCase(_Strict):
    """Public v1 offline case projection, not a user report or a captured response.

    category groups benchmark cases (e.g. dairy); FeedbackReview.category classifies
    the defect. No trace, native ID, file name, free text or source payload crosses over.
    """

    version: int = Field(ge=1, le=1)
    case_id: _CaseId
    source: _Source
    category: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,31}$")
    fixture_sha256: _Pin
    expected: Facts = Field(min_length=1)
    # Local approval metadata never enters the public v1 benchmark observation.
    binding: _ReplayBinding | None = Field(default=None, exclude=True, repr=False)

    _label = field_validator("category")(_safe_label)

    @property
    def reference(self) -> str:
        return _digest(
            "case", self.version, self.case_id, self.source, self.category, self.fixture_sha256, self.expected
        )


class ReplayRow(RegressionCase, _Subject):
    """One comparable offline output. Never consume a self-reported pass flag or score."""

    actual: Facts
    errors: list[Annotated[str, Field(max_length=1000)]] = Field(default_factory=list, max_length=100, repr=False)

    @field_validator("errors")
    @classmethod
    def _drop_diagnostics(cls, errors: list[str]) -> list[str]:
        return ["replay_error"] if errors else []

    @model_validator(mode="after")
    def _coverage(self) -> Self:
        if self.actual.keys() != self.expected.keys():
            raise ValueError("actual must explicitly cover exactly the labelled facts")
        if self.binding:
            self.binding.check_run(self)
        return self

    @property
    def passed(self) -> bool:
        return not self.errors and self.actual == self.expected

    @property
    def case(self) -> RegressionCase:
        return RegressionCase.model_validate(self.model_dump(include=set(RegressionCase.model_fields)))

    def benchmark_input(self) -> dict[str, object]:
        """Reviewed extra observation for #402; no queue links or diagnostics."""
        row = ReplayRow.model_validate(self)
        if row.errors:
            raise ValueError("cannot publish an unsuccessful execution as measured facts")
        return {**row.case.model_dump(), "actual": dict(row.actual)}


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("ambiguous JSON object")
    return data


def _local_path(value: str | Path) -> Path:
    raw = str(value)
    if not raw.strip() or "\0" in raw or raw.replace("\\", "/").startswith("//") or "://" in raw:
        raise ValueError("a local file path is required")
    return Path(raw).absolute()


def _read_bytes(path: Path, limit: int) -> bytes:
    if type(limit) is not int or not 1 <= limit <= 8 * 1024 * 1024:
        raise ValueError("invalid file size bound")
    local = _local_path(path)
    try:
        if local.is_symlink() or not local.is_file():
            raise ValueError("expected a local regular file")
        with local.open("rb") as stream:
            data = stream.read(limit + 1)
    except OSError:
        raise ValueError("unreadable local input") from None
    if not data or len(data) > limit:
        raise ValueError("empty or oversized local input")
    return data


def read_feedback_json(path: Path, *, max_bytes: int = 65536) -> object:
    """Bound operator inputs before parsing and never reflect path, content or duplicate keys."""
    raw = _read_bytes(path, max_bytes)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("invalid local JSON") from None


_PACK_UNITS = {
    "г": "g",
    "гр": "g",
    "g": "g",
    "кг": "kg",
    "kg": "kg",
    "мл": "ml",
    "ml": "ml",
    "л": "l",
    "l": "l",
    "шт": "pcs",
    "pcs": "pcs",
}
_PACK_END = re.compile(r"(?<!\S)([1-9][0-9]{0,5})\s*(г|гр|g|кг|kg|мл|ml|л|l|шт|pcs)\.?$")
_PERCENT = re.compile(r"(?<!\S)[0-9]{1,3}(?:[.,][0-9]{1,3})?(?:[-–—][0-9]{1,3}(?:[.,][0-9]{1,3})?)?%(?=\s|$)")
_UNCERTAIN = re.compile(
    r"\b(?:от|до|не|по|более|менее|около|примерно|набор|весов[а-яё]*|развес[а-яё]*|мин|макс|х|x|отдельно|about|approx|from|to|up|pack|set)\b"
)


def _reviewed_pack(item: dict[str, object]) -> str:
    """A canonical label, not a SKU. No unit conversions or guesses from an arbitrary page.

    Accept one exact integer measure in the reviewed product fields or at the
    end of its reviewed title. A separate percentage (including a fat range)
    is not a pack. Other numbers, arithmetic, ranges or qualifiers abstain.
    """
    labels = set()
    for key, unit in (("weight_g", "g"), ("volume_ml", "ml"), ("package_quantity", item.get("unit_price_unit"))):
        size = item.get(key)
        if size is None:
            continue
        if (
            not isinstance(size, (float, int))
            or isinstance(size, bool)
            or not 0 < size < 1_000_000
            or int(size) != size
        ):
            raise ValueError("ambiguous reviewed size")
        if not isinstance(unit, str) or unit not in _PACK_UNITS:
            raise ValueError("missing or unsupported reviewed package unit")
        labels.add(f"pack-{int(size)}-{_PACK_UNITS[unit]}")
    title = item.get("title")
    if title is not None:
        if not isinstance(title, str) or len(title) > 1000:
            raise ValueError("invalid reviewed title")
        text = _PERCENT.sub(" ", title.lower()).strip()
        if measure := _PACK_END.search(text):
            labels.add(f"pack-{measure[1]}-{_PACK_UNITS[measure[2]]}")
            text = text[: measure.start()].strip()
        if _UNCERTAIN.search(text) or any(not word.isalpha() for word in text.split()):
            raise ValueError("not a single fixed package")
    if len(labels) != 1:
        raise ValueError("missing or conflicting package evidence")
    return labels.pop()


def _reviewed_item(source: str, product_ref: str, truth: object) -> dict[str, object] | None:
    """Do not pool identifiers or prices across sibling offers or ambiguous duplicate rows."""
    item = None
    pending = [truth]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        if not isinstance(node, dict):
            continue
        pending.extend(node.values())
        native = node.get("product_id")
        if type(native) in (int, str) and FeedbackReferences.product_reference(source, str(native)) == product_ref:
            if item is not None:
                raise ValueError("multiple reviewed offers for this product")
            item = node
    return item


def _reviewed_subject(replay: ReplayRow, refs: FeedbackReferences, ground_truth: object) -> _Subject:
    product = refs.product_ref or replay.product_ref
    if not product:
        return _Subject()
    item = _reviewed_item(replay.source, product, ground_truth)
    if item is None:
        return _Subject()
    for name, expected in replay.expected.items():
        if name not in item:
            continue
        native_value = item[name]
        # The grocery adapters name a native loyalty-card quote "card".
        # Compare this alias only at the provenance boundary, never when grading outputs.
        if name == "price_kind" and native_value == "loyalty_card" and expected == "card":
            continue
        if native_value != expected or isinstance(native_value, bool) != isinstance(expected, bool):
            raise ValueError("case contradicts the pinned product facts")
    variant, shop = item.get("variant_id"), item.get("store_key")
    if any(value is not None and type(value) not in (int, str) for value in (variant, shop)):
        raise ValueError("invalid reviewed offer identity")
    pack_ref = None
    if refs.package_label:
        label = _reviewed_pack(item)
        if variant not in (None, "", label):
            raise ValueError("package label cannot substitute for another SKU")
        variant = label
        _, amount, unit = label.split("-")
        pack_ref = FeedbackReferences.pack_reference(product, int(amount), unit)
    return _Subject(
        product_ref=product,
        pack_ref=pack_ref,
        variant_ref=FeedbackReferences.variant_reference(product, str(variant)) if variant not in (None, "") else None,
        store_ref=FeedbackReferences.store_reference(replay.source, str(shop)) if shop not in (None, "") else None,
    )


def _verify_fixture(replay: ReplayRow, fixture: Path, refs: FeedbackReferences) -> _ReplayBinding:
    from mcp_core.kit import url_on_hosts

    # Only reference an existing pinned connector capture. No fixture is copied
    # or created here; publishing captures still requires the repository scrub gate.
    marketplace = BY_NAME[replay.source]
    expected_dir = (marketplace.package, "tests", "fixtures")
    if fixture.parent.parts[-3:] != expected_dir or fixture.suffix not in {".json", ".html"}:
        raise ValueError("not a fixture for this marketplace")
    provenance = read_feedback_json(fixture.with_suffix(".provenance.json"), max_bytes=1_048_576)
    if not isinstance(provenance, dict) or provenance.get("sha256") != replay.fixture_sha256:
        raise ValueError("missing or inconsistent provenance pin")
    method, captured_at, origin = provenance.get("method"), provenance.get("captured_at"), provenance.get("url")
    if not isinstance(method, str) or not method.strip() or not isinstance(captured_at, str):
        raise ValueError("missing capture details")
    if not isinstance(origin, str) or not url_on_hosts(origin, marketplace.hosts):
        raise ValueError("capture does not name this marketplace")
    try:
        datetime.fromisoformat(captured_at)
    except ValueError:
        raise ValueError("invalid capture date") from None
    raw = _read_bytes(fixture, 8 * 1024 * 1024)
    # Match the raw, LF and CRLF variants accepted by scripts/check_provenance.py.
    lf = raw.replace(b"\r\n", b"\n")
    if not any(
        hashlib.sha256(blob).hexdigest() == replay.fixture_sha256 for blob in (raw, lf, lf.replace(b"\n", b"\r\n"))
    ):
        raise ValueError("capture no longer matches its provenance pin")
    binding = _ReplayBinding(
        case_id_ref=_digest("case-id", replay.case_id),
        runner=_Subject(
            product_ref=replay.product_ref,
            variant_ref=replay.variant_ref,
            store_ref=replay.store_ref,
            pack_ref=replay.pack_ref,
        ),
        pinned=_reviewed_subject(replay, refs, provenance.get("ground_truth")),
    )
    binding.check_report(refs)
    return binding


# END_BLOCK_CASES


# START_BLOCK_LOCAL_QUEUE
_MAX_QUEUE_ROWS = 1000


class FeedbackDisabled(ValueError):
    """No explicit local database was configured."""


class FeedbackStorageError(RuntimeError):
    """Storage errors intentionally omit paths, SQL and unvalidated row contents."""


def _database_path(explicit: Path | str | None) -> Path:
    value = explicit if explicit is not None else os.environ.get("MCP_FEEDBACK_DB", "").strip()
    if not value or not Path(value).is_absolute():
        raise FeedbackDisabled("set MCP_FEEDBACK_DB to a dedicated absolute local file path")
    return _local_path(value)


def feedback_enabled() -> bool:
    """Registration predicate only. Do not touch the filesystem or cache consent at import."""
    try:
        _database_path(None)
    except ValueError:
        return False
    return True


def _utc(days_ago: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _require_id(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ValueError("invalid feedback ID")


def _payload(row: FeedbackRecord) -> str:
    return row.model_dump_json(exclude={"feedback_id", "created_at_utc"})


def _restore(feedback_id: str, created_at_utc: str, payload: str) -> FeedbackRecord:
    # A damaged or foreign row must never become an unfiltered export.
    try:
        fields = json.loads(payload, object_pairs_hook=_unique_fields)
        return FeedbackRecord(feedback_id=feedback_id, created_at_utc=created_at_utc, **fields)
    except (TypeError, ValueError, RecursionError):
        raise FeedbackStorageError("invalid local feedback record") from None


def _identify_queue(db: sqlite3.Connection, create: bool) -> None:
    # SQLite application ID MFB1. A coincidentally named table is not ours to
    # prune. Initialize only an empty, unclaimed file inside the write lock.
    marker = db.execute("PRAGMA application_id").fetchone()
    if marker == (0x4D464231,):
        return
    if not create or marker != (0,) or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        raise FeedbackStorageError("feedback requires its own database")
    db.execute("PRAGMA application_id = 0x4D464231")
    db.execute(
        "CREATE TABLE feedback (feedback_id TEXT PRIMARY KEY, created_at_utc TEXT NOT NULL, payload TEXT NOT NULL)"
    )


class FeedbackStore:
    """A dedicated operator-owned local queue. Only a submission may create it.

    Reads hide expired rows. Submit or explicitly prune to physically remove
    expired or excess rows. There is deliberately no background collector.
    """

    def __init__(
        self, db_path: Path | str | None = None, *, max_age_days: int = 30, max_rows: int = _MAX_QUEUE_ROWS
    ) -> None:
        if type(max_age_days) is not int or not 1 <= max_age_days <= 365:
            raise ValueError("max_age_days must be between 1 and 365")
        if type(max_rows) is not int or not 1 <= max_rows <= _MAX_QUEUE_ROWS:
            raise ValueError("max_rows must be between 1 and 1000")
        self._path = _database_path(db_path)
        self._days = max_age_days
        self._rows = max_rows

    @contextmanager
    def _open(self, *, write: bool = False, create: bool = False) -> Iterator[sqlite3.Connection | None]:
        path = self._path
        try:
            if create:
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                try:
                    path.touch(mode=0o600, exist_ok=False)
                except FileExistsError:
                    pass
            if path.is_symlink():
                raise FeedbackStorageError("feedback requires a dedicated regular file")
            if not path.exists():
                yield None
                return
            if not path.is_file():
                raise FeedbackStorageError("feedback requires a dedicated regular file")
            uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
            # Own the explicit BEGIN IMMEDIATE through SQL, independent of the
            # driver's implicit transaction mode. No check-then-write race in review.
            with closing(sqlite3.connect(uri, uri=True, timeout=3, autocommit=True)) as db:
                db.execute("PRAGMA trusted_schema = OFF")
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
                if write:
                    db.execute("PRAGMA secure_delete = ON")
                    db.execute("BEGIN IMMEDIATE")
                try:
                    _identify_queue(db, create)
                    yield db
                    if write:
                        db.execute("COMMIT")
                finally:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
        except (OSError, sqlite3.Error, UnicodeError):
            raise FeedbackStorageError("local feedback database is unavailable") from None

    def _trim(self, db: sqlite3.Connection) -> int:
        return db.execute(
            "DELETE FROM feedback WHERE created_at_utc < ? OR rowid IN "
            "(SELECT rowid FROM feedback ORDER BY created_at_utc DESC, rowid DESC LIMIT -1 OFFSET ?)",
            (_utc(self._days), self._rows),
        ).rowcount

    def prune(self) -> int:
        """Apply the configured retention bounds without opening a missing file."""
        with self._open(write=True) as db:
            return self._trim(db) if db else 0

    def submit(self, feedback: FeedbackInput) -> FeedbackReceipt:
        """Revalidate even pre-built models; only the storage allowlist reaches SQLite."""
        signal = FeedbackInput.model_validate(feedback)
        row = FeedbackRecord(
            feedback_id=uuid4().hex,
            created_at_utc=_utc(),
            references=signal.references,
            source=signal.source,
            category=signal.category,
            operation=signal.operation,
            reason=signal.reason,
            observed=signal.observed,
        )
        with self._open(write=True, create=True) as db:
            if db is None:
                raise FeedbackStorageError("could not create local feedback queue")
            db.execute(
                "INSERT INTO feedback (feedback_id, created_at_utc, payload) VALUES (?, ?, ?)",
                (row.feedback_id, row.created_at_utc, _payload(row)),
            )
            self._trim(db)
        return FeedbackReceipt(feedback_id=row.feedback_id)

    def _active(self, db: sqlite3.Connection, *, limit: int) -> Iterator[FeedbackRecord]:
        rows = db.execute(
            "SELECT feedback_id, created_at_utc, payload FROM feedback WHERE created_at_utc >= ? "
            "ORDER BY created_at_utc DESC, rowid DESC LIMIT ?",
            (_utc(self._days), limit),
        )
        return (_restore(*row) for row in rows)

    def export(self) -> list[FeedbackRecord]:
        """Return active records newest first, validated afresh, without creating a database."""
        with self._open() as db:
            return list(self._active(db, limit=self._rows)) if db else []

    def delete(self, feedback_id: str, *, confirm: bool = False) -> bool:
        _require_id(feedback_id)
        if confirm is not True:
            raise ValueError("deletion requires explicit confirmation")
        with self._open(write=True) as db:
            return (
                db is not None
                and db.execute("DELETE FROM feedback WHERE feedback_id = ?", (feedback_id,)).rowcount == 1
            )

    @contextmanager
    def _locked_record(self, feedback_id: str) -> Iterator[tuple[sqlite3.Connection, FeedbackRecord]]:
        _require_id(feedback_id)
        with self._open(write=True) as db:
            if db:
                row = db.execute(
                    "SELECT feedback_id, created_at_utc, payload FROM feedback WHERE feedback_id = ? AND created_at_utc >= ?",
                    (feedback_id, _utc(self._days)),
                ).fetchone()
                if row:
                    yield db, _restore(*row)
                    return
            raise ValueError("no active feedback found")

    def review(self, feedback_id: str, decision: FeedbackReview) -> FeedbackRecord:
        decision = FeedbackReview.model_validate(decision)
        with self._locked_record(feedback_id) as (db, row):
            if row.review:
                raise ValueError("already reviewed")
            reviewed = FeedbackRecord.model_validate(
                {**row.model_dump(), "review": decision, "status": decision.decision}
            )
            db.execute("UPDATE feedback SET payload = ? WHERE feedback_id = ?", (_payload(reviewed), feedback_id))
            return reviewed

    def promote(self, feedback_id: str, replay: ReplayRow, *, fixture: Path, confirm: bool = False) -> RegressionCase:
        """Return a candidate only. Do not edit fixtures, baselines, code or prompts.

        The supplied offline replay must reproduce every disputed value. A mismatch
        unrelated to the observation, or a run that merely errored, is not evidence.
        """
        if confirm is not True:
            raise ValueError("promotion requires explicit confirmation")
        replay = ReplayRow.model_validate(replay)
        case = replay.case
        with self._locked_record(feedback_id) as (db, row):
            if row.status != "confirmed" or not row.review:
                raise ValueError("only a confirmed defect can be promoted")
            if case.source != row.source or case.expected != row.review.expected:
                raise ValueError("case does not match the human decision")
            if replay.errors or replay.actual != row.disputed():
                raise ValueError("offline replay did not reproduce the disputed result")
            if row.case_ref and row.case_ref != case.reference:
                raise ValueError("cannot replace an approved case")
            binding = _verify_fixture(replay, fixture, row.references)
            # A repeated signal can share a case, not repurpose a case ID for
            # another SKU or shop. Lock the whole active queue, not just the
            # current export window, until the binding has been written.
            for previous in self._active(db, limit=_MAX_QUEUE_ROWS):
                if not previous.case_ref:
                    continue
                if previous.binding and previous.binding.case_id_ref == binding.case_id_ref:
                    if previous.case_ref != case.reference or previous.binding != binding:
                        raise ValueError("case ID already bound to different evidence")
                elif previous.case_ref == case.reference and previous.feedback_id != feedback_id:
                    raise ValueError("conflicting or unverified case binding")
            linked = FeedbackRecord.model_validate({**row.model_dump(), "case_ref": case.reference, "binding": binding})
            db.execute("UPDATE feedback SET payload = ? WHERE feedback_id = ?", (_payload(linked), feedback_id))
            return RegressionCase.model_validate({**case.model_dump(), "binding": binding})


# END_BLOCK_LOCAL_QUEUE


# START_BLOCK_QUALITY_GATE
class Rate(_Strict):
    numerator: int
    denominator: int
    value: float | None


def _rate(numerator: int, denominator: int) -> Rate:
    return Rate(numerator=numerator, denominator=denominator, value=numerator / denominator if denominator else None)


class QualityReport(_Strict):
    """Rates are fractions, not percentages. No coverage gives null, never zero."""

    confirmed_defects: int
    promoted_reports: int
    repeated_reports: int
    recurrence_rate: Rate
    feedback_fixed_rate: Rate
    before: dict[str, Rate]
    after: dict[str, Rate]
    delta: dict[str, float | None]
    fixed: list[_CaseId]
    regressions: list[_CaseId]
    failed: list[_CaseId]
    passed: bool


_MEASURES = {
    "product_matching_accuracy": {"product_match", "variant_match", "package_match"},
    "price_verification_mismatch_rate": {
        "price_rub",
        "price_native",
        "card_price_rub",
        "price_kind",
        "unit_price_rub",
        "price_verified",
    },
    "basket_calculation_accuracy": {"basket_total_rub", "split_basket_total_rub", "best_single_store_total_rub"},
}


def _metrics(rows: Sequence[ReplayRow]) -> dict[str, Rate]:
    result = {"regression_pass_rate": _rate(sum(row.passed for row in rows), len(rows))}
    for name, fields in _MEASURES.items():
        correct = total = 0
        for row in rows:
            # An execution error fails the gate but establishes no domain fact.
            if row.errors:
                continue
            covered = fields.intersection(row.expected)
            if covered:
                total += 1
                if all(row.actual[k] == row.expected[k] for k in covered):
                    correct += 1
        result[name] = _rate(total - correct if name == "price_verification_mismatch_rate" else correct, total)
    return result


def _index(rows: Sequence[ReplayRow]) -> dict[str, ReplayRow]:
    if not 1 <= len(rows) <= 10000:
        raise ValueError("expected 1..10000 replay cases")
    result: dict[str, ReplayRow] = {}
    for item in rows:
        row = ReplayRow.model_validate(item)
        if row.case_id in result:
            raise ValueError("duplicate replay case")
        result[row.case_id] = row
    return result


def assess_replays(
    records: Sequence[FeedbackRecord], before: Sequence[ReplayRow], after: Sequence[ReplayRow]
) -> QualityReport:
    """Compare the same pinned cohort on two builds, including old non-feedback cases.

    A report counts as fixed only when the old build reproduced the disputed
    values and the new one passes. Recurrence is the fraction of measured
    promoted cases reproducing the same defect. An execution error proves neither.
    """
    old, new = _index(before), _index(after)
    if old.keys() != new.keys() or any(
        old[key].reference != new[key].reference or old[key].identity != new[key].identity for key in old
    ):
        raise ValueError("replay cohort, fixture or expectation changed")
    by_ref = {row.reference: row.case_id for row in old.values()}
    confirmed = [row for row in map(FeedbackRecord.model_validate, records) if row.status == "confirmed"]
    if len({row.feedback_id for row in confirmed}) != len(confirmed):
        raise ValueError("duplicate feedback record")
    measured: set[str] = set()
    recurring: set[str] = set()
    bindings: dict[str, _ReplayBinding] = {}
    linked = reproduced = repaired = 0
    for row in confirmed:
        if not row.case_ref:
            continue
        linked += 1
        if row.case_ref not in by_ref:
            raise ValueError("replay omitted an approved feedback case")
        key = by_ref[row.case_ref]
        prior, current = old[key], new[key]
        if not row.review or row.source != prior.source or row.review.expected != prior.expected:
            raise ValueError("replay conflicts with the approved report")
        if not row.binding or row.binding.case_id_ref != _digest("case-id", key):
            raise ValueError("missing verified subject; approve this case with its evidence again")
        if bindings.setdefault(key, row.binding) != row.binding:
            raise ValueError("case has multiple approved subjects")
        # Equality between the runs alone cannot detect the same substitution
        # or omission in both. Require the subject bound at approval too.
        row.binding.check_run(prior)
        if current.errors:
            continue
        measured.add(key)
        disputed = row.disputed()
        if current.actual == disputed:
            recurring.add(key)
        if not prior.errors and prior.actual == disputed:
            reproduced += 1
            repaired += int(current.passed)
    previously_failed = {key for key in old if not old[key].passed}
    failed = {key for key in new if not new[key].passed}
    fixed = previously_failed - failed
    groups = {
        (
            row.source,
            row.operation,
            row.review.category,
            row.references.store_ref,
            row.references.offer_ref or row.references.trace_ref,
        )
        for row in confirmed
        if row.review
    }
    baseline, candidate = _metrics(list(old.values())), _metrics(list(new.values()))
    # Equal sample sizes need not be the same sample. Do not report a change
    # in a domain rate when different rows were measurable between the builds.
    changed_coverage = {
        fact for key in old if bool(old[key].errors) != bool(new[key].errors) for fact in old[key].expected
    }
    delta: dict[str, float | None] = {}
    for key in baseline:
        a, b = baseline[key].value, candidate[key].value
        comparable = changed_coverage.isdisjoint(_MEASURES.get(key, set()))
        delta[key] = b - a if comparable and a is not None and b is not None else None
    return QualityReport(
        confirmed_defects=len(confirmed),
        promoted_reports=linked,
        repeated_reports=len(confirmed) - len(groups),
        recurrence_rate=_rate(len(recurring), len(measured)),
        feedback_fixed_rate=_rate(repaired, reproduced),
        before=baseline,
        after=candidate,
        delta=delta,
        fixed=sorted(fixed),
        regressions=sorted(failed - previously_failed),
        failed=sorted(failed),
        passed=not failed,
    )


# END_BLOCK_QUALITY_GATE
