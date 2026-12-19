"""Validate and atomically import rendered CoolClever receipts."""

import fcntl
import json
import os
import re
from collections import deque
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

MONTHS = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]
MONEY = re.compile(r"(\d{1,3}(?: \d{3})*|\d+)(?:[,.](\d\d))? ?[Р₽]")


def _quantity(value, unit):
    number = str(value).replace(",", ".")
    if not re.fullmatch(r"\d{1,9}(?:\.\d{1,3})?", number):
        raise ValueError
    scale, unit = {"кг": (1000, "г"), "л": (1000, "мл")}.get(unit, (1, unit))
    qty = Decimal(number) * scale
    if qty <= 0 or int(qty) != qty:
        raise ValueError
    return int(qty), unit


def _item(name, qty, gross, paid):
    if type(gross) is not int or type(paid) is not int or not 0 <= paid <= gross:
        raise ValueError
    return {
        "name": " ".join(name.split()),
        "quantity": qty[0],
        "unit": qty[1],
        "gross_kopecks": gross,
        "paid_kopecks": paid,
    }


def _key(item):
    name = " ".join(item["name"].casefold().replace("ё", "е").split())
    return name, item["unit"]


def _merge(items):
    merged = {}
    for row in items:
        key = _key(row)
        if key not in merged:
            merged[key] = row.copy()
        else:
            for k in ("quantity", "gross_kopecks", "paid_kopecks"):
                merged[key][k] += row[k]
    return list(merged.values())


def _money(line):
    match = MONEY.fullmatch(line)
    if not match:
        raise ValueError
    return int(match[1].replace(" ", "")) * 100 + int(match[2] or "0")


def _coolclever(text):
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    if lines.count("Состав заказа") != 1 or lines.count("Информация о заказе") != 1:
        raise ValueError
    start, end = lines.index("Состав заказа"), lines.index("Информация о заказе")
    header = lines[:start]
    if not any(re.fullmatch(r"Чек ?№? ?\d+", line) for line in header):
        raise ValueError
    if any(re.match(r"(?:возврат|коррекци|отмен)", line, re.I) for line in header):
        raise ValueError
    day, month, year = header[header.index("Дата и время получения") + 1].split()[:3]
    dt = date(int(year.rstrip(",")), MONTHS.index(month) + 1, int(day))
    # Browser text can split the rubles, kopecks and currency onto three lines.
    block = re.sub(r"(?<=\d)[ \n]?(?=,\d\d(?:\n| ))", "", "\n".join(lines[start + 1 : end]))
    rows = deque(re.sub(r"(?<=\d)\n(?=[Р₽](?:\n|$))", " ", block).splitlines())
    items = []
    while rows:
        name = rows.popleft()
        amount, unit = rows.popleft().split()
        if unit not in ("шт", "кг", "г", "мл", "л"):
            raise ValueError
        qty = _quantity(amount, unit)
        # The storefront sometimes concatenates the old and new unit prices.
        if re.fullmatch(r"[\d .,]+ [Р₽] за (?:шт|кг|г|мл|л)", rows[0]):
            rows.popleft()
        gross = _money(rows.popleft())
        paid = _money(rows.popleft()) if rows and MONEY.fullmatch(rows[0]) else gross
        if gross == paid == 0 and re.fullmatch(r"БОНУС \d+ КеГЛей", name, re.I):
            continue
        items.append(_item(name, qty, gross, paid))
    tail = lines[end + 1 :]

    def value(label):
        if tail.count(label) != 1:
            raise ValueError
        return tail[tail.index(label) + 1]

    def points(label, sign):
        if label not in tail:
            return 0
        m = re.fullmatch(sign + r"([\d ]+) КГЛ", value(label), re.I)
        if not m:
            raise ValueError
        return int(m[1].replace(" ", ""))

    gross, paid = (
        _money(value("Стоимость заказа")),
        _money(value("Итого с учетом скидок")),
    )
    if "Скидка" in tail and _money(value("Скидка")) != gross - paid:
        raise ValueError
    return {
        "store": "coolclever",
        "date": dt.isoformat(),
        "gross_kopecks": gross,
        "paid_kopecks": paid,
        "earned": points("Начислено", r"\+?"),
        "redeemed": points("Списано", "-"),
        "items": items,
    }


def parse_receipt(store, text):
    try:
        if store != "coolclever":
            raise ValueError
        receipt = _coolclever(text)
        receipt["items"] = _merge(receipt["items"])
        if not receipt["items"] or any(
            type(receipt[k]) is not int or sum(i[k] for i in receipt["items"]) != receipt[k]
            for k in ("gross_kopecks", "paid_kopecks")
        ):
            raise ValueError
        return receipt
    except (
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
        ArithmeticError,
        OSError,
        RecursionError,
    ):
        raise ValueError("Проверь формат продажи, единицы, дату и суммы чека.") from None


def _identity(receipt):
    products = sorted((_key(i), i["quantity"]) for i in _merge(receipt["items"]))
    return receipt["store"], receipt["date"], receipt["paid_kopecks"], products


def save(receipt, path, *, occurrence=1):
    from purchases import read_local, validate

    path.parent.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        data = read_local(path)
        key = _identity(receipt)
        if sum(_identity(old) == key for old in data["receipts"]) >= occurrence:
            return False
        data["receipts"].append(receipt)
        data = validate(data)
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as temp:
            try:
                json.dump(data, temp, ensure_ascii=False, indent=2)
                temp.flush()
                os.fsync(temp.fileno())
                os.replace(temp.name, path)
                os.fsync(directory)
            finally:
                Path(temp.name).unlink(missing_ok=True)
        return True
    finally:
        os.close(directory)
