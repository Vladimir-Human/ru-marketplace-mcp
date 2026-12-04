"""Pure HTML offer-card parser for FunPay.com ``/lots/offer`` and ``/chips/offer`` pages."""
# START_MODULE_CONTRACT
# PURPOSE: Parse FunPay single offer cards purely from UTF-8 HTML with strict offer-id verification and privacy exclusion.
# SCOPE: Pure stdlib HTML parsing of offer params, payment options, stock availability and aggregate seller rating.
# DEPENDS: stdlib html,html.parser,re,typing; mcp_core.resilience; models_output; parser helpers.
# LINKS: M-FUNPAY-CARD-PARSER; M-FUNPAY-PARSER; M-FUNPAY; R-FUNPAY-CONNECTOR; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# is_card_not_found: Detect explicit FunPay 404 / offer-not-found HTML pages.
# parse_offer_card: Parse /lots/offer or /chips/offer HTML, verifying exact offer id and clearing OOS promos.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser
from typing import Literal

from mcp_core import resilience as R

from funpay_connector.models_output import FunpayCardResponse, FunpayParamOut

_DATA_OFFER_RE = re.compile(r"^(lot|chip):([0-9-]+)$", re.IGNORECASE)
_CHIPS_STOCK_UNIT_RE = re.compile(r"^\s*\d[\d\s.,]*\s+(кк|kk|к|k|млн|тыс)\b", re.IGNORECASE)
_NOT_FOUND_RE = re.compile(r"предложение\s+не\s+найдено|страница\s+не\s+найдена|offer\s+not\s+found|ошибка\s+404", re.I)
_INACTIVE_RE = re.compile(
    r"предложение\s+(?:не\s+активно|недоступно|снято|закрыто|удалено)|продавец\s+заблокирован|"
    r"товар\s+закончился|нет\s+в\s+наличии|offer\s+is\s+(?:unavailable|closed|inactive)",
    re.IGNORECASE,
)
_IGNORED_PARAM_LABELS: frozenset[str] = frozenset(
    {
        "с вашего баланса спишется",
        "останется оплатить",
        "will be deducted from your balance",
        "remaining to pay",
    }
)


