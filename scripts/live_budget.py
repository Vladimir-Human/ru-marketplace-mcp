#!/usr/bin/env python3
"""Count every outgoing marketplace request against the owner's live-run budget.

The budget is 40 requests per run and 8 per marketplace, with at least 3 s
between two requests to the same marketplace. It was breached once because
Ozon's Tier-1 curl runs in a child process, out of reach of an in-process HTTP
hook; that is why this module hooks the parent's hand-off point as well as the
transports, and why ``install()`` refuses to continue when a hook point has
moved instead of silently counting nothing.

Limits come from ``LIVE_BUDGET_TOTAL``, ``LIVE_BUDGET_PER_SOURCE`` and
``LIVE_BUDGET_GAP_S``. Only stricter or equal limits may be installed.
The ledger lives in memory, or in the JSON file named by
``LIVE_BUDGET_LEDGER`` (atomic replace), so several ``live_check.py`` commands
share one run. Two processes share one file too (``pytest -m live`` next to
``live_check.py``), so the file is read and written under a lock file next to
it. Loopback requests (the local Chrome CDP endpoint) are not counted.

A request over either cap raises ``BudgetExhausted`` before it is sent. A
request that comes too soon after the previous one to the same marketplace
sleeps out the rest of the gap first. Every counted request prints one line to
stderr: ``[req n/40] ozon 3/8 httpx https://...``.

A marketplace that refused with its own pause (``retry_after_s``) gets no
request until that pause has passed, across runs and processes: the pause is
kept next to the ledger (``.live-budget-pauses.json``), which ``reset`` does
not archive, and a request before its end raises ``PauseActive``.

START_MODULE_CONTRACT
PURPOSE: Enforce the owner's live-run request budget across every transport a connector uses.
SCOPE: Env limits, grouped ledger (memory/file, atomic, cross-process lock), durable pauses, reservation/gap, transport hooks, install/uninstall.
DEPENDS: stdlib asyncio,contextlib,datetime,fractions,ipaddress,json,math,os,re,sys,tempfile,threading,time,urllib.parse; httpx, curl_cffi, Playwright, mcp_core.transport.chrome_cdp and providers, ozon_connector.server at install time.
LINKS: M-LIVE-BUDGET, M-PROVIDERS, R-LIVE-BUDGET, R-LIVE-PAUSE, R-TRANSPORT, R-BROWSER-PROVIDER, R-BROWSER-BRIDGE.
START_MODULE_MAP
  BudgetExhausted      raised before a request over the total or per-source cap
  PauseActive          raised before a request to a marketplace whose own pause has not passed
  REFUSED_PREFIX       start of the stderr line a refused request prints
  Ledger               in-memory or JSON-file request ledger
  Budget               enforce caps at booking and recheck shared pauses after a gap wait
  source_group         marketplace group for a host
  retry_after          the (code, seconds) pause a tool error asks for
  _pause_deadline      retain an exact integer or round a fractional deadline only toward the future
  _utc                 label a deadline in UTC or Unix seconds without limiting the pause
  is_loopback          local CDP hosts that are not counted
  _fetch_url           charge explicit browser fetches to the page origin or the named API host
  _window_open_url     the URL a window.open() evaluation would load
  _install_chrome_cdp  charge entry, subsequent navigation within the owned page, fetches and popups
  _ledger_lock         the cross-process lock around the ledger file
  _install_browser_providers  charge isolated navigation and catalog reader calls; refuse unmetered providers
  install              reject unsafe limits before wrapping any hook; fail loudly on a missing hook
  uninstall            restore the wrapped methods
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import ipaddress
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_TOTAL = 40
DEFAULT_PER_SOURCE = 8
DEFAULT_GAP_S = 3.0

# The cross-process lock around the ledger file: how often to retry, how long
# to wait before giving up, and when a lock file counts as abandoned.
LOCK_RETRY_S = 0.05
LOCK_TIMEOUT_S = 10.0
LOCK_STALE_S = 60.0

# Marketplace host groups. A request is charged to the group whose suffix it
# matches, so card and content CDNs count against the same marketplace.
GROUPS: dict[str, tuple[str, ...]] = {
    "wildberries": ("wb.ru", "wildberries.ru", "wbbasket.ru", "wbcontent.net", "wbstatic.net"),
    "ozon": ("ozon.ru", "ozone.ru", "ozon.com"),
    "lavka": ("lavka.yandex.ru",),
    "yandex_eda": ("eda.yandex.ru",),
    "yandex": ("yandex.ru", "ya.ru", "yandex.net"),
    "detmir": ("detmir.ru",),
    "avito": ("avito.ru", "avito.st"),
    "taobao": ("taobao.com", "tmall.com"),
    "megamarket": ("megamarket.ru", "sbermegamarket.ru"),
    "lamoda": ("lamoda.ru",),
    "dns": ("dns-shop.ru",),
    "citilink": ("citilink.ru",),
    "aliexpress": ("aliexpress.ru", "aliexpress.com"),
    "cian": ("cian.ru",),
    "regard": ("regard.ru",),
    "compday": ("compday.ru",),
    "bit28": ("28bit.ru",),
    "mvideo": ("mvideo.ru",),
    "eldorado": ("eldorado.ru",),
    "priceru": ("price.ru",),
    "youla": ("youla.ru",),
    "kns": ("kns.ru",),
    "nix": ("nix.ru",),
    "onlinetrade": ("onlinetrade.ru",),
    "vkusvill": ("vkusvill.ru",),
    "globus": ("globus.ru",),
    "magnit": ("magnit.ru",),
    "lenta": ("lenta.com",),
    "auchan": ("auchan.ru",),
    "metro": ("metro-cc.ru",),
    "pyaterochka": ("5ka.ru",),
    "perekrestok": ("perekrestok.ru",),
    "av": ("av.ru",),
    "dixy": ("dixy.ru",),
    "uteka": ("uteka.ru",),
    "zdravcity": ("zdravcity.ru",),
    "eapteka": ("eapteka.ru",),
    "apteka": ("apteka.ru",),
    "chitaigorod": ("chitai-gorod.ru",),
    "petrovich": ("petrovich.ru",),
    "vseinstrumenti": ("vseinstrumenti.ru",),
    "goldapple": ("goldapple.ru",),
    "domlenta": ("domlenta.ru",),
    "baucenter": ("baucenter.ru",),
    "maxidom": ("maxidom.ru",),
    "lemanapro": ("lemanapro.ru",),
    "plati": ("plati.market", "plati.ru", "digiseller.ru", "digiseller.com"),
    "ggsel": ("ggsel.net", "ggsel.com"),
    "wmcentre": ("wmcentre.net", "wmcentre.su"),
    "funpay": ("funpay.com",),
    "playerok": ("playerok.com",),
}

_MISSING = object()
# The audit reads this line from the child's stderr log: a connector reports
# the refusal as its own transport error, so the line is the only sign of it.
REFUSED_PREFIX = "[refused] "


class BudgetExhausted(RuntimeError):
    """The next request would exceed the total or per-marketplace cap."""


class PauseActive(BudgetExhausted):
    """The marketplace asked for a pause (its retry_after_s) that has not passed yet."""


def is_loopback(host: str | None) -> bool:
    """True for the local CDP endpoint and other loopback hosts."""
    if host is None or not host:
        return True
    name = host.strip("[]").lower().rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def source_group(host: str) -> str:
    """The marketplace group a host belongs to, or its registrable-ish suffix."""
    name = host.lower().rstrip(".")
    for group, suffixes in GROUPS.items():
        if any(name == suffix or name.endswith("." + suffix) for suffix in suffixes):
            return group
    labels = name.split(".")
    return ".".join(labels[-2:]) if len(labels) >= 2 else name


def _env_number(name: str, default: int | float, cast: Callable[[str], int | float]) -> int | float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = cast(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {raw!r}")
    return value


# START_BLOCK_PAUSE_TIMES


def _valid_delay(value: object) -> bool:
    if isinstance(value, int):
        return not isinstance(value, bool) and value > 0
    return isinstance(value, float) and math.isfinite(value) and value > 0


def retry_after(payload: Any) -> tuple[str, int | float] | None:
    """A tool error's own pause as (error code, seconds), or None when it asks for none."""
    if not isinstance(payload, dict):
        return None
    seconds = payload.get("retry_after_s")
    if not _valid_delay(seconds):
        return None
    code = payload.get("error")
    return (code if isinstance(code, str) and code else "error"), seconds


