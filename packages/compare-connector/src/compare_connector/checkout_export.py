"""Render the server-selected quote, never a locally optimized basket.

START_MODULE_CONTRACT
PURPOSE: Bind text output to the same order, fees and evidence as the checkout response.
SCOPE: Read-only projections for text and Markdown. Do not use ordinary picks to fill gaps in a quote.
DEPENDS: checkout_context, delivery, stdlib math and re.
LINKS: M-CHECKOUT-EXPORT; M-COMPARE-EXPORT; R-COMPARE-EXPORT.basket-formats; R-COMPARE-CHECKOUT.delivery.
       R-COMPARE-EXPORT.compare-formats; R-COMPARE-CHECKOUT.shelf.
KEYWORDS: quantity tier, replacement discount, kopeck, savings, unknown store.
END_MODULE_CONTRACT
START_MODULE_MAP
  _orders: Match every request line once and bind its order to the first charged plan.
  _line_basis: Keep a quantity quote apart from the regular amounts used by replacement discounts.
  _line / _group: Project only the selected identifiers, amounts and evidence.
  checkout_text: Keep unavailable and partial orders separate from shelf results.
  shelf_text: Show both quoted ranks and prices even when a store is unknown.
END_MODULE_MAP
"""

from __future__ import annotations

import math
import re
from typing import Any

from compare_connector.checkout_context import CheckoutLine, CheckoutOrder, ShelfReport
from compare_connector.delivery import DeliveryGroup, DeliveryPlan


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("inconsistent quote")


def _id(value: str) -> str:
    _require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./:~-]{0,191}", value))
    return value


def _money(value: float | None, *, signed: bool = False) -> str:
    if value is None:
        return "—"
    _require(type(value) in (int, float) and math.isfinite(value) and (signed or value >= 0))
    return f"{value:.2f}".rstrip("0").rstrip(".").replace("-", "−") + " ₽"


def _cents(value: float | None) -> int:
    # Validate quoted sums, never derive a price or fee to display.
    if value is None or type(value) not in (int, float) or not 0 <= value < 1e14:
        raise ValueError("missing charge")
    return round(value * 100)


def _point(order: DeliveryGroup | CheckoutOrder) -> str:
    return f"{_id(order.source)}:{_id(order.store_key)}"


# START_BLOCK_SELECTED_ORDERS
def _line_basis(row: CheckoutLine, order: CheckoutOrder) -> float:
    # _orders retains only applied rules. They replace the entire tier quote, never stack with it.
    return row.regular_total_rub if order.applications else row.line_total_rub


def _line(row: CheckoutLine, order: CheckoutOrder, item: dict[str, Any]) -> str:
    _require(row.sale_units > 0 and row.in_stock is not False)
    price, quoted, regular = map(_cents, (row.price_rub, row.line_total_rub, row.regular_total_rub))
    _require(min(price, quoted, regular) > 0 and (row.estimated or price * row.sale_units == regular))
    if row.quoted_min_qty is None:
        _require(quoted == regular)
    else:
        _require(not row.estimated and 2 <= row.quoted_min_qty <= row.sale_units and quoted <= regular)
    parts = [f"{row.line}. {_point(order)}", _id(row.product_id)]
    if row.variant_id:
        parts.append(_id(row.variant_id))
    # A shelf pick is not evidence for this SKU. Only its request fields describe the original line.
    request = (item.get("best_offer") or {}).get("purchase")
    if request:
        _require(request["requested_quantity"] == row.requested_quantity and request["unit"] == row.unit)
    if row.package_quantity is not None and row.unit_price_unit:
        _require(0 < row.package_quantity < math.inf)
        parts.append(f"{row.package_quantity:g} {_id(row.unit_price_unit)}")
    if row.unit:
        unit = _id(row.unit)
        for name, qty in (
            ("requested", row.requested_quantity),
            ("purchased", row.purchased_quantity),
            ("surplus", row.surplus),
        ):
            if name == "surplus" and qty is None:
                continue
            if qty is None or not 0 <= qty < math.inf or (name != "surplus" and not qty):
                raise ValueError("missing quantity")
            parts.append(f"{name} {qty:g} {unit}")
    else:
        _require(row.requested_quantity is None and row.purchased_quantity is None and row.sale_units == 1)
    parts += [f"{row.sale_units} sale units", _money(row.price_rub), f"Line: {_money(_line_basis(row, order))}"]
    if row.estimated:
        parts.append("estimate")
    if row.substitutions:
        parts.append("substitution")
    if row.freshness:
        facts = row.freshness
        for key in ("data_origin", "fetched_at"):
            value = facts.get(key)
            if isinstance(value, str) and re.fullmatch(r"[a-z_]+|[0-9T:.+Z-]+", value):
                parts.append(value)
        for key in ("price", "stock"):
            verified = facts.get(key + "_verified")
            age = facts.get(key + "_status")
            parts.append(
                f"{key} verified: " + ("yes" if verified is True else "no" if verified is False else "unknown")
            )
            parts.append(f"{key} age: " + (age if age in ("fresh", "stale", "expired") else "unknown"))
    return " · ".join(parts)