# START_BLOCK_OFFER_CARD_PARSER
class _OfferCardParser(HTMLParser):
    """Stream-parse a FunPay ``/lots/offer`` or ``/chips/offer`` card without personal data."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.json_ld: list[str] = []
        self.alternate_urls: list[str] = []
        self.data_offer: str | None = None
        self.back_link_href: str | None = None
        self.page_title: str | None = None
        self.h1_text: str | None = None
        self.auto_delivery = False
        self.has_buy_button = False
        self.params: list[tuple[str, str]] = []
        self.payment_options: list[dict[str, str | None]] = []
        self.rating_big_text: str | None = None
        self.rating_summary_text: str | None = None
        self.notice_texts: list[str] = []

        self._in_json_ld = False
        self._json_ld_buf: list[str] = []
        self._in_title = False
        self._title_buf: list[str] = []
        self._in_h1 = False
        self._h1_buf: list[str] = []

        self._in_param_list_depth = 0
        self._in_param_item_depth = 0
        self._in_param_h5 = False
        self._param_h5_buf: list[str] = []
        self._in_param_val_depth = 0
        self._param_val_buf: list[str] = []
        self._cur_param_label: str | None = None

        self._in_method_select = False
        self._in_submit_btn = False
        self._submit_btn_buf: list[str] = []
        self._in_reviews_depth = 0
        self._in_rating_big = False
        self._rating_big_buf: list[str] = []
        self._in_rating_summary = False
        self._rating_summary_buf: list[str] = []
        self._in_alert_depth = 0
        self._alert_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        attrs = dict(attrs_list)
        cls = {tok for tok in (attrs.get("class") or "").split() if tok}
        if tag == "script" and (attrs.get("type") or "").lower() == "application/ld+json":
            self._in_json_ld = True
            self._json_ld_buf = []
            return
        if tag == "link" and (attrs.get("rel") or "").lower() == "alternate" and attrs.get("href"):
            self.alternate_urls.append(attrs["href"] or "")
        if attrs.get("data-offer") and self.data_offer is None:
            self.data_offer = attrs["data-offer"]
        if tag == "a" and "js-back-link" in cls and self.back_link_href is None:
            self.back_link_href = attrs.get("href")
        if tag == "title" and self.page_title is None:
            self._in_title = True
            self._title_buf = []
        if tag == "h1" and self.h1_text is None:
            self._in_h1 = True
            self._h1_buf = []
        if "offer-header-auto-dlv-label" in cls or "auto-dlv-icon" in cls:
            self.auto_delivery = True
        if tag == "select" and attrs.get("name") == "method":
            self._in_method_select = True
        elif self._in_method_select and tag == "option":
            self.payment_options.append(
                {
                    "value": attrs.get("value"),
                    "data_cy": attrs.get("data-cy"),
                    "data_unit": attrs.get("data-unit"),
                    "data_content": attrs.get("data-content"),
                }
            )
        if tag == "button" and (attrs.get("type") or "").lower() == "submit" and "disabled" not in attrs:
            self._in_submit_btn = True
            self._submit_btn_buf = []
        if tag == "div":
            if self._in_alert_depth > 0:
                self._in_alert_depth += 1
                self._alert_buf.append(" ")
            elif "alert" in cls or "page-error" in cls:
                self._in_alert_depth = 1
                self._alert_buf = []
        self._handle_param_start(tag, cls)
        self._handle_reviews_start(tag, attrs, cls)

    def _handle_param_start(self, tag: str, cls: set[str]) -> None:
        if tag == "div" and "param-list" in cls and self._in_param_list_depth == 0:
            self._in_param_list_depth = 1
            return
        if self._in_param_list_depth == 0:
            return
        if tag == "div":
            self._in_param_list_depth += 1
        if tag == "div" and "param-item" in cls and self._in_param_item_depth == 0:
            self._in_param_item_depth = 1
            self._cur_param_label = None
            return
        if self._in_param_item_depth > 0:
            if tag == "div":
                self._in_param_item_depth += 1
                if self._cur_param_label is not None and self._in_param_val_depth == 0:
                    self._in_param_val_depth = 1
                    self._param_val_buf = []
                elif self._in_param_val_depth > 0:
                    self._in_param_val_depth += 1
            elif tag == "h5":
                self._in_param_h5 = True
                self._param_h5_buf = []
            elif tag == "br" and self._in_param_val_depth > 0:
                self._param_val_buf.append("\n")

    def _handle_reviews_start(self, tag: str, attrs: dict[str, str | None], cls: set[str]) -> None:
        if tag == "div" and (attrs.get("id") == "reviews" or "review-list" in cls) and self._in_reviews_depth == 0:
            self._in_reviews_depth = 1
            return
        if self._in_reviews_depth == 0:
            return
        if tag == "div":
            self._in_reviews_depth += 1
            if "text-mini" in cls and "text-light" in cls and self.rating_summary_text is None:
                self._in_rating_summary = True
                self._rating_summary_buf = []
        if tag == "span" and "big" in cls and self.rating_big_text is None:
            self._in_rating_big = True
            self._rating_big_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_buf.append(data)
        if self._in_title:
            self._title_buf.append(data)
        if self._in_h1:
            self._h1_buf.append(data)
        if self._in_param_h5:
            self._param_h5_buf.append(data)
        if self._in_param_val_depth > 0:
            self._param_val_buf.append(data)
        if self._in_submit_btn:
            self._submit_btn_buf.append(data)
        if self._in_rating_big:
            self._rating_big_buf.append(data)
        if self._in_rating_summary:
            self._rating_summary_buf.append(data)
        if self._in_alert_depth > 0:
            self._alert_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._in_json_ld and tag == "script":
            self.json_ld.append("".join(self._json_ld_buf))
            self._in_json_ld = False
            self._json_ld_buf = []
        if self._in_title and tag == "title":
            self.page_title = R.flatten_text(html_lib.unescape("".join(self._title_buf)))
            self._in_title = False
        if self._in_h1 and tag == "h1":
            self.h1_text = R.flatten_text(html_lib.unescape("".join(self._h1_buf)))
            self._in_h1 = False
        if self._in_method_select and tag == "select":
            self._in_method_select = False
        if self._in_submit_btn and tag == "button":
            btn_txt = (R.flatten_text(html_lib.unescape("".join(self._submit_btn_buf))) or "").lower()
            if "купить" in btn_txt or "buy" in btn_txt:
                self.has_buy_button = True
            self._in_submit_btn = False
        if self._in_alert_depth > 0 and tag == "div":
            self._in_alert_depth -= 1
            if self._in_alert_depth == 0:
                note = R.flatten_text(html_lib.unescape("".join(self._alert_buf)))
                if note:
                    self.notice_texts.append(note)
                self._alert_buf = []
            else:
                self._alert_buf.append(" ")
        self._handle_param_end(tag)
        self._handle_reviews_end(tag)

    def _handle_param_end(self, tag: str) -> None:
        if self._in_param_h5 and tag == "h5":
            self._cur_param_label = R.flatten_text(html_lib.unescape("".join(self._param_h5_buf)))
            self._in_param_h5 = False
        if self._in_param_val_depth > 0 and tag == "div":
            self._in_param_val_depth -= 1
            if self._in_param_val_depth == 0 and self._cur_param_label:
                raw_val = html_lib.unescape("".join(self._param_val_buf)).strip()
                val = "\n".join(ln.strip() for ln in raw_val.splitlines() if ln.strip())
                if val:
                    self.params.append((self._cur_param_label, val))
                self._cur_param_label = None
                self._param_val_buf = []
        if self._in_param_item_depth > 0 and tag == "div":
            self._in_param_item_depth -= 1
        if self._in_param_list_depth > 0 and tag == "div":
            self._in_param_list_depth -= 1

    def _handle_reviews_end(self, tag: str) -> None:
        if self._in_rating_big and tag == "span":
            self.rating_big_text = R.flatten_text(html_lib.unescape("".join(self._rating_big_buf)))
            self._in_rating_big = False
        if self._in_rating_summary and tag == "div":
            self.rating_summary_text = R.flatten_text(html_lib.unescape("".join(self._rating_summary_buf)))
            self._in_rating_summary = False
        if self._in_reviews_depth > 0 and tag == "div":
            self._in_reviews_depth -= 1


def _extract_card_offer_identity(card_parser: _OfferCardParser) -> tuple[Literal["lots", "chips"], str] | None:
    from funpay_connector.parser import extract_offer_ref

    if card_parser.data_offer:
        m = _DATA_OFFER_RE.fullmatch(card_parser.data_offer.strip())
        if m:
            kind: Literal["lots", "chips"] = "chips" if m.group(1).lower() == "chip" else "lots"
            return kind, m.group(2)
    for alt in card_parser.alternate_urls:
        ref = extract_offer_ref(alt)
        if ref is not None:
            return ref
    return None


def _extract_payment_price(options: list[dict[str, str | None]]) -> tuple[float | None, float | None, str | None]:
    """Extract the lowest genuine buyer-payable price + currency from FunPay's payment select."""
    from funpay_connector.parser import parse_price_and_currency

    for opt in options:
        if (opt.get("value") or "").strip() == "0" and opt.get("data_content"):
            content = html_lib.unescape(opt["data_content"] or "")
            m = re.search(r'class="payment-value"[^>]*>(.*?)</span>', content, re.S)
            if m:
                parsed = parse_price_and_currency(m.group(1))
                if parsed[1] is not None:
                    return parsed
    rub_candidates: list[float] = []
    native_candidates: list[tuple[float, str]] = []
    for opt in options:
        content = html_lib.unescape(opt.get("data_content") or "")
        m = re.search(r'class="payment-value"[^>]*>(.*?)</span>', content, re.S)
        raw_val = m.group(1) if m else ""
        p_rub, p_nat, cur = parse_price_and_currency(raw_val, currency_hint=opt.get("data_cy") or opt.get("data_unit"))
        if p_rub is not None:
            rub_candidates.append(p_rub)
        elif p_nat is not None and cur is not None:
            native_candidates.append((p_nat, cur))
    if rub_candidates:
        best = min(rub_candidates)
        return best, best, "RUB"
    if native_candidates:
        # Never compare raw numeric amounts across different currencies: stay within the first displayed currency.
        primary_cur = native_candidates[0][1]
        same_cur = [amt for amt, cur in native_candidates if cur == primary_cur]
        return None, min(same_cur), primary_cur
    return None, None, None