# START_CONTRACT: _pause_deadline
# PURPOSE: No positive delay may be lost to float conversion or rounding.
# INPUTS: Clock reading and validated positive seconds.
# OUTPUTS: Numeric JSON deadline, never earlier than the exact sum.
# SIDE_EFFECTS: None.
# END_CONTRACT
def _pause_deadline(now: float, seconds: int | float) -> int | float:
    exact = Fraction(now) + Fraction(seconds)
    # From 2**52 seconds on, floats cannot carry a fraction of a second.
    # Keep integer deadlines exact, even beyond the range of a float.
    if exact.denominator == 1 or exact >= 2**52:
        return math.ceil(exact)
    rounded = float(exact)
    return math.nextafter(rounded, math.inf) if rounded < exact else rounded


def _utc(timestamp: int | float, *, precise: bool = False) -> str:
    try:
        instant = dt.datetime.fromtimestamp(timestamp, dt.UTC)
        if not precise:
            return instant.strftime("%Y-%m-%d %H:%M:%S")
        # A calendar rounded to microseconds must not announce an earlier retry.
        if instant.timestamp() < timestamp:
            instant += dt.timedelta(microseconds=1)
        return instant.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")
    except (OSError, OverflowError, ValueError):
        return f"Unix timestamp {timestamp} s"