def _group(order: CheckoutOrder, group: DeliveryGroup | None) -> list[str]:
    positions = sorted(line.line for line in order.lines)
    result = [f"{_point(order)} · lines {', '.join(map(str, positions))}"]
    quote = _cents(order.base_goods_rub)
    basis = sum(_cents(_line_basis(row, order)) for row in order.lines)
    if basis != quote:
        result.append(f"Replaced tier quote: {_money(order.base_goods_rub)}")
    result.append(f"Before discounts: {_money(basis / 100)}")
    participants = {(row.product_id, row.variant_id) for row in order.lines}
    reductions = 0
    for app in order.applications:
        _require(app.applied and app.eligibility == "eligible" and app.participants)
        _require(all(p.sale_units > 0 and (p.product_id, p.variant_id) in participants for p in app.participants))
        reductions += _cents(app.discount_rub)
        result.append(f"Applied {app.kind}: −{_money(app.discount_rub)}")
    if order.omitted_applications:
        result.append("Discount details omitted")
    else:
        paid = _cents(order.goods_rub)
        _require(basis - reductions == paid and (not order.applications or paid < quote))
    result.append(f"Subtotal: {_money(order.goods_rub)}")
    if group:
        _require(
            group.provenance != "unknown" and sorted(group.lines) == positions and group.goods_rub == order.goods_rub
        )
        charges = [
            (f"Delivery ({group.provenance})", group.fee_rub),
            ("Service", group.service_fee_rub),
            ("Small order", group.small_order_fee_rub),
            ("Other", group.other_fee_rub),
        ]
        _require(sum(_cents(v) for _, v in charges) + _cents(group.goods_rub) == _cents(group.total_rub))
        result.append(f"Minimum: {_money(group.min_order_rub)}")
        result.extend(f"{label}: {_money(value)}" for label, value in charges)
        result.append(f"Order total: {_money(group.total_rub)}")
    return result


def _orders(data: dict[str, Any], report: dict[str, Any], plan: DeliveryPlan | None) -> tuple[list[str], bool]:
    items = data["items"]
    _require(not report.get("omitted_orders") and 0 < len(report["selected"]) <= len(items))
    groups = {(g.source, g.store_key): g for g in plan.groups} if plan else {}
    if plan:
        _require(len(groups) == len(plan.groups) == len(report["selected"]))
        _require(sum(_cents(g.total_rub) for g in plan.groups) == _cents(plan.total_rub))
        _require(_cents(plan.goods_rub) + _cents(plan.extra_rub) == _cents(plan.total_rub))
    seen: set[tuple[str, str]] = set()
    rows: dict[int, str] = {}
    totals = []
    goods = 0
    complete = all(item.get("complete") is True and not item.get("sources_failed") for item in items)
    for raw in report["selected"]:
        applied = [a for a in raw["applications"] if a.get("applied") is True]
        order = CheckoutOrder.model_validate({**raw, "applications": applied}, strict=True)
        key = (order.source, order.store_key)
        _require(
            key not in seen and order.source in data["sources_queried"] and order.lines and not order.omitted_lines
        )
        _require(not plan or key in groups)
        seen.add(key)
        complete = complete and not order.omitted_applications
        for row in order.lines:
            _require(1 <= row.line <= len(items) and row.line not in rows)
            rows[row.line] = _line(row, order, items[row.line - 1])
        _require(sum(_cents(row.line_total_rub) for row in order.lines) == _cents(order.base_goods_rub))
        totals.extend(_group(order, groups.get(key)))
        goods += _cents(order.goods_rub)
    expected = plan.goods_rub if plan else report["personalized_goods_rub"]
    _require(len(rows) == len(items) and goods == _cents(expected))
    return [*map(rows.__getitem__, sorted(rows)), *totals], complete