def is_card_not_found(html_text: str) -> bool:
    """Detect explicit FunPay 404 / offer-not-found HTML pages."""
    card_parser = _OfferCardParser()
    card_parser.feed(html_text)
    card_parser.close()
    if card_parser.params or card_parser.payment_options or card_parser.data_offer:
        return False
    combined = " ".join(p for p in (card_parser.h1_text, card_parser.page_title, *card_parser.notice_texts) if p)
    return bool(_NOT_FOUND_RE.search(combined))


def parse_offer_card(
    html_text: str,
    *,
    requested_kind: Literal["lots", "chips"],
    requested_id: str,
) -> tuple[FunpayCardResponse, list[str]]:
    """Parse a FunPay offer card HTML page, verifying exact offer identity.

    Raises ``ValueError`` (mapped to ``ParserDriftError``, uncached) when the
    page carries no verifiable offer id or an id different from the requested one.
    """
    from funpay_connector.parser import (
        _ZERO_STOCK_RE,
        _extract_breadcrumbs,
        _infer_delivery_type,
        _parse_review_count,
        _parse_section_link,
        build_offer_url,
    )

    if not html_text or not html_text.strip():
        raise ValueError("empty HTML body on offer card")
    card_parser = _OfferCardParser()
    card_parser.feed(html_text)
    card_parser.close()

    returned = _extract_card_offer_identity(card_parser)
    if returned is None:
        raise ValueError("offer card lacks verifiable data-offer or canonical alternate offer id")
    ret_kind, ret_id = returned
    if ret_kind != requested_kind or ret_id != requested_id:
        raise ValueError(
            f"returned offer identity {ret_kind}:{ret_id} does not match requested {requested_kind}:{requested_id}"
        )

    game, category = _extract_breadcrumbs(card_parser.json_ld)
    section_type: Literal["lots", "chips"] | None = None
    section_id: int | None = None
    if parsed_sec := _parse_section_link(card_parser.back_link_href):
        section_type, section_id, _ = parsed_sec

    param_map: dict[str, str] = {}
    params_out: list[FunpayParamOut] = []
    for label, value in card_parser.params:
        key = label.strip().lower()
        if key in _IGNORED_PARAM_LABELS:
            continue
        params_out.append(FunpayParamOut(label=label, value=value))
        if key not in param_map:
            param_map[key] = value

    short_desc = param_map.get("краткое описание") or param_map.get("short description")
    game_param = param_map.get("название игры") or param_map.get("game")
    if not game and game_param:
        game = game_param
    description = param_map.get("подробное описание") or param_map.get("detailed description")
    offer_type = param_map.get("тип предложения") or param_map.get("offer type")
    raw_method = param_map.get("способ получения") or param_map.get("delivery method")
    region = param_map.get("регион") or param_map.get("region")
    server = param_map.get("сервер") or param_map.get("server")
    side = param_map.get("сторона") or param_map.get("side")
    stock_amount = param_map.get("наличие") or param_map.get("in stock")

    title = short_desc
    if not title:
        if requested_kind == "chips":
            parts = [p for p in (card_parser.h1_text or category, server, side) if p]
            title = " — ".join(parts) if parts else None
        elif card_parser.h1_text and card_parser.h1_text.lower() not in {"оформление заказа", "order"}:
            title = card_parser.h1_text
        elif game_param:
            title = game_param

    unit_label: str | None = None
    if requested_kind == "chips" and stock_amount and (m_u := _CHIPS_STOCK_UNIT_RE.match(stock_amount)):
        unit_label = f"1{m_u.group(1).lower()}"

    notices_joined = " ".join(card_parser.notice_texts)
    availability: Literal["active", "out_of_stock", "inactive", "unknown"] = "unknown"
    in_stock: bool | None = None
    if stock_amount and _ZERO_STOCK_RE.match(stock_amount):
        availability = "out_of_stock"
        in_stock = False
    elif notices_joined and _INACTIVE_RE.search(notices_joined):
        availability = "inactive"
        in_stock = False
    elif card_parser.has_buy_button:
        availability = "active"
        in_stock = True

    price_rub, price_native, currency = _extract_payment_price(card_parser.payment_options)
    old_price_rub: float | None = None
    warnings: list[str] = []
    if availability in {"out_of_stock", "inactive"}:
        price_rub = None
        price_native = None
        currency = None
        old_price_rub = None
        warnings.append(f"info: {availability}: FunPay offer is {availability}; price cleared")

    seller_rating = R.coerce_rating(card_parser.rating_big_text)
    seller_review_count = _parse_review_count(card_parser.rating_summary_text)
    delivery_type = _infer_delivery_type(raw_method, section_type=requested_kind, category=category, title=title)

    if currency is not None and currency != "RUB":
        warnings.append(f"info: non_rub_currency: FunPay quoted this offer in {currency}; price_rub left null")
    elif in_stock is True and price_rub is None and price_native is None:
        warnings.append("instock_no_price: offer appears active but no readable payment price was extracted")
    if title is None:
        warnings.append("title_missing: offer card has no readable title")

    card = FunpayCardResponse(
        status="success",
        offer_id=requested_id,
        offer_kind=requested_kind,
        title=title,
        description=description,
        price_rub=price_rub,
        price_native=price_native,
        currency=currency,
        old_price_rub=old_price_rub,
        unit_label=unit_label,
        game=game,
        category=category,
        section_id=section_id,
        section_type=section_type or requested_kind,
        offer_type=offer_type,
        delivery_type=delivery_type,
        auto_delivery=card_parser.auto_delivery,
        server=server,
        side=side,
        region=region,
        stock_amount=stock_amount,
        availability=availability,
        in_stock=in_stock,
        seller_rating=seller_rating,
        seller_review_count=seller_review_count,
        is_verified=None,
        params=params_out,
        url=build_offer_url(requested_kind, requested_id),
    )
    return card, warnings


# END_BLOCK_OFFER_CARD_PARSER