# END_BLOCK_PAUSE_TIMES


class Ledger:
    """Request entries shared by every budget install in one live run."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._entries: list[dict[str, Any]] = []
        self._pauses: dict[str, dict[str, Any]] = {}

    @property
    def pause_path(self) -> Path | None:
        """Where marketplace pauses live: next to the ledger, outside what ``reset`` archives."""
        return None if self.path is None else self.path.with_name(f"{self.path.stem}-pauses{self.path.suffix}")

    def load_pauses(self) -> dict[str, dict[str, Any]]:
        path = self.pause_path
        if path is None:
            return dict(self._pauses)
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        pauses = data.get("pauses") if isinstance(data, dict) else None
        if not isinstance(pauses, dict):
            raise ValueError(f"{path} is not a live-budget pause file: no pauses object")
        return pauses

    def save_pauses(self, pauses: dict[str, dict[str, Any]]) -> None:
        path = self.pause_path
        if path is None:
            self._pauses = dict(pauses)
            return
        _write_atomically(path, {"pauses": pauses})

    def load(self) -> list[dict[str, Any]]:
        if self.path is None:
            return list(self._entries)
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError(f"{self.path} is not a live-budget ledger: no entries list")
        return entries

    def save(self, entries: list[dict[str, Any]]) -> None:
        """Replace the ledger atomically so a crashed run cannot leave half a file."""
        if self.path is None:
            self._entries = list(entries)
            return
        _write_atomically(self.path, {"entries": entries})


def _write_atomically(path: Path, payload: dict[str, Any]) -> None:
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=1)
            stream.write("\n")
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _lock_is_stale(lock_path: Path) -> bool:
    """True when a lock file is older than a minute: its owner is gone."""
    try:
        age = time.time() - lock_path.stat().st_mtime
    except OSError:
        return False
    return age > LOCK_STALE_S


@contextlib.contextmanager
def _ledger_lock(path: Path | None) -> Iterator[None]:
    """Hold the cross-process lock on the ledger while it is read and written.

    The ledger is a read-modify-write: two processes that read it at the same
    time both append and the second save drops the first one's bookings. The
    lock file is created exclusively next to the ledger, so only one process
    can be inside the critical section; the holder releases it in ``finally``,
    and a lock older than a minute is treated as abandoned and removed.

    ``None`` means the ledger lives in memory, where no other process can see
    it and no lock is needed.
    """
    if path is None:
        yield
        return
    lock_path = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    tried_recovery = False
    while True:
        try:
            handle = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except (FileExistsError, PermissionError) as busy:
            # Windows answers PermissionError, not FileExistsError, while another
            # process is deleting the lock file (CI, 2026-11-17): busy, try again.
            if not tried_recovery and _lock_is_stale(lock_path):
                # A persistent stale name must not skip the deadline or cause repeated removals.
                tried_recovery = True
                try:
                    os.unlink(lock_path)
                except FileNotFoundError:
                    pass  # A competing process removed it; still require an exclusive open.
                except OSError as exc:
                    raise BudgetExhausted(f"cannot release stale live budget lock: {type(exc).__name__}") from exc
                continue
            if time.monotonic() >= deadline:
                raise BudgetExhausted(
                    f"live budget ledger is locked by another run: {lock_path} "
                    f"(waited {int(LOCK_TIMEOUT_S)} s; the lock is removed after {int(LOCK_STALE_S)} s; "
                    f"last error: {type(busy).__name__})"
                ) from busy
            time.sleep(LOCK_RETRY_S)
            continue
        break
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(f"{os.getpid()}\n")
        yield
    finally:
        with contextlib.suppress(OSError):
            os.unlink(lock_path)


class Budget:
    """The caps, the ledger and the gaps between requests."""

    def __init__(
        self,
        total: int,
        per_source: int,
        gap_s: float,
        ledger: Ledger,
        *,
        clock: Callable[[], float] = time.time,
        sleep_sync: Callable[[float], None] = time.sleep,
        sleep_async: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.total = total
        self.per_source = per_source
        self.gap_s = gap_s
        self.ledger = ledger
        self._clock = clock
        self._sleep_sync = sleep_sync
        self._sleep_async = sleep_async
        self._lock = threading.Lock()
        self.refused: list[str] = []
        self.paused: list[str] = []

    def pause(self, group: str) -> dict[str, Any] | None:
        """The marketplace's own pause that has not passed yet, if any."""
        with self._lock, _ledger_lock(self.ledger.path):
            pause = self.ledger.load_pauses().get(group)
        if isinstance(pause, dict) and pause.get("until", 0.0) > self._clock():
            return pause
        return None

    def note_pause(self, group: str, retry_after_s: int | float, code: str) -> None:
        """Remember a marketplace's own pause, so no request goes there before it ends."""
        if not _valid_delay(retry_after_s):
            return
        with self._lock, _ledger_lock(self.ledger.path):
            pauses = self.ledger.load_pauses()
            now = self._clock()
            until = _pause_deadline(now, retry_after_s)
            if pauses.get(group, {}).get("until", 0.0) >= until:
                return
            pauses[group] = {
                "until": until,
                "until_utc": _utc(until, precise=True),
                "since_utc": _utc(now, precise=True),
                "code": code,
                "retry_after_s": retry_after_s,
            }
            self.ledger.save_pauses(pauses)

    @classmethod
    def from_env(cls, ledger_path: Path | None = None) -> Budget:
        """Build a budget from the documented environment variables."""
        total = int(_env_number("LIVE_BUDGET_TOTAL", DEFAULT_TOTAL, int))
        per_source = int(_env_number("LIVE_BUDGET_PER_SOURCE", DEFAULT_PER_SOURCE, int))
        gap_s = float(_env_number("LIVE_BUDGET_GAP_S", DEFAULT_GAP_S, float))
        if ledger_path is None:
            configured = os.environ.get("LIVE_BUDGET_LEDGER")
            ledger_path = Path(configured) if configured else None
        return cls(total, per_source, gap_s, Ledger(ledger_path))

    def reserve(self, kind: str, url: str) -> float:
        """Book one request and return how long the caller must wait first.

        Raises ``BudgetExhausted`` before booking when the request is over a
        cap, and ``PauseActive`` while the marketplace's own pause runs. The booking time already includes a concurrent caller's gap, so
        two coroutines cannot both fire at the previous request's timestamp.
        The whole read-check-append-save runs under the ledger lock, so a
        second process cannot lose this booking by saving over it.
        """
        host = urlsplit(url).hostname
        if is_loopback(host):
            return 0.0
        group = source_group(host or "")
        refusal = ""
        paused = False
        now = at = 0.0
        number = count = 0
        with self._lock, _ledger_lock(self.ledger.path):
            entries = self.ledger.load()
            mine = [entry for entry in entries if entry.get("group") == group]
            pause = self.ledger.load_pauses().get(group)
            if isinstance(pause, dict) and pause.get("until", 0.0) > self._clock():
                paused = True
                refusal = self._pause_reason(group, pause)
            elif len(entries) >= self.total:
                refusal = f"live budget exhausted: {len(entries)}/{self.total} total (a new run starts after `python scripts/live_check.py reset`)"
            elif len(mine) >= self.per_source:
                refusal = f"live budget exhausted for {group}: {len(mine)}/{self.per_source} requests (a new run starts after `python scripts/live_check.py reset`)"
            else:
                now = self._clock()
                last = max((float(entry.get("t", 0.0)) for entry in mine), default=0.0)
                at = max(now, last + self.gap_s)
                entries.append(
                    {
                        "t": at,
                        "utc": _utc(at),
                        "group": group,
                        "kind": kind,
                        "url": url[:160],
                    }
                )
                self.ledger.save(entries)
                number = len(entries)
                count = len(mine) + 1
        if refusal:
            # A connector maps the refusal to its own transport error, so a
            # selfcheck row reads transport_down; this line and the ledger
            # summary are where the operator sees that the budget said no.
            (self.paused if paused else self.refused).append(group)
            print(f"{REFUSED_PREFIX}{group} {kind} {url[:160]}: {refusal}", file=sys.stderr)
            sys.stderr.flush()
            raise (PauseActive if paused else BudgetExhausted)(refusal)
        print(f"[req {number}/{self.total}] {group} {count}/{self.per_source} {kind} {url[:160]}", file=sys.stderr)
        sys.stderr.flush()
        return at - now

    @staticmethod
    def _pause_reason(group: str, pause: dict[str, Any]) -> str:
        return (
            f"{group} answered {pause.get('code')} with retry_after_s {pause.get('retry_after_s')} "
            f"at {pause.get('since_utc')} UTC: no request before {pause.get('until_utc')} UTC"
        )

    def _after_gap(self, kind: str, url: str) -> None:
        # A sibling may have received a refusal after this slot was booked. Never refund or rebook it.
        group = source_group(urlsplit(url).hostname or "")
        if pause := self.pause(group):
            reason = self._pause_reason(group, pause)
            self.paused.append(group)
            print(f"{REFUSED_PREFIX}{group} {kind} {url[:160]}: {reason}", file=sys.stderr, flush=True)
            raise PauseActive(reason)

    def reserve_sync(self, kind: str, url: str) -> None:
        wait = self.reserve(kind, url)
        if wait > 0:
            self._sleep_sync(wait)
            self._after_gap(kind, url)

    async def reserve_async(self, kind: str, url: str) -> None:
        wait = self.reserve(kind, url)
        if wait > 0:
            await self._sleep_async(wait)
            self._after_gap(kind, url)