# END_BLOCK_SELECTED_ORDERS


def _receipt(data: dict[str, Any]) -> list[str]:
    report = data["checkout"]
    delivery = report.get("delivery")
    status = report["cost_status"]
    if status == "unpriced" and not report["selected"] and delivery and not delivery["plans"] and delivery["unpriced"]:
        example = DeliveryPlan.model_validate(delivery["unpriced"], strict=True)
        missing = [g for g in example.groups if g.provenance == "unknown" and g.total_rub is None and g.fee_rub is None]
        _require(missing and example.total_rub is None and report["total_rub"] is None)
        return [
            "Checkout unavailable",
            *[f"Unpriced: {_point(g)} · Delivery (unknown): —" for g in missing],
            "Total with fees: —",
        ]
    _require(status in ("partial", "estimate", "goods_only"))
    plan = None
    if delivery is not None:
        plan = DeliveryPlan.model_validate(delivery["plans"][0], strict=True)
        _require(status != "goods_only" and _cents(report["total_rub"]) == _cents(plan.total_rub))
    else:
        _require(status != "estimate" and report["total_rub"] is None)
    rows, whole = _orders(data, report, plan)
    complete = (
        whole
        and data.get("complete") is True
        and report["complete"] is True
        and not report["gaps"]
        and status != "partial"
        and (delivery is None or (delivery["complete"] is True and not delivery["gaps"]))
    )
    result = ["Selected checkout (estimate)"]
    if not complete:
        result.append("Incomplete comparison")
    if plan:
        result += [f"Fees: {_money(plan.extra_rub)}", f"Total with fees: {_money(plan.total_rub)}"]
        if complete:
            recommendation = delivery["recommendation"]
            if recommendation:
                _require(recommendation == ("single" if len(plan.groups) == 1 else "split"))
                result.append(f"Recommendation: {recommendation}")
            saving = report.get("net_savings_rub")
            if saving is not None:
                _require(_cents(report["standard_total_rub"]) - _cents(plan.total_rub) == round(saving * 100))
                result.append(f"Saving vs standard checkout: {_money(saving, signed=True)}")
    else:
        result += [f"Goods: {_money(report['personalized_goods_rub'])}", "Delivery and fees: —"]
        if complete and (saving := report.get("goods_savings_rub")) is not None:
            standard = report["standard_goods_rub"]
            _require(_cents(standard) - _cents(report["personalized_goods_rub"]) == round(saving * 100))
            result += [
                f"Standard goods: {_money(standard)}",
                f"Saving vs standard goods: {_money(saving, signed=True)}",
            ]
    return result + rows


def checkout_text(data: dict[str, Any], *, markdown: bool) -> str:
    """A malformed explicit checkout must not silently fall back to shelf prices."""
    try:
        rows = _receipt(data)
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, OverflowError):
        rows = ["Checkout unavailable"]
    return "\n".join(["### " + rows[0], *("- " + row for row in rows[1:])] if markdown else rows)


def shelf_text(data: dict[str, Any]) -> list[str]:
    """Quote both ranks before listing ordinary offers, without exposing profile details."""
    if data.get("personalized") is None:
        return []
    try:
        report = ShelfReport.model_validate(data["personalized"], strict=True)
        result = [
            f"Standard: {_money(report.standard_price_rub)} · Personalized: {_money(report.personalized_price_rub)}"
        ]
        if data.get("complete") is True and report.complete and not report.gaps and report.savings_rub is not None:
            result.append(f"Saving vs standard: {_money(report.savings_rub, signed=True)}")
        else:
            if not (data.get("complete") and report.complete and not report.gaps):
                result.append("Incomplete comparison")
        for offer in report.offers:
            # Only shelf offers may lack a store. A selected order still needs its exact branch in _point.
            store = "—" if offer.store_key == "" else _id(offer.store_key)
            variant = _id(offer.variant_id) if offer.variant_id else ""
            result.append(
                f"{_id(offer.source)}:{store} · {_id(offer.product_id)} {variant} · "
                f"#{offer.standard_rank} {_money(offer.regular_price_rub)} → #{offer.personalized_rank} {_money(offer.effective_price_rub)}"
            )
        return result
    except (TypeError, ValueError, OverflowError):
        return ["Personalized comparison unavailable"]
