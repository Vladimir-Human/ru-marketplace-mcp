"""Synthetic pages only. No access to a real browser profile or the network."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import cool_account as account
import cool_browser as browser
import cool_sync as sync
import purchases

CARD = """Чек № 123
Дата и время получения
04 апреля 2025
Адрес, не сохранять
Карта
0000000000
Состав заказа
Тестовый сок
1 шт
20 Р
15 Р
Информация о заказе
Стоимость заказа
20 Р
Скидка
5 Р
Начислено
+3 КГЛ
Итого с учетом скидок
15 Р"""


class Parsing(TestCase):
    def test_only_label_on_revealed_button_is_balance(self):
        self.assertEqual(browser.parse_balance("Скрыть баланс: 1\xa0231 КеГЛь"), 1231)
        self.assertEqual(browser.parse_balance("Скрыть баланс: 0 КеГЛей"), 0)
        for text in ("Показать баланс", "Ещё 100 ₽ до 500 КеГЛей", "+ 70 КеГЛей"):
            with self.assertRaises(ValueError):
                browser.parse_balance(text)

    def test_counts_must_reconcile(self):
        text = "ЛУЧ подключен\nМясновЪ: 1\nОтдохни: 0\nПродуктов добавлено\n1 из 10"
        with self.assertRaises(ValueError):
            browser.parse_luch(text, [])
        item = [("/catalog/product/sok-10000001", "Сок")]
        self.assertEqual(browser.parse_luch(text, item * 2).items[0].name, "Сок")
        self.assertFalse(browser.parse_luch("ЛУЧ не подключён", []).connected)

    def test_offers_no_external_urls_description_or_codes(self):
        label = "Подарок\n2 мая – 4 мая\nСок\nМоя секретная строка"
        cards = [
            ("/actions/123", label),
            ("/actions/456", "Подарок\n4 мая\nABC12345"),
            ("/actions/457", "Подарок\n4 мая\n12345678"),
            ("/actions/458", "Подарок\n4 мая\nСкидка ABCDE-12345"),
            ("https://other.invalid/actions/999", label),
            ("/actions/555", "Подарок\n3 мая\nВаш промокод ABC"),
        ]
        promotions = browser.parse_offers(cards)
        self.assertEqual(len(promotions), 1)
        self.assertEqual(promotions[0].title, "Сок")
        self.assertNotIn("секрет", str(promotions))
        with self.assertRaises(ValueError):
            browser.parse_offers([])


class Shelf:
    """Fake browser methods exercise synchronization independently of UI timing."""

    ids = ("/history/123", "/history/456")

    def profile(self):
        pass

    def balance(self):
        return 123

    def luch(self):
        return browser.parse_luch("ЛУЧ не подключен", [])

    def offers(self):
        return browser.parse_offers([("/actions/222", "Скидка\n5 мая\nЯблоки")])

    def history(self):
        return self.ids

    def receipt(self, path):
        return CARD


class Sync(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.history = self.root / "purchases.json"
        self.cache = self.root / "account.json"
        self.site = Shelf()

    def refresh(self):
        return sync.collect(self.site, self.cache, self.history)

    def test_repeat_same_basket_distinct_receipts_and_atomic_dedup(self):
        first = self.refresh()
        self.assertEqual(first.status, "ok")
        self.assertEqual(first.receipts.added, 2)
        self.assertEqual(len(purchases.read_local(self.history)["receipts"]), 2)
        with patch.object(self.site, "receipt", side_effect=AssertionError) as detail:
            self.assertEqual(self.refresh().receipts.added, 0)
            detail.assert_not_called()
        self.cache.unlink()
        self.assertEqual(self.refresh().receipts.added, 0)
        for path in [self.cache, self.history]:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            for secret in ("/history/", "Адрес", "0000000000"):
                self.assertNotIn(secret, path.read_text())

    def test_partial_retries_and_expiry(self):
        self.refresh()
        self.site.ids = ["/history/789"]
        with (
            patch.object(self.site, "receipt", return_value="bad"),
            patch.object(self.site, "balance", side_effect=ValueError),
        ):
            partial = self.refresh()
        self.assertEqual(partial.status, "partial")
        self.assertEqual(partial.balance, 123)
        self.assertEqual(partial.receipts.failed, 1)
        self.assertEqual(self.refresh().receipts.added, 1)
        with patch.object(self.site, "profile", side_effect=browser.LoginRequired):
            self.assertEqual(self.refresh().status, "login_required")
        with patch.object(account, "CACHE", self.cache):
            view = account.coolclever_account()
            self.assertTrue(view["stale"]["balance"])
            self.assertNotIn("seen", view)
            self.assertEqual(view["balance"], 123)
            self.assertNotIn("offers", account.coolclever_account("balance"))

    def test_temporary_refusal_stops_pass_and_recovers(self):
        self.refresh()
        with (
            patch.object(self.site, "luch", side_effect=browser.TemporarilyUnavailable),
            patch.object(self.site, "offers") as offers,
        ):
            self.assertEqual(self.refresh().status, "unavailable")
            offers.assert_not_called()
        with patch.object(account, "CACHE", self.cache):
            status = account.coolclever_account("status")
            self.assertNotIn("balance", status)
            self.assertTrue(status["stale"]["balance"])
            self.assertEqual(self.refresh().status, "ok")
            self.assertFalse(account.coolclever_account("status")["stale"]["balance"])

    def test_missing_profile_requires_login(self):
        folder = self.root / "coolclever"
        folder.mkdir(mode=0o700)
        self.cache = folder / "account.json"
        self.refresh()
        with (
            patch.object(account, "CACHE", self.cache),
            patch.object(sync, "sync_playwright") as engine,
        ):
            self.assertEqual(sync.refresh().status, "login_required")
            self.assertEqual(sync.refresh().balance, 123)
            engine.assert_not_called()
        with (
            sync.private_lock(folder),
            self.assertRaises(BlockingIOError),
            sync.private_lock(folder),
        ):
            self.fail("concurrent use")

    def test_pending_batch_and_old_database(self):
        with patch.object(sync, "BATCH", 1):
            initial = self.refresh()
            self.assertEqual((initial.status, initial.receipts.pending), ("partial", 1))
            self.assertEqual(self.refresh().receipts.added, 1)
            self.assertEqual(self.refresh().receipts.added, 0)
        self.history.unlink()
        self.assertEqual(self.refresh().receipts.added, 2)
        with patch.object(account, "CACHE", self.cache):
            cached = account.read(self.cache)
            cached.attempted_at -= 8_000_000
            cached.updated_at["balance"] = cached.attempted_at
            cached.store(self.cache)
            self.assertTrue(account.coolclever_account("balance")["stale"]["balance"])

    def test_login_closes_then_reuses_only_dedicated_profile(self):
        folder = self.root / "coolclever"
        cache = folder / "account.json"
        with (
            patch.object(account, "CACHE", cache),
            patch.object(sync, "HISTORY", self.history),
            patch.object(sync, "sync_playwright"),
            patch.object(sync, "browser_session") as sessions,
            patch("builtins.input", return_value=""),
            patch.object(sync, "Cabinet", return_value=self.site),
        ):
            page = sessions.return_value.__enter__.return_value.pages[0]
            page.url = browser.BASE + "/profile"
            self.assertEqual(sync.refresh(login=True).status, "ok")
            self.assertEqual(sync.refresh().status, "ok")
            self.assertEqual([c.args[2] for c in sessions.call_args_list], [True, False, False])
            self.assertEqual({c.args[1] for c in sessions.call_args_list}, {folder / "browser"})
            self.assertEqual(sessions.return_value.__exit__.call_count, 3)

    def test_corrupt_cache_and_symlink(self):
        with patch.object(account, "CACHE", self.cache):
            self.assertEqual(account.coolclever_account()["status"], "not_configured")
            self.cache.write_text(json.dumps({"unexpected": "invalid"}))
            with self.assertRaises(ValueError):
                account.coolclever_account()
            self.cache.unlink()
            self.cache.symlink_to(self.history)
            with self.assertRaises(ValueError):
                account.coolclever_account()


class BrowserSimulation(TestCase):
    def test_rendered_pages(self):
        """Intercept all traffic in a temporary profile. No site, account or credentials."""
        from html import escape
        from urllib.parse import urlsplit

        from playwright.sync_api import sync_playwright

        pages = {
            "/profile": """<p>Выйти</p><article><h2>Мои КеГЛи</h2>
                <button aria-label="Показать баланс" onkeydown="if(event.key==='Enter') this.setAttribute('aria-label','Скрыть баланс: 42 КеГЛя')"></button>
                Подарим ещё 500 КеГЛей</article>""",
            "/luch": """<div>ЛУЧ подключен</div><div>МясновЪ: 1</div><div>Отдохни: 0</div>
                <a href="/catalog/product/sok-10000001">Сок</a>
                <h3>ЛУЧ может быть больше</h3>
                <a href="/catalog/product/yabloki-10000002">Яблоки</a>""",
            "/actions/personal": """<a href="/actions/123"><div>Скидка</div><div>2 мая – 4 мая</div><div>Сок</div><div>Описание</div></a>""",
            "/history": '<a href="/history/123">Чек № 123</a><a href="/history/123?bad">Чек № 123</a>',
            "/history/123": "".join(f"<div>{escape(line)}</div>" for line in CARD.splitlines()),
        }
        with TemporaryDirectory() as tmp, sync_playwright() as engine:
            root = Path(tmp)
            if not Path("/opt/google/chrome/chrome").is_file() and not Path(engine.chromium.executable_path).exists():
                self.skipTest("Optional browser absent")
            with sync.browser_session(engine, root / "browser", False) as context:

                def stub(route):
                    url = urlsplit(route.request.url)
                    if url.netloc != "www.coolclever.ru" or url.path not in pages:
                        route.abort()
                        return
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body="<main>" + pages[url.path] + "</main>",
                    )

                context.route("**/*", stub)
                site = browser.Cabinet(context.new_page())
                snapshot = sync.collect(site, root / "account.json", root / "purchases.json")
                self.assertEqual(snapshot.status, "ok", snapshot.updated_at)
                self.assertEqual(snapshot.balance, 42)
                self.assertEqual(snapshot.receipts.added, 1)
                self.assertEqual(snapshot.offers[0].promotion_id, 123)
                self.assertEqual(snapshot.luch.items[0].name, "Сок")
                with self.assertRaises(ValueError):
                    site.receipt("//other.invalid/history/333")
                pages["/profile"] = "<div>Выйти</div><p>Войти</p>"
                with self.assertRaises(browser.LoginRequired):
                    site.profile()