class _Installation:
    def __init__(self, budget: Budget, restores: list[tuple[Any, str, Any, Any]]) -> None:
        self.budget = budget
        self.restores = restores


_installation: _Installation | None = None


def _hook(owner: Any, attribute: str, label: str) -> Any:
    """Read one hook point, failing loudly instead of silently under-counting."""
    original = getattr(owner, attribute, _MISSING)
    if original is _MISSING:
        raise AttributeError(
            f"live budget hook point {label} is missing; the code was renamed or removed, "
            "so requests would no longer be counted"
        )
    return original


def _replace(
    owner: Any,
    attribute: str,
    wrapper: Any,
    restores: list[tuple[Any, str, Any, Any]],
    label: str,
) -> None:
    original = _hook(owner, attribute, label)
    setattr(owner, attribute, wrapper)
    restores.append((owner, attribute, original, wrapper))


def _restore(restores: list[tuple[Any, str, Any, Any]]) -> None:
    """Put the originals back, unless something else replaced our wrapper since."""
    for owner, attribute, original, wrapper in reversed(restores):
        if getattr(owner, attribute, None) is wrapper:
            setattr(owner, attribute, original)


def _url_text(url: Any) -> str:
    return url if isinstance(url, str) else str(url)


_YANDEX_EDA_ORIGIN = "https://eda.yandex.ru"
_YANDEX_EDA_CARD_PATH = "/api/v2/menu/product?auto_translate=false"
_YANDEX_EDA_CARD_POST = (
    "\n    try {\n"
    f"        const resp = await fetch('{_YANDEX_EDA_CARD_PATH}', {{\n"
    "            method: 'POST',\n"
    "            credentials: 'same-origin',"
)


