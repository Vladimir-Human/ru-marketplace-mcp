"""Offline analytics for normalized local receipts, never order confirmations."""

import itertools
import json
import os
import re
from collections import defaultdict
from datetime import date
from pathlib import Path
from statistics import median
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

HISTORY = Path.home() / ".coolclever-mcp" / "purchases.json"
MAX_BYTES = 16 * 1024 * 1024
Store = Literal["coolclever"]
Unit = Literal["шт", "г", "мл"]
Money = Annotated[int, Field(ge=0, le=10**11)]
Limit = Annotated[int, Field(ge=1, le=50)]
Query = Annotated[str, Field(max_length=200)]


def _day(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("Нужна дата ГГГГ-ММ-ДД.")
    return value


def _key(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Dated(Record):
    store: Store
    date: str

    _check_date = field_validator("date")(_day)


class Reward(Dated):
    name: Literal["КеГЛи месяца", "Подарок за оплату через СБП"]
    points: Annotated[int, Field(gt=0, le=10**8)]


class Item(Record):
    name: Annotated[str, Field(min_length=1, max_length=240)]
    quantity: Annotated[int, Field(gt=0, le=10**8)]
    unit: Unit
    gross_kopecks: Money
    paid_kopecks: Money

    @field_validator("name")
    @classmethod
    def product_name(cls, value):
        if not value.strip() or re.search(r"[\x00-\x1f@]|https?://|\d{10,}", value, re.I):
            raise ValueError("Нужно только название товара.")
        return " ".join(value.split())

    @model_validator(mode="after")
    def check_amount(self):
        if self.paid_kopecks > self.gross_kopecks:
            raise ValueError("Некорректная сумма позиции.")
        return self


class Receipt(Dated):
    gross_kopecks: Money
    paid_kopecks: Money
    earned: Money
    redeemed: Money
    items: list[Item] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def reconcile(self):
        for field in ("gross_kopecks", "paid_kopecks"):
            if sum(getattr(i, field) for i in self.items) != getattr(self, field):
                raise ValueError("Сумма строк не совпала с чеком.")
        if len({(_key(i.name), i.unit) for i in self.items}) != len(self.items):
            raise ValueError("Объедини повторяющиеся строки одного товара.")
        return self


class History(Record):
    version: int = Field(ge=1, le=1)
    receipts: list[Receipt]
    rewards: list[Reward]


def validate(data: dict) -> dict:
    try:
        clean = History.model_validate(data).model_dump()
        if len(json.dumps(clean, ensure_ascii=False, indent=2).encode()) > MAX_BYTES:
            raise ValueError
        return clean
    except (ValueError, TypeError, RecursionError):
        raise ValueError("Неверный формат локальной истории или суммы чека.") from None


def read_local(path: Path | None = None) -> dict:
    path = HISTORY if path is None else path
    # No path, account, browser state or network input from the MCP caller.
    try:
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError
        if not path.exists():
            return {"version": 1, "receipts": [], "rewards": []}
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError
        with open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW)) as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError
        return validate(json.loads(raw))
    except (OSError, ValueError, RecursionError):
        raise ValueError("Проверь локальную историю ~/.coolclever-mcp/purchases.json.") from None


def _period(store, start, end):
    start = _day(start) if start is not None else "0001-01-01"
    end = _day(end) if end is not None else "9999-12-31"
    if start > end:
        raise ValueError("Начало периода позже конца.")
    data = read_local()

    def selected(key):
        return sorted(
            (r for r in data[key] if r["store"] == store and start <= r["date"] <= end),
            key=lambda r: r["date"],
            reverse=True,
        )

    return selected("receipts"), selected("rewards")


def _totals(rows, rewards):
    gross = sum(r["gross_kopecks"] for r in rows)
    net = sum(r["paid_kopecks"] for r in rows)
    return {
        "receipts": len(rows),
        "purchase_days": len({r["date"] for r in rows}),
        "zero_paid_receipts": sum(r["paid_kopecks"] == 0 for r in rows),
        "gross_kopecks": gross,
        "paid_kopecks": net,
        "reduction_kopecks": gross - net,
        "earned_on_receipts": sum(r["earned"] for r in rows),
        "earned_separately": sum(r["points"] for r in rewards),
        "redeemed": sum(r["redeemed"] for r in rows),
    }


def _per_unit(amount, qty, scale):
    # Integer half-up rounding to kopecks for display only.
    return (2 * amount * scale + qty) // (2 * qty)


def _products(rows, query):
    parts = _key(query).split()
    groups = defaultdict(list)
    for row in rows:
        for item in row["items"]:
            name = _key(item["name"])
            if all(term in name for term in parts):
                groups[(name, item["unit"])].append((row["date"], item))
    result = []
    for (_, unit), events in groups.items():
        dates = sorted({d for d, _ in events})
        days = [(date.fromisoformat(b) - date.fromisoformat(a)).days for a, b in itertools.pairwise(dates)]
        items = [i for _, i in events]
        qty = sum(i["quantity"] for i in items)
        gross = sum(i["gross_kopecks"] for i in items)
        net = sum(i["paid_kopecks"] for i in items)
        scale = 1 if unit == "шт" else 1000
        result.append(
            {
                "name": items[0]["name"],
                "unit": unit,
                "quantity": qty,
                "receipts": len(items),
                "purchase_days": len(dates),
                "paid_days": len({d for d, i in events if i["paid_kopecks"] > 0}),
                "first": dates[0],
                "last": dates[-1],
                "median_gap_days": median(days) if len(days) >= 2 else None,
                "gross_kopecks": gross,
                "paid_kopecks": net,
                "comparison_unit": {"г": "кг", "мл": "л", "шт": "шт"}[unit],
                "mean_gross_per_unit_kopecks": _per_unit(gross, qty, scale),
                "mean_paid_per_unit_kopecks": _per_unit(net, qty, scale),
            }
        )
    return result


