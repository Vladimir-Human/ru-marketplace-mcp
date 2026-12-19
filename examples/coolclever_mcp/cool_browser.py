"""Read only visible CoolClever account UI. Never export the browser session."""

import re
import time
from urllib.parse import urlsplit

from cool_account import Luch, Offer, Product
from playwright.sync_api import TimeoutError as BrowserTimeout

BASE = "https://www.coolclever.ru"
DETAIL = re.compile(r"/history/[0-9]{1,64}")
REVEALED = re.compile(r"^Скрыть баланс", re.I)


class LoginRequired(Exception):
    """Sign-in expired, or an interactive check is required."""


class TemporarilyUnavailable(Exception):
    """Stop the whole pass on a refusal or a site outage."""


def parse_balance(label):
    match = re.fullmatch(
        r"Скрыть баланс:\s*([0-9]+(?:\s[0-9]{3})*)\s*(?:КеГЛ(?:ь|и|я|ей)?|КГЛ)",
        label,
        re.I,
    )
    if not match:
        raise ValueError
    return int("".join(match[1].split()))


def parse_luch(text, links):
    text = text.replace("ё", "е").split("ЛУЧ может быть больше")[0]
    if re.search(r"(?im)^ЛУЧ (?:не подключен|отключен)\s*$", text):
        return Luch(connected=False)
    if not re.search(r"(?im)^ЛУЧ подключен\s*$", text):
        raise ValueError

    def count(name):
        match = re.search(rf"(?im)^{name}:\s*([0-9]+)\s*$", text)
        if not match:
            raise ValueError
        return int(match[1])

    food, drinks = count("МясновЪ"), count("Отдохни")
    items = {}
    for href, title in links:
        sku = re.fullmatch(r"/catalog/product/[^/?#]+-([0-9]{8})/?", href)
        if sku and title.strip():
            items[sku[1]] = Product(sku=sku[1], name=title.strip().splitlines()[0])
    if len(items) != food + drinks:
        raise ValueError
    return Luch(connected=True, myasnov=food, otdohni=drinks, items=list(items.values()))


def parse_offers(links):
    offers = {}
    for href, text in links:
        code = re.fullmatch(r"/actions/([0-9]{1,9})/?", href)
        lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
        if not code or len(lines) < 3 or not re.search(r"\d{1,2} [а-яё]+", lines[1], re.I):
            continue
        try:
            offers[code[1]] = Offer(
                promotion_id=int(code[1]),
                category=lines[0],
                dates=lines[1],
                title=lines[2],
            )
        except ValueError:
            continue
    if not offers:
        raise ValueError
    return list(offers.values())


class Cabinet:
    def __init__(self, page):
        self.page = page
        self.last_visit = None
        page.set_default_timeout(12000)
        self.main = page.locator("main").first

    def check(self, path):
        url = urlsplit(self.page.url)
        if url.scheme != "https" or url.netloc != "www.coolclever.ru":
            raise LoginRequired
        if (
            url.path.startswith(("/login", "/auth", "/signin"))
            or self.page.get_by_text(
                re.compile(r"^(?:Войти|Вход по номеру телефона|Я не робот|Мне есть 18|Подтвердите, что вы не робот)$")
            ).first.is_visible()
        ):
            raise LoginRequired
        if url.path.rstrip("/") != path:
            raise ValueError

    def visit(self, path, ready):
        if path not in (
            "/profile",
            "/history",
            "/luch",
            "/actions/personal",
        ) and not DETAIL.fullmatch(path):
            raise ValueError
        if self.last_visit is not None:
            time.sleep(max(0, 3 - (time.monotonic() - self.last_visit)))
        self.last_visit = time.monotonic()
        response = self.page.goto(BASE + path, wait_until="domcontentloaded", timeout=35000)
        if response and response.status in (401, 403):
            raise LoginRequired
        if not response or response.status == 429 or response.status >= 500:
            raise TemporarilyUnavailable
        if response.status >= 400:
            raise ValueError
        try:
            ready.first.wait_for(state="visible")
        finally:
            self.check(path)

    def profile(self):
        self.visit("/profile", self.page.get_by_text("Выйти", exact=True).filter(visible=True))

    def balance(self):
        toggle = self.main.get_by_role("button", name=REVEALED)
        if not toggle.is_visible():
            self.main.get_by_role("button", name="Показать баланс", exact=True).press("Enter")
        toggle.wait_for(state="visible")
        self.check("/profile")
        return parse_balance(toggle.get_attribute("aria-label") or "")

    def _links(self, selector):
        return self.main.locator(selector).evaluate_all(
            "nodes => nodes.filter(a=>a.getClientRects().length).map(a=>[a.getAttribute('href'),a.innerText])"
        )

    def luch(self):
        self.visit(
            "/luch",
            self.main.get_by_text(re.compile(r"^ЛУЧ (?:(?:не )?подключ[её]н|отключ[её]н)$", re.I)),
        )
        if self.main.get_by_text(re.compile(r"^ЛУЧ подключ[её]н$", re.I)).first.is_visible():
            self.main.get_by_text(re.compile(r"^Отдохни:\s*\d+", re.I)).first.wait_for()
        links = self.main.evaluate("""main => {
            const cutoff = Array.from(main.querySelectorAll('*')).find(
                el => el.innerText?.trim() === 'ЛУЧ может быть больше');
            return Array.from(main.querySelectorAll('a[href^="/catalog/product/"]'))
                .filter(a => a.getClientRects().length && (!cutoff || a.compareDocumentPosition(cutoff) & 4))
                .map(a => [a.getAttribute('href'),a.innerText]);
        }""")
        return parse_luch(self.main.inner_text(), links)

    def scroll(self, selector):
        # Stop after two quiet intervals. Do not mark a truncated list complete.
        quiet = 0
        for _ in range(40):
            n = self.main.locator(selector).count()
            self.page.keyboard.press("End")
            try:
                self.page.wait_for_function(
                    "([s,n])=>document.querySelector('main')?.querySelectorAll(s).length>n",
                    arg=[selector, n],
                    timeout=1800,
                )
                quiet = 0
            except BrowserTimeout:
                quiet += 1
                if quiet == 2:
                    return
        raise ValueError

    def offers(self):
        selector = 'a[href^="/actions/"]'
        empty = self.main.get_by_text(re.compile(r"^(?:Персональных акций пока нет|Нет персональных акций)[.!]?$"))
        cards = self.main.locator(selector).filter(has_text=re.compile(r"\d{1,2}\s+[а-яё]+", re.I))
        self.visit("/actions/personal", cards.or_(empty))
        if empty.first.is_visible() and not cards.count():
            return []
        self.scroll(selector)
        self.check("/actions/personal")
        return parse_offers(self._links(selector))

    def history(self):
        selector = 'a[href^="/history/"]'
        empty = self.main.get_by_text(re.compile(r"Ваша история покупок пока пуста"))
        self.visit("/history", self.main.locator(selector).or_(empty))
        if empty.first.is_visible() and not self.main.locator(selector).count():
            return []
        self.scroll(selector)
        self.check("/history")
        paths = dict.fromkeys(href for href, text in self._links(selector) if DETAIL.fullmatch(href) and "Чек" in text)
        if not paths:
            raise ValueError
        return list(paths)

    def receipt(self, path):
        if not DETAIL.fullmatch(path):
            raise ValueError
        self.visit(path, self.main.get_by_text("Итого с учетом скидок", exact=True))
        return self.main.inner_text()