def _fetch_url(expression: Any, arg: Any, page: Any) -> str | None:
    """Resolve a shipped fetch argument, or the generated Yandex Eda card POST."""
    js = str(expression)
    if "fetch(" not in js:
        return None
    if isinstance(arg, (dict, list, tuple)):
        # AV and Dixy use {url: path}; Gold Apple and Petrovich use [target, cap, wait].
        # Book new shapes by host only, never a search term or product id.
        target = arg.get("url") if isinstance(arg, dict) else arg[0] if arg else None
        if not isinstance(target, str) or "\\" in target or target.startswith("//"):
            raise BudgetExhausted("ambiguous in-page fetch target")
        if target.startswith("/"):
            return _provider_origin(getattr(page, "url", ""))
        if not target.lower().startswith(("https://", "http://")) or not urlsplit(target).hostname:
            raise BudgetExhausted("missing in-page fetch host")
        return target if isinstance(arg, dict) else _provider_origin(target)
    # render_json passes this extractor without an arg. Only recognize the
    # generator's known same-origin POST, not arbitrary relative fetches. Book
    # before evaluation even if the extractor may return early on a challenge.
    if (
        arg is None
        and js.lstrip().startswith("async () => {\n    const pageUrl = ")
        and _YANDEX_EDA_CARD_POST in js
        and getattr(page, "url", "").startswith(_YANDEX_EDA_ORIGIN + "/")
    ):
        return _YANDEX_EDA_ORIGIN + _YANDEX_EDA_CARD_PATH
    return None


# The URL a `window.open(...)` call would load: the first argument, when it is
# a JSON string literal. Anything else (a variable, a template, a number) is
# not a URL this hook can read.
_WINDOW_OPEN = re.compile(r"window\.open\(\s*(\"(?:[^\"\\]|\\.)*\")")


def _window_open_url(expression: Any) -> str | None:
    """The URL a ``window.open(...)`` evaluation would load, when it names one.

    The opener AliExpress builds is ``window.open(<json url>, '_blank')``, so
    the URL is read as a JSON string literal instead of by hand. A URL that is
    not http(s) is ignored: it is not a marketplace request.
    """
    match = _WINDOW_OPEN.search(str(expression))
    if match is None:
        return None
    try:
        url = json.loads(match.group(1))
    except ValueError:
        return None
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        return None
    return url