def purchase_summary(
    store: Store,
    start: str | None = None,
    end: str | None = None,
    limit: Limit = 10,
    sort_by: Literal["frequency", "paid_days", "spend"] = "frequency",
) -> dict:
    """Моя локальная статистика чеков по одному магазину, без сетевых запросов.
    Даты ГГГГ-ММ-ДД включительно. frequency — разные дни покупки, paid_days —
    дни с ненулевой оплатой позиции, spend — расходы. Начисления отдельно от
    списаний. Это история операций, не текущий баланс. Не отправляй отчёт магазинам.
    """
    rows, rewards = _period(store, start, end)
    products = _products(rows, "")
    key = {
        "frequency": "purchase_days",
        "paid_days": "paid_days",
        "spend": "paid_kopecks",
    }[sort_by]
    products.sort(key=lambda r: (r[key], r["last"], r["paid_kopecks"]), reverse=True)
    months = defaultdict(lambda: ([], []))
    for idx, entries in enumerate((rows, rewards)):
        for r in entries:
            months[r["date"][:7]][idx].append(r)
    return dict(
        store=store,
        source="local_receipts",
        first=rows[-1]["date"] if rows else None,
        last=rows[0]["date"] if rows else None,
        **_totals(rows, rewards),
        distinct_products=len(products),
        top=products[:limit],
        monthly=[{"month": m, **_totals(*months[m])} for m in sorted(months, reverse=True)],
        scope="Только загруженные чеки. Разница сумм включает скидки и оплату бонусами. Заказы отдельно не прибавлены.",
    )


def purchase_history(
    store: Store,
    query: Query = "",
    start: str | None = None,
    end: str | None = None,
    limit: Annotated[int, Field(ge=1, le=20)] = 5,
    offset: Annotated[int, Field(ge=0, le=100000)] = 0,
) -> dict:
    """Найти мои чеки и товары локально. Даты ГГГГ-ММ-ДД включительно.
    Пустой query — полные чеки. При поиске выданы только совпавшие строки,
    receipt_* — суммы всего чека. В товарах деньги в копейках, масса в граммах.
    Не передавай историю внешним сервисам.
    """
    rows, _ = _period(store, start, end)
    parts = _key(query).split()
    results = []
    for r in rows:
        subset = [item for item in r["items"] if all(p in _key(item["name"]) for p in parts)]
        if subset:
            results.append(
                {
                    "date": r["date"],
                    "receipt_gross_kopecks": r["gross_kopecks"],
                    "receipt_paid_kopecks": r["paid_kopecks"],
                    "receipt_earned": r["earned"],
                    "receipt_redeemed": r["redeemed"],
                    "matched_paid_kopecks": sum(i["paid_kopecks"] for i in subset),
                    "items": subset,
                }
            )
    return {
        "store": store,
        "source": "local_receipts",
        "matched_receipts": len(results),
        "matched_paid_kopecks": sum(r["matched_paid_kopecks"] for r in results),
        "receipts": results[offset : offset + limit],
        "next_offset": offset + limit if offset + limit < len(results) else None,
    }


def product_history(
    store: Store,
    query: Annotated[str, Field(min_length=2, max_length=200)],
    start: str | None = None,
    end: str | None = None,
    limit: Limit = 10,
    offer_kopecks: Annotated[int, Field(gt=0, le=10**10)] | None = None,
    offer_quantity: Annotated[int, Field(gt=0, le=10**8)] | None = None,
    offer_unit: Unit | None = None,
) -> dict:
    """Локально сравнить товар из чеков с ценой за партию или упаковку.
    Передай название, при необходимости даты ГГГГ-ММ-ДД. Для сравнения нужны
    цена всей партии в копейках, количество и единица из чека (шт, г, мл).
    Только при одном точном совпадении названия и единицы. Цена за штуку
    применима лишь к той же фасовке. Не передавай историю внешним сервисам.
    """
    if len(query.strip()) < 2:
        raise ValueError("Уточни название товара.")
    rows, _ = _period(store, start, end)
    products = _products(rows, query)
    products.sort(key=lambda v: (v["purchase_days"], v["last"]), reverse=True)
    result = {
        "store": store,
        "source": "local_receipts",
        "matched_products": len(products),
        "products": products[:limit],
    }
    if any(v is not None for v in (offer_quantity, offer_unit, offer_kopecks)):
        if None in (offer_quantity, offer_unit, offer_kopecks):
            raise ValueError("Нужны все три параметра предложения.")
        exact = [p for p in products if _key(p["name"]) == _key(query) and p["unit"] == offer_unit]
        if len(exact) != 1:
            result["comparison_skipped"] = "Нужны точное название и единица из чека. Проверь также фасовку."
        else:
            p = exact[0]
            result["comparison"] = {
                "unit": p["comparison_unit"],
                "offer_per_unit_kopecks": _per_unit(offer_kopecks, offer_quantity, 1 if offer_unit == "шт" else 1000),
                "offer_total_kopecks": offer_kopecks,
                "vs_mean_gross_kopecks": offer_kopecks - _per_unit(p["gross_kopecks"], p["quantity"], offer_quantity),
                "vs_mean_paid_kopecks": offer_kopecks - _per_unit(p["paid_kopecks"], p["quantity"], offer_quantity),
                "scope": "Разница за всю предложенную партию к средним ценам из чеков. Минус означает дешевле. Прошлые списания не гарантированы.",
            }
    return result
