"""Read public КуулКлевер promotions and МясновЪ product cards without a login."""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from html import unescape
from threading import Lock
from time import monotonic, sleep
from typing import Annotated

import httpx
from fastmcp.exceptions import ToolError
from mcp_core.http import parse_retry_after
from pydantic import Field

_BASE = "https://www.coolclever.ru"
_CATEGORY = _BASE + "/catalog/myasnov/"
_PRODUCT = _BASE + "/catalog/product/"
_ACTIONS = _BASE + "/actions/"
_LOYALTY = _BASE + "/pravila-i-usloviya-uchastiya-v-programme-loyalnosti"
_BENEFITS = (
    "Акционные цены зависят от условий и состава покупки. "
    "КеГЛи указаны по каталогу. Фактическое начисление, участие в ЛУЧ и списание не проверены."
)
_SOUNDS = "a b v g d e zh z i y k l m n o p r s t u f kh ts ch sh shch - y - e yu ya"
_LATIN = str.maketrans(dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюя", _SOUNDS.split(), strict=True)))

_lock = Lock()
_last_request: float | None = None
_retry_until = 0.0


def _pace() -> None:
    global _last_request
    if _last_request is not None:
        sleep(max(0.0, 3 - (monotonic() - _last_request)))
    _last_request = monotonic()


def _read(client: httpx.Client, url: str, *, region_id: int | None = None) -> str:
    """Only fixed paths and public links generated from checked slugs/IDs reach HTTP."""
    global _retry_until
    params = {"regionId": region_id} if region_id is not None else None
    headers = {"x-app-platform": "web"} if params else {}
    with _lock:
        if monotonic() < _retry_until:
            raise ToolError("rate_limited — магазин попросил подождать.")
        _pace()
        with client.stream("GET", url, params=params, headers=headers, follow_redirects=False) as response:
            if response.status_code == 429:
                _retry_until = monotonic() + max(60.0, parse_retry_after(response.headers.get("retry-after")) or 0)
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes(65536):
                if len(body) + len(chunk) > 4_000_000:
                    raise ValueError("body too large")
                body.extend(chunk)
            return body.decode("utf-8")


def _city(html: str) -> str | None:
    city = re.search(r'<span class="[^"]*_locationText">([^<]{1,100})</span>', html)
    return unescape(city[1]).strip() if city else None


def _matches(html: str, city: str) -> bool:
    return (_city(html) or "").casefold() == city.casefold()


def _regional_page(client: httpx.Client, url: str, region_id: int | None) -> str:
    # Region is an opt-in preference for this one anonymous client only.
    page = _read(client, url)
    if region_id is None:
        return page
    change = json.loads(_read(client, _BASE + "/apiCC/user/set_region", region_id=region_id))
    if not isinstance(change, dict) or change.get("success") is not True:
        raise ToolError("КуулКлевер не подтвердил переключение региона.")
    return _read(client, url)


@contextmanager
def _safe_errors() -> Iterator[None]:
    """Do not expose network errors, response content or request URLs."""
    try:
        yield
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        label = {429: "rate_limited", 404: "not_found"}.get(code, "transport_down")
        raise ToolError(f"{label} — КуулКлевер вернул HTTP {code}.") from None
    except httpx.TimeoutException:
        raise ToolError("timeout — КуулКлевер не ответил вовремя.") from None
    except httpx.HTTPError:
        raise ToolError("transport_down — КуулКлевер недоступен.") from None
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ToolError("parser_drift — не удалось проверить формат данных КуулКлевера.") from None


def _validate(city: str, region_id: int | None, limit: int, upper: int) -> str:
    if not isinstance(city, str) or not re.fullmatch(r"[а-яА-ЯёЁa-zA-Z][а-яА-ЯёЁa-zA-Z0-9 .-]{1,99}", city.strip()):
        raise ToolError("Укажи город как на витрине.")
    if region_id is not None and (type(region_id) is not int or not 1 <= region_id <= 9999):
        raise ToolError("Укажи числовой идентификатор региона витрины.")
    if type(limit) is not int or not 1 <= limit <= upper:
        raise ToolError(f"Укажи лимит от 1 до {upper}.")
    return city.strip()


@lru_cache(maxsize=1)
def _sitemap(_hour: int) -> tuple[list[str], dict[str, str]]:
    with httpx.Client(timeout=18, trust_env=False, follow_redirects=False) as client:
        xml = _read(client, _BASE + "/sitemap-main.xml")
    paths = re.findall(r"<loc>" + re.escape(_CATEGORY) + r"([a-z0-9/-]{1,300})</loc>", xml)
    products = re.findall(
        r"<loc>" + re.escape(_PRODUCT) + r"([a-zA-Z0-9_-]{1,290}-([0-9]{8}))</loc>",
        xml,
    )
    if not paths and not products:
        raise ValueError("empty sitemap")
    return [p for p in paths if "/filter/" not in p and not p.startswith("/") and "//" not in p], {
        sku: _PRODUCT + slug for slug, sku in products
    }


def _terms(text: str) -> list[str]:
    text = text.casefold().replace("ё", "е").replace(",", ".")
    text = re.sub(r"\bгреч(?:невая|ка|а)\b", "гречка", text)
    return re.findall(r"[а-яa-z]+|\d+(?:\.\d+)?", text)


def _category(terms: list[str], paths: list[str]) -> str:
    words = {s.translate(_LATIN) for s in terms if len(s) >= 3 and s.isalpha()}

    def score(path):
        leaf = path.rsplit("/", 1)[-1].split("-")
        hits = sum(any(t.startswith(w) for t in leaf) for w in words)
        return (
            hits,
            "/kofe-bar/" not in path,
            len(words.intersection(leaf)),
            -len(leaf),
            -len(path),
        )

    selected = max(paths, key=score, default="")
    if not score(selected)[0]:
        raise ToolError("Раздел МясновЪ не распознан. Попробуй название категории, например «молоко»")
    return selected


def _page_data(html: str, key: str):
    """Decode the site's public server-rendered JSON chunks without running JS."""
    chunks = re.findall(r"<script\b[^>]*>self\.__next_f\.push\((\[1,.*?\])\)</script>", html, re.S)
    try:
        text = "".join(json.loads(chunk)[1] for chunk in chunks)
        _, marker, payload = text.partition(f'"{key}":')
        if marker:
            return json.JSONDecoder().raw_decode(payload.lstrip())[0]
    except (ValueError, TypeError, IndexError, RecursionError):
        pass  # The core catalogue can still use its independent JSON-LD.
    return None


def _positive(value):
    if type(value) in (int, float) and 0 < value < 100_000_000:
        return value
    return None


def _text(value, limit=500):
    if not isinstance(value, str):
        return ""
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", value)).split())[:limit]


def _period(row: dict) -> dict:
    try:
        first = datetime.fromisoformat(row.get("startDate"))
        last = datetime.fromisoformat(row.get("endDate"))
        if first.tzinfo and last.tzinfo and first <= last:
            return {
                "starts_at": first.isoformat(),
                "ends_at": last.isoformat(),
                "in_date_range": first <= datetime.now(UTC) <= last,
            }
    except (ValueError, TypeError):
        pass
    return {"starts_at": None, "ends_at": None, "in_date_range": None}


def _terms_period(action: dict, description: str) -> dict:
    """The visible fine print can expire months before the campaign container."""
    period = _period(action)
    if not period["ends_at"]:
        return period
    start = datetime.fromisoformat(period["starts_at"])
    end = datetime.fromisoformat(period["ends_at"])
    today = datetime.now(end.tzinfo).date()
    for label, ref in re.findall(r"(?i)\b([сc]|по|до)\s+(\d{2}\.\d{2}\.(?:\d{4}|\d{2}))\b", description):
        try:
            day = datetime.strptime(ref, "%d.%m.%y" if len(ref) == 8 else "%d.%m.%Y").date()
        except ValueError:
            period["in_date_range"] = None
            continue
        is_start = label.lower() in ("с", "c")
        key = "starts" if is_start else "ends"
        period[f"label_{key}_on"] = day.isoformat()
        if day != (start if is_start else end).date():
            period["dates_differ"] = True
        if today < day if is_start else today > day:
            period["in_date_range"] = False
    return period


def _cards(products, region_id: int | None = None, *, rejected=None) -> dict[str, dict]:
    """Only retain public product fields. Key by URL to match JSON-LD safely."""
    cards = {}
    for row in products if isinstance(products, list) else []:
        if not isinstance(row, dict):
            continue
        slug, data = row.get("translit"), row.get("dataPrice")
        title = _text(row.get("name"))
        if (
            not title
            or not isinstance(slug, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,300}", slug)
            or not isinstance(data, dict)
        ):
            continue
        qty, unit = _positive(data.get("unit")), _text(data.get("measure"), 12)
        if not qty or not unit:
            continue
        price = _positive(data.get("price"))
        sku = str(row.get("nsiCode", ""))
        suffix = re.search(r"-([0-9]{8})$", slug)
        if suffix and sku != suffix[1]:
            if rejected is not None:
                rejected.add(_PRODUCT + slug)
            continue
        card = {
            "title": title,
            "url": _PRODUCT + slug,
            "sku": sku if re.fullmatch(r"[0-9]{1,20}", sku) else None,
            "unit": unit if qty == 1 else f"{qty} {unit}",
            "price_rub": price,
            "price_kind": "base" if price else None,
            "kgl_earn": _positive(data.get("kglAdd")),
            "kgl_redeem": _positive(data.get("kglRem")),
            "kgl_luch": _positive(data.get("lu4Add")),
        }
        actions = row.get("actions")
        promotions = []
        for action in actions if isinstance(actions, list) else []:
            if (
                not isinstance(action, dict)
                or action.get("isPersonal", False) is not False
                or type(action.get("region")) is not int
                or action["region"] not in (0, region_id)
            ):
                continue
            description = _text(action.get("description"), None)
            if not description:
                continue
            period = _terms_period(action, description)
            title_action = _text(action.get("action"))
            promotions.append(
                {
                    "title": title_action,
                    "description": description[:500],
                    "description_truncated": len(description) > 500,
                    **period,
                }
            )
            promo = _positive(data.get("actionPrice"))
            if (
                price
                and promo
                and promo < price
                and promo == _positive(action.get("price"))
                and period["in_date_range"]
            ):
                card["promo_price_rub"] = promo
                card["promo_confirmed"] = False
                if (
                    title_action.replace(" ", "") == "2+1"
                    and unit == "шт"
                    and qty == 1
                    and "третий" in description.casefold()
                    and "подарок" in description.casefold()
                ):
                    cents = Decimal(str(price)) * 100
                    if cents == int(cents) and abs(Decimal(str(promo)) * 300 - 2 * cents) <= 3:
                        promotions[-1]["same_sku_bundle"] = {
                            "quantity": 3,
                            "total_kopecks": int(cents) * 2,
                            "confirmed": False,
                        }
        if promotions:
            card["promotions"] = promotions
        cards[card["url"]] = card
    return cards


def _listed_price(offer: dict) -> tuple:
    # Weighted items specify the reference quantity in a nested price object.
    spec = offer.get("priceSpecification")
    if isinstance(spec, dict) and spec.get("@type") == "UnitPriceSpecification":
        ref = spec.get("referenceQuantity")
        if isinstance(ref, dict) and ref.get("unitCode") == "GRM":
            grams = _positive(ref.get("value"))
            if grams and spec.get("priceCurrency") == "RUB":
                return _positive(spec.get("price")), f"{grams} г"
        return None, None
    if offer.get("priceCurrency") == "RUB":
        return _positive(offer.get("price")), None
    return None, None


def _parse(html: str, terms: list[str], category: str, city: str, region_id: int | None) -> list[dict]:
    region = _city(html)
    matches = _matches(html, city)
    catalog = _page_data(html, "catalogItems") if matches else None
    rejected = set()
    cards = _cards(catalog.get("items"), region_id, rejected=rejected) if isinstance(catalog, dict) else {}
    rows = []
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        data = json.loads(block)
        if not isinstance(data, dict) or data.get("@type") != "ItemList":
            continue
        entries = data.get("itemListElement")
        if not isinstance(entries, list):
            raise ValueError("Изменился формат каталога МясновЪ")
        for line in entries:
            product = line.get("item") if isinstance(line, dict) else None
            if not isinstance(product, dict):
                continue
            title, url = product.get("name"), product.get("url")
            if not isinstance(title, str) or not isinstance(url, str):
                continue
            if not re.fullmatch(re.escape(_PRODUCT) + r"[a-zA-Z0-9_-]{1,300}", url):
                continue
            if url in rejected or not set(terms) <= set(_terms(title)):
                continue
            if url in cards and not set(terms) <= set(_terms(cards[url]["title"])):
                continue
            offer = product.get("offers")
            if not isinstance(offer, dict):
                offer = {}
            price, unit = _listed_price(offer)
            stock = {
                "https://schema.org/InStock": True,
                "https://schema.org/OutOfStock": False,
            }
            rows.append(
                {
                    "title": _text(title),
                    "url": url,
                    "price_rub": price if matches else None,
                    "price_kind": "listing_unverified" if matches and price else None,
                    "unit": unit,
                    "region": region,
                    "region_matches": matches,
                    "in_stock": stock.get(str(offer.get("availability"))) if matches else None,
                    "scope": "Первая страница раздела МясновЪ, без выбора магазина. " + _CATEGORY + category,
                }
            )
            # JSON-LD may show the discounted price instead of the base price.
            # Never turn a conditional offer into an unconditional bargain.
            card = cards.get(url)
            if card and price:
                if price in (card["price_rub"], card.get("promo_price_rub")) and (unit is None or unit == card["unit"]):
                    rows[-1].update(card)
                    rows[-1]["scope"] += " " + _BENEFITS
                else:
                    rows[-1]["price_rub"] = None
                    rows[-1]["price_kind"] = None
                    rows[-1]["scope"] += " Цена или единица не совпадает с карточкой."
        return rows
    raise ValueError("КуулКлевер не вернул список товаров JSON-LD")


def _specifications(blocks) -> dict:
    """Keep labelled values with their original quantities and serving bases."""
    codes = {
        "weightRange",
        "middleWeight",
        "composition",
        "calories",
        "proteins",
        "fats",
        "carb",
        "expireDay",
        "tempMin",
        "manufacturer",
        "trademark",
        "country",
        "countryWithoutIcon",
    }
    result = {}
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, dict):
            continue
        children = block.get("children")
        groups = [block] + (children if isinstance(children, list) else [])
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("fields"), list):
                continue
            section = _text(group.get("title"), 100)
            for field in group["fields"]:
                if not isinstance(field, dict) or str(field.get("fieldCode")) not in codes:
                    continue
                value = field.get("value")
                if isinstance(value, dict):
                    value = value.get("name")
                label = _text(field.get("title"), 80)
                if section and label and _text(value):
                    result.setdefault(section, {})[label] = _text(value, 2000)
    return result


