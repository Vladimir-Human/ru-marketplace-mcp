"""Opt-in local reader. Login happens in a dedicated persistent Chromium profile."""

import argparse
import fcntl
import hashlib
import json
import os
import sys
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import cool_account as account
from cool_browser import BASE, DETAIL, Cabinet, LoginRequired, TemporarilyUnavailable
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright
from purchases import HISTORY, read_local
from receipt_import import _identity, parse_receipt, save

BATCH = 40


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def import_new(site, snapshot, history):
    paths = list(dict.fromkeys(site.history()))
    if any(not DETAIL.fullmatch(path) for path in paths):
        raise ValueError
    existing = Counter(fingerprint(_identity(row)) for row in read_local(history)["receipts"])
    # Rebuild missing entries if the local database was restored from an older copy.
    known = Counter(snapshot.seen.values())
    missing = {key for key, n in known.items() if existing[key] < n}
    if missing:
        snapshot.seen = {k: v for k, v in snapshot.seen.items() if v not in missing}
        known = Counter(snapshot.seen.values())
    pending = [p for p in paths if fingerprint(p) not in snapshot.seen]
    added = failed = 0
    for path in pending[:BATCH]:
        try:
            text = site.receipt(path)
            if len(text.encode()) > 1_048_576:
                raise ValueError
            receipt = parse_receipt("coolclever", text)
            key = fingerprint(_identity(receipt))
            # Match previously imported receipts one-for-one, including after a crash.
            added += int(save(receipt, history, occurrence=known[key] + 1))
            snapshot.seen[fingerprint(path)] = key
            known[key] += 1
        except (ValueError, BrowserError):
            failed += 1
    return account.ReceiptStats(
        listed=len(paths),
        added=added,
        failed=failed,
        pending=max(0, len(pending) - BATCH),
    )


def collect(site, cache, history):
    snapshot = account.read(cache)
    stamp = max(time.time_ns() // 1_000_000, (snapshot.attempted_at or 0) + 1)
    snapshot.attempted_at = stamp
    try:
        site.profile()
        snapshot.status = "ok"
        for key, fetch in (
            ("balance", site.balance),
            ("luch", site.luch),
            ("offers", site.offers),
            ("receipts", lambda: import_new(site, snapshot, history)),
        ):
            try:
                value = fetch()
                setattr(snapshot, key, value)
                if key == "receipts" and (value.failed or value.pending):
                    snapshot.status = "partial"
                    continue
                snapshot.updated_at[key] = stamp
            except (ValueError, BrowserError, OSError):
                snapshot.status = "partial"
    except LoginRequired:
        snapshot.status = "login_required"
    except (ValueError, BrowserError, OSError, TemporarilyUnavailable):
        snapshot.status = "unavailable"
    snapshot.store(cache)
    return snapshot


@contextmanager
def private_lock(folder):
    for path in (folder.parent, folder):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
            raise ValueError
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def browser_session(engine, folder, visible):
    return engine.chromium.launch_persistent_context(
        user_data_dir=folder,
        channel="chrome" if Path("/opt/google/chrome/chrome").is_file() else "chromium",
        headless=not visible,
        accept_downloads=False,
        locale="ru-RU",
        viewport={"width": 1360, "height": 900},
        chromium_sandbox=True,
    )


def refresh(login=False):
    cache = account.CACHE
    folder = cache.parent
    profile = folder / "browser"
    with private_lock(folder):
        old = account.read(cache)
        if not login and old.status in ("not_configured", "login_required"):
            return old
        if not login and not profile.exists():
            old.status = "login_required"
            old.attempted_at = time.time_ns() // 1_000_000
            old.store(cache)
            return old
        profile.mkdir(mode=0o700, exist_ok=True)
        if profile.is_symlink() or profile.stat().st_uid != os.getuid() or profile.stat().st_mode & 0o077:
            raise ValueError
        try:
            with sync_playwright() as engine:
                if login:
                    with browser_session(engine, profile, True) as ctx:
                        page = ctx.pages[0] if ctx.pages else ctx.new_page()
                        page.goto(
                            BASE + "/profile",
                            wait_until="domcontentloaded",
                            timeout=45000,
                        )
                        if not page.url.startswith(BASE + "/"):
                            raise ValueError
                        input(
                            "Одна история рассчитана на один аккаунт. Войди в него на сайте в открытом окне. "
                            "Оставь окно открытым и нажми Enter здесь. Не вводи сюда пароль или код. "
                        )
                # Re-open immediately to verify persistence, exactly as the next scheduled run will.
                with browser_session(engine, profile, False) as ctx:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    return collect(Cabinet(page), cache, HISTORY)
        except (BrowserError, EOFError):
            state = account.read(cache)
            state.status = "unavailable"
            state.attempted_at = time.time_ns() // 1_000_000
            state.store(cache)
            return state


def describe(snapshot):
    message = {
        "not_configured": "Сначала запусти login.",
        "login_required": "Вход или проверка сайта требуют твоего участия. Повтори login.",
        "unavailable": "Сайт или Chromium недоступен. Проверь установку Chromium и подключение.",
        "ok": "Копия кабинета обновлена.",
        "partial": "Часть данных не обновилась. Проверь status.",
    }[snapshot.status]
    if snapshot.status in ("ok", "partial"):
        stale = [part for part in account.PARTS if snapshot.updated_at.get(part) != snapshot.attempted_at]
        if stale:
            message += " Пропущены или загружены частично — " + ", ".join(stale) + "."
        if snapshot.receipts:
            message += f" Добавлено чеков за последнюю обработку — {snapshot.receipts.added}."
    print(message, file=sys.stderr)


def run(command):
    if command == "status":
        result = account.coolclever_account()
        summary = {k: result[k] for k in ("status", "attempted_at", "updated_at", "stale", "receipts")}
        print(json.dumps(summary, ensure_ascii=False, indent=2), file=sys.stderr)
        return 0
    state = refresh(login=command == "login")
    describe(state)
    return {"ok": 0, "partial": 2, "unavailable": 3}.get(state.status, 1)


def main(handler=run, extra=()):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("login", "sync", "status", *extra))
    command = parser.parse_args().command
    try:
        return handler(command)
    except BlockingIOError:
        print("Синхронизация уже запущена.", file=sys.stderr)
    except (OSError, ValueError, RuntimeError, BrowserError):
        print(
            "Проверь права на ~/.coolclever-mcp (0700), кэш, Chromium и доступ к сайту.",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