def _install_httpx(budget: Budget, restores: list[tuple[Any, str, Any, Any]]) -> None:
    import httpx

    async_send = _hook(httpx.AsyncClient, "send", "httpx.AsyncClient.send")
    sync_send = _hook(httpx.Client, "send", "httpx.Client.send")

    async def counted_async_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        await budget.reserve_async("httpx", str(request.url))
        return await async_send(self, request, *args, **kwargs)

    def counted_sync_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        budget.reserve_sync("httpx", str(request.url))
        return sync_send(self, request, *args, **kwargs)

    _replace(httpx.AsyncClient, "send", counted_async_send, restores, "httpx.AsyncClient.send")
    _replace(httpx.Client, "send", counted_sync_send, restores, "httpx.Client.send")


def _install_curl_cffi(budget: Budget, restores: list[tuple[Any, str, Any, Any]]) -> None:
    from curl_cffi import requests as curl_requests

    sync_request = _hook(curl_requests.Session, "request", "curl_cffi.requests.Session.request")
    async_request = _hook(curl_requests.AsyncSession, "request", "curl_cffi.requests.AsyncSession.request")

    def counted_sync_request(self: Any, method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
        budget.reserve_sync("curl_cffi", _url_text(url))
        return sync_request(self, method, url, *args, **kwargs)

    async def counted_async_request(self: Any, method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
        await budget.reserve_async("curl_cffi", _url_text(url))
        return await async_request(self, method, url, *args, **kwargs)

    _replace(curl_requests.Session, "request", counted_sync_request, restores, "curl_cffi.requests.Session.request")
    _replace(
        curl_requests.AsyncSession,
        "request",
        counted_async_request,
        restores,
        "curl_cffi.requests.AsyncSession.request",
    )


# START_BLOCK_BROWSER_PROVIDERS
def _unsupported_provider(budget: Budget, source: str) -> None:
    """Never hand a live request to an adapter whose outbound operations are not hooked."""
    group = source if source in GROUPS else "unknown"
    reason = "unsupported browser provider or operation in a budgeted run"
    budget.refused.append(group)
    print(f"{REFUSED_PREFIX}{group} browser-provider: {reason}", file=sys.stderr, flush=True)
    raise BudgetExhausted(reason)


def _provider_origin(url: str) -> str:
    # Only the host is needed for grouping. A catalog search term or a product
    # identifier must not move from the new reader into the ledger or stderr.
    host = urlsplit(url).hostname
    if not host:
        raise BudgetExhausted("a browser request needs a host")
    return f"https://{host}/"


async def _book_isolated_evaluation(budget: Budget, origin: str, expression: str, arg: Any) -> None:
    """Count the isolated reader’s one same-origin GET, including the relative URL forms."""
    fetches = re.findall(r"\bfetch\s*\(", expression)
    group = source_group(urlsplit(origin).hostname or "")
    if len(fetches) > 1 or re.search(r"\bwindow\.open\s*\(", expression):
        _unsupported_provider(budget, group)
    if not fetches:
        return
    # AV/Dixy pass a mapping, Gold Apple an argument list. Refuse an unknown
    # shape instead of treating a relative path as a free loopback request.
    target = arg.get("url") if isinstance(arg, dict) else arg[0] if isinstance(arg, (list, tuple)) and arg else None
    if not isinstance(target, str) or not target.startswith((origin, "/")) or target.startswith("//") or "\\" in target:
        _unsupported_provider(budget, group)
    await budget.reserve_async("in-page fetch", origin)


def _install_browser_providers(
    budget: Budget, restores: list[tuple[Any, str, Any, Any]], isolated: dict[int, str]
) -> None:
    from mcp_core.errors import PermissionDeniedError, RateLimitedError, TransportDownError
    from mcp_core.transport import providers
    from mcp_core.transport.browser_bridge import AgentBrowserBridge, public_request
    from mcp_core.transport.dsh_provider import DshBrowserProvider
    from mcp_core.transport.playwright_provider import PlaywrightProvider

    require = _hook(providers._Plan, "require", "providers._Plan.require")
    opened = _hook(PlaywrightProvider, "open_page", "PlaywrightProvider.open_page")
    read = _hook(AgentBrowserBridge, "read_public_page", "AgentBrowserBridge.read_public_page")
    supported = (providers.ChromeCDPProvider, PlaywrightProvider, AgentBrowserBridge, DshBrowserProvider)

    def checked(self: Any, source: str) -> Any:
        adapter = require(self, source)
        # A subclass can override a hooked method, so approval is deliberately exact.
        if type(adapter) not in supported:
            _unsupported_provider(budget, source)
        return adapter

    @contextlib.asynccontextmanager
    async def counted_isolated(self: Any, request: Any) -> Any:
        await budget.reserve_async("playwright-load", _provider_origin(request.url))
        async with opened(self, request) as page:
            # Share the original Page.evaluate hook; never charge both it and the
            # facade for one fetch. The page remains strongly held until removal.
            key = id(_hook(page, "_page", "playwright_provider._ReadPage._page"))
            isolated[key] = _provider_origin(page.url)
            try:
                yield page
            finally:
                isolated.pop(key, None)

    async def counted_bridge(self: Any, source: str, url: str, **options: Any) -> str:
        if type(self) not in (AgentBrowserBridge, DshBrowserProvider):
            _unsupported_provider(budget, source)
        state = self.status(source)
        if state.status == "disabled":
            raise PermissionDeniedError("Public browser access was not granted")
        if not state.available:
            raise TransportDownError("Public browser reader is not available", provider=source)
        public_request(source, url, **options)
        scoped = providers._bound(self)
        origin = _provider_origin(url)
        await budget.reserve_async("browser-bridge", origin)
        # A scoped task may outlive the grant while the ledger enforces its gap.
        if scoped and not providers._bound(self):
            raise PermissionDeniedError("Browser grant ended during the budget wait")
        try:
            return await read(self, source, url, **options)
        except RateLimitedError as exc:
            if exc.retry_after_s:
                budget.note_pause(source_group(urlsplit(origin).hostname or ""), exc.retry_after_s, exc.code.value)
            raise

    _replace(providers._Plan, "require", checked, restores, "providers._Plan.require")
    _replace(PlaywrightProvider, "open_page", counted_isolated, restores, "PlaywrightProvider.open_page")
    _replace(AgentBrowserBridge, "read_public_page", counted_bridge, restores, "AgentBrowserBridge.read_public_page")


# END_BLOCK_BROWSER_PROVIDERS


def _install_chrome_cdp(budget: Budget, restores: list[tuple[Any, str, Any, Any]]) -> None:
    from mcp_core.transport import chrome_cdp
    from playwright.async_api import Page

    isolated: dict[int, str] = {}
    _install_browser_providers(budget, restores, isolated)
    playwright_page = _hook(chrome_cdp, "_playwright_page", "mcp_core.transport.chrome_cdp._playwright_page")
    raw_cdp_page = _hook(chrome_cdp, "_raw_cdp_page", "mcp_core.transport.chrome_cdp._raw_cdp_page")
    raw_evaluate = _hook(
        chrome_cdp._RawCdpPage,
        "evaluate",
        "mcp_core.transport.chrome_cdp._RawCdpPage.evaluate",
    )
    page_evaluate = _hook(Page, "evaluate", "playwright.async_api.Page.evaluate")
    open_tabs = _hook(chrome_cdp, "open_tabs", "mcp_core.transport.chrome_cdp.open_tabs")
    # The raw popup is opened with opener._send(window.open) — not through
    # _RawCdpPage.evaluate — so it is booked at its own hook point. Connectors
    # import open_owned_popup by name; it delegates here at call time.
    raw_owned_popup = _hook(chrome_cdp, "_raw_owned_popup", "mcp_core.transport.chrome_cdp._raw_owned_popup")

    # The initial navigation happens inside the page factory and is already booked.
    # Only bill later gotos while the connector controls the yielded page.
    active_pages: set[int] = set()

    @contextlib.contextmanager
    def in_use(page: Any) -> Iterator[None]:
        active_pages.add(id(page))
        try:
            yield
        finally:
            active_pages.discard(id(page))

    def hook_navigation(owner: Any, method: str) -> None:
        label = f"{owner.__name__}.{method}"
        goto = _hook(owner, method, label)

        async def counted(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
            if id(self) in active_pages:
                await budget.reserve_async("chrome-navigate", _provider_origin(url))
            return await goto(self, url, *args, **kwargs)

        _replace(owner, method, counted, restores, label)

    hook_navigation(Page, "goto")
    hook_navigation(chrome_cdp._RawCdpPage, "goto_and_status")

    @contextlib.asynccontextmanager
    async def counted_playwright_page(url: str, *args: Any, **kwargs: Any) -> Any:
        await budget.reserve_async("chrome-load", url)
        async with playwright_page(url, *args, **kwargs) as page:
            with in_use(page):
                yield page

    @contextlib.asynccontextmanager
    async def counted_raw_cdp_page(url: str, *args: Any, **kwargs: Any) -> Any:
        await budget.reserve_async("chrome-load(raw)", url)
        async with raw_cdp_page(url, *args, **kwargs) as page:
            with in_use(page):
                yield page

    @contextlib.asynccontextmanager
    async def counted_raw_owned_popup(opener: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        await budget.reserve_async("chrome-popup(raw)", url)
        async with raw_owned_popup(opener, url, *args, **kwargs) as page:
            yield page

    async def book_evaluation(page: Any, expression: Any, arg: Any) -> None:
        """Book every marketplace request an in-page evaluation would send."""
        url = _fetch_url(expression, arg, page)
        if url:
            await budget.reserve_async("in-page fetch", url)
        opened = _window_open_url(expression)
        if opened:
            await budget.reserve_async("in-page open", opened)

    async def counted_raw_evaluate(self: Any, expression: Any, arg: Any = None, *args: Any, **kwargs: Any) -> Any:
        await book_evaluation(self, expression, arg)
        return await raw_evaluate(self, expression, arg, *args, **kwargs)

    async def counted_page_evaluate(self: Any, expression: Any, arg: Any = None, *args: Any, **kwargs: Any) -> Any:
        if (origin := isolated.get(id(self))) is not None:
            await _book_isolated_evaluation(budget, origin, expression, arg)
        else:
            await book_evaluation(self, expression, arg)
        return await page_evaluate(self, expression, arg, *args, **kwargs)

    async def counted_open_tabs(urls: list[str]) -> Any:
        # Every URL is booked before the first tab is opened: a run that would
        # pass a cap must not open one tab of it.
        for url in urls:
            await budget.reserve_async("chrome-tab", url)
        return await open_tabs(urls)

    _replace(chrome_cdp, "_playwright_page", counted_playwright_page, restores, "chrome_cdp._playwright_page")
    _replace(chrome_cdp, "_raw_cdp_page", counted_raw_cdp_page, restores, "chrome_cdp._raw_cdp_page")
    _replace(chrome_cdp._RawCdpPage, "evaluate", counted_raw_evaluate, restores, "chrome_cdp._RawCdpPage.evaluate")
    _replace(Page, "evaluate", counted_page_evaluate, restores, "playwright.async_api.Page.evaluate")
    _replace(chrome_cdp, "open_tabs", counted_open_tabs, restores, "chrome_cdp.open_tabs")
    _replace(chrome_cdp, "_raw_owned_popup", counted_raw_owned_popup, restores, "chrome_cdp._raw_owned_popup")


def _install_ozon(budget: Budget, restores: list[tuple[Any, str, Any, Any]]) -> None:
    import ozon_connector.server as ozon_server

    bounded = _hook(ozon_server, "_run_sync_bounded", "ozon_connector.server._run_sync_bounded")

    async def counted_bounded(func: Any, *args: Any, **kwargs: Any) -> Any:
        # Ozon's Tier-1 curl runs in a child process, out of reach of the
        # transport hooks; count it where the parent hands over the URL.
        url = args[0] if args and isinstance(args[0], str) and args[0].startswith(("http://", "https://")) else None
        if url:
            await budget.reserve_async("curl(subprocess)", url)
        return await bounded(func, *args, **kwargs)

    _replace(ozon_server, "_run_sync_bounded", counted_bounded, restores, "ozon_connector.server._run_sync_bounded")


def install(budget: Budget | None = None) -> Budget:
    """Install the budget hooks once; a second call is a no-op.

    Every hook point is validated before any method is replaced, and a failure
    during installation restores what was already replaced. A renamed hook
    point therefore stops the run loudly instead of quietly dropping requests
    from the count.
    """
    global _installation
    if _installation is not None:
        if budget is not None and budget is not _installation.budget:
            raise RuntimeError("the live budget is already installed with a different budget")
        return _installation.budget

    active = budget if budget is not None else Budget.from_env()
    # Standalone ledger simulations may use other clocks and caps. No live hook may do so.
    if type(active.total) is not int or not 0 <= active.total <= DEFAULT_TOTAL:
        raise ValueError(f"LIVE_BUDGET_TOTAL cannot exceed {DEFAULT_TOTAL}")
    if type(active.per_source) is not int or not 0 <= active.per_source <= DEFAULT_PER_SOURCE:
        raise ValueError(f"LIVE_BUDGET_PER_SOURCE cannot exceed {DEFAULT_PER_SOURCE}")
    if not math.isfinite(active.gap_s) or active.gap_s < DEFAULT_GAP_S:
        raise ValueError(f"LIVE_BUDGET_GAP_S must be finite and at least {DEFAULT_GAP_S}")
    restores: list[tuple[Any, str, Any, Any]] = []
    try:
        _install_httpx(active, restores)
        _install_curl_cffi(active, restores)
        _install_chrome_cdp(active, restores)
        _install_ozon(active, restores)
    except BaseException:
        _restore(restores)
        raise
    _installation = _Installation(active, restores)
    return active


def uninstall() -> None:
    """Restore every wrapped method; used by tests and by explicit teardown."""
    global _installation
    if _installation is None:
        return
    _restore(_installation.restores)
    _installation = None


def installed_budget() -> Budget | None:
    """The active budget, if install() has run in this process."""
    return _installation.budget if _installation is not None else None