def _product(html: str, sku: str, url: str, city: str, region_id: int | None) -> dict:
    if not _matches(html, city):
        raise ToolError("КуулКлевер не подтвердил город для товара.")
    product = _page_data(html, "product")
    card = _cards([product], region_id).get(url)
    if not card or card["sku"] != sku:
        raise ValueError("Артикул или ссылка не совпадает с карточкой КуулКлевера")
    return {
        **card,
        "specifications": _specifications(_page_data(html, "productBlocks")),
        "region": _city(html),
        "region_matches": True,
        "in_stock": None,
        "scope": "Карточка по артикулу, без выбора магазина. " + _BENEFITS,
    }


def coolclever_search(
    query: Annotated[str, Field(min_length=2, max_length=120)],
    city: Annotated[str, Field(min_length=2, max_length=100)],
    limit: Annotated[int, Field(ge=1, le=20, strict=True)] = 5,
    region_id: Annotated[int, Field(ge=1, le=9999, strict=True)] | None = None,
) -> dict:
    """Публичная витрина КуулКлевера. Укажи восьмизначный артикул или название товара.
    По названию проверяется только первая страница подходящего раздела МясновЪ.
    city — город для проверки цен. region_id — необязательный код региона на сайте
    для переключения витрины. Акционные цены и цены listing_unverified требуют проверки условий.
    """
    city = _validate(city, region_id, limit, 20)
    if not isinstance(query, str) or not 2 <= len(query.strip()) <= 120 or not _terms(query):
        raise ToolError("Укажи артикул или название товара длиной 2–120 символов.")
    query = query.strip()
    with _safe_errors(), httpx.Client(timeout=18, trust_env=False, follow_redirects=False) as client:
        paths, products = _sitemap(int(monotonic() // 3600))
        sku_mode = bool(re.fullmatch("[0-9]{8}", query))
        if not (products if sku_mode else paths):
            raise ValueError("empty sitemap")
        items = []
        if sku_mode:
            if url := products.get(query):
                html = _regional_page(client, url, region_id)
                items.append(_product(html, query, url, city, region_id))
        else:
            terms = _terms(query)
            category = _category(terms, paths)
            html = _regional_page(client, _CATEGORY + category, region_id)
            items = _parse(html, terms, category, city, region_id)[:limit]
    return {
        "store": "coolclever",
        "target_city": city,
        "scope": "По артикулу из карты сайта" if sku_mode else "Первая страница раздела МясновЪ",
        "items": items,
    }


def _promotion_list(html: str) -> list[dict]:
    offers = _page_data(html, "offersProps")
    if not isinstance(offers, list):
        raise ValueError("КуулКлевер не вернул список акций")
    links = set(re.findall(r'href="/actions/([0-9]{1,10})"', html))
    rows = {}
    for offer in offers:
        if not isinstance(offer, dict) or offer.get("isPersonal") is not False:
            continue
        ident, info = offer.get("id"), offer.get("template")
        if type(ident) is not int or ident <= 0 or str(ident) not in links or not isinstance(info, dict):
            continue
        title = _text(info.get("header"))
        if title:
            rows[ident] = {
                "promotion_id": ident,
                "title": title,
                "category": _text(info.get("tags")) or None,
                "description": _text(info.get("description")),
                "url": _ACTIONS + str(ident),
                **_period(offer),
            }
    if not rows and offers:
        raise ValueError("Не удалось подтвердить публичные акции КуулКлевера")
    return list(rows.values())


def _details(client: httpx.Client, row: dict, limit: int, city: str, region_id: int | None) -> dict:
    try:
        html = _read(client, row["url"])
    except httpx.HTTPStatusError as exc:
        response = exc.response
        if response.is_redirect and response.headers.get("location", "").startswith("/login?"):
            return {"requires_login": True}
        raise
    info = _page_data(html, "offerProps")
    if (
        not _matches(html, city)
        or not isinstance(info, dict)
        or type(info.get("id")) is not int
        or info.get("id") != row["promotion_id"]
        or info.get("isPersonal") is not False
        or not isinstance(info.get("template"), dict)
    ):
        raise ValueError("Не удалось подтвердить регион или публичную карточку акции")
    sections = info["template"].get("description")
    cards = {}
    for section in sections if isinstance(sections, list) else []:
        if isinstance(section, dict) and section.get("type") == "PRODUCTS":
            cards.update(_cards(section.get("value"), region_id))
    # Longer text in the data stream may be a framework reference. Read the
    # visible text blocks instead, retaining the fine print after product cards.
    blocks = re.findall(r'<div class="[^"]*_offerText">(.*?)</div>', html, re.S)
    text = _text(" ".join(blocks), 12_001)
    return {
        "requires_login": False,
        "terms": text[:12_000] or None,
        "terms_truncated": len(text) > 12_000,
        "product_count": len(cards),
        "products": list(cards.values())[:limit],
    }


def coolclever_promotions(
    city: Annotated[str, Field(min_length=2, max_length=100)],
    query: Annotated[str, Field(max_length=120)] = "",
    limit: Annotated[int, Field(ge=1, le=50, strict=True)] = 10,
    promotion_id: Annotated[int, Field(ge=1, lt=10**10, strict=True)] | None = None,
    region_id: Annotated[int, Field(ge=1, le=9999, strict=True)] | None = None,
) -> dict:
    """Публичные акции КуулКлевера. city проверяет город, region_id переключает витрину.
    Поиск по словам или условия и товары одной акции по promotion_id из списка
    (приоритет). requires_login означает, что условия не опубликованы в открытом виде.
    Сроки товаров и баннеров проверяй отдельно.
    """
    city = _validate(city, region_id, limit, 50)
    if not isinstance(query, str) or len(query) > 120 or (query.strip() and not _terms(query)):
        raise ToolError("Укажи слова из названия акции или оставь запрос пустым.")
    if promotion_id is not None and (type(promotion_id) is not int or not 1 <= promotion_id < 10**10):
        raise ToolError("Укажи номер акции из публичного списка.")
    source = _ACTIONS + "all"
    with _safe_errors(), httpx.Client(timeout=18, trust_env=False, follow_redirects=False) as client:
        html = _regional_page(client, source, region_id)
        if not _matches(html, city):
            raise ToolError("КуулКлевер не подтвердил город для акций.")
        region = _city(html)
        rows = _promotion_list(html)
        if promotion_id is not None:
            matches = [row for row in rows if row["promotion_id"] == promotion_id]
            if not matches:
                raise ToolError("not_found — такого номера нет в публичном списке акций.")
            matches[0].update(_details(client, matches[0], limit, city, region_id))
        else:
            words = _terms(query)
            matches = []
            for row in rows:
                text = " ".join([row["title"], row["category"] or "", row["description"]])
                terms = _terms(text)
                if all(any(term.startswith(w) for term in terms) for w in words):
                    matches.append(row)
    return {
        "store": "coolclever",
        "target_city": city,
        "region": region,
        "region_matches": True,
        "source_url": source,
        "loyalty_url": _LOYALTY,
        "scope": "Публичные акции клуба без выбора магазина. Срок карточки и сроки "
        "скидок на товары могут различаться. " + _BENEFITS,
        "total": len(rows),
        "matched": len(matches),
        "items": matches[:limit],
    }
