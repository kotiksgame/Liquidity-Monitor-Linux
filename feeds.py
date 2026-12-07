# -*- coding: utf-8 -*-
"""Публичные стаканы крупных бирж. Ключи не нужны — только рыночные данные."""

from __future__ import annotations

import json
import math
import queue
import threading
import time
import urllib.request
from typing import Iterable

from heatmap import BIN, MIN_USD

USER_AGENT = "btc-liquidity/1.0"
# Coinbase отдаёт всю книгу: дальше 10–25% лежат круглые стенки.
# Binance, Bybit и OKX глубже нескольких процентов не отдают.
BOOK_BAND = 0.28


def px_cents(value) -> int:
    return int(round(float(value) * 100))


def http_json(url: str, timeout: float = 20):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class Feed(threading.Thread):
    def __init__(self, key: str, title: str) -> None:
        super().__init__(name=f"book-{key}", daemon=True)
        self.key = key
        self.title = title
        self.bids: dict[int, float] = {}
        self.asks: dict[int, float] = {}
        self.lock = threading.Lock()
        self.state = "wait"
        self.detail = "подключение"
        self.updated = 0.0
        self._stop = threading.Event()
        self._ws = None

    def stop(self) -> None:
        self._stop.set()
        self._close_ws()

    def _close_ws(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def stats(self) -> dict:
        with self.lock:
            age = None if not self.updated else time.time() - self.updated
            return {
                "key": self.key,
                "title": self.title,
                "state": self.state,
                "detail": self.detail,
                "age": age,
                "bids": len(self.bids),
                "asks": len(self.asks),
            }

    def accumulate(self, acc: dict[int, float], band: float = BOOK_BAND) -> bool:
        """Кладёт USD-номинал в ячейки по $5. Далёкий мусор отсекается."""
        with self.lock:
            if self.state != "live" or not self.updated:
                return False
            if time.time() - self.updated > 20:
                return False
            mid = _mid(self.bids, self.asks)
            if mid is None:
                return False
            low = mid * (1.0 - band)
            high = mid * (1.0 + band)
            for book in (self.bids, self.asks):
                for cents, btc in book.items():
                    if btc <= 0 or cents <= 0:
                        continue
                    price = cents / 100.0
                    if price < low or price > high:
                        continue
                    usd = price * btc
                    if usd < MIN_USD:
                        continue
                    bin_id = int(math.floor(price / BIN))
                    acc[bin_id] = acc.get(bin_id, 0.0) + usd
            return True

    def _mark(self, detail: str) -> None:
        self.updated = time.time()
        self.state = "live"
        self.detail = detail

    def _fail(self, message: str) -> None:
        self.state = "down"
        self.detail = message[:100]


def _mid(bids: dict[int, float], asks: dict[int, float]):
    if not bids or not asks:
        return None
    best_ask = min(asks)
    below = [price for price in bids if 0 < price < best_ask]
    if not below:
        return None
    best_bid = max(below)
    mid = (best_bid + best_ask) / 200.0
    spread = (best_ask - best_bid) / 100.0
    if mid < 1000 or spread > max(250.0, mid * 0.01):
        return None
    return mid


def _levels_from_pairs(rows: Iterable, multiplier: float = 1.0) -> dict[int, float]:
    book: dict[int, float] = {}
    for row in rows:
        cents = px_cents(row[0])
        qty = float(row[1]) * multiplier
        if cents > 0 and qty > 0:
            book[cents] = qty
    return book


def _patch(book: dict[int, float], rows: Iterable, multiplier: float = 1.0) -> None:
    for row in rows:
        cents = px_cents(row[0])
        qty = float(row[1]) * multiplier
        if cents <= 0:
            continue
        if qty <= 0:
            book.pop(cents, None)
        else:
            book[cents] = qty


class PollFeed(Feed):
    interval = 5.0

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                bids, asks = self.fetch()
                if bids and asks and _mid(bids, asks) is not None:
                    with self.lock:
                        self.bids = bids
                        self.asks = asks
                        self._mark(f"{len(bids) + len(asks)} уровней")
                else:
                    self._fail("пустой стакан")
            except Exception as error:
                if not self.updated or time.time() - self.updated > 25:
                    self._fail(str(error))
                else:
                    self.detail = str(error)[:80]
            if self._stop.wait(self.interval):
                return

    def fetch(self):
        raise NotImplementedError


class CoinbaseFeed(PollFeed):
    """Полный стакан Coinbase по REST: сокет level2 теперь только с ключом."""

    interval = 6.0

    def fetch(self):
        payload = http_json(
            "https://api.exchange.coinbase.com/products/BTC-USD/book?level=2",
            timeout=25,
        )
        bids = _levels_from_pairs(payload.get("bids") or [])
        asks = _levels_from_pairs(payload.get("asks") or [])
        return _trim(bids, asks)


class GateFeed(PollFeed):
    interval = 4.0

    def fetch(self):
        payload = http_json(
            "https://api.gateio.ws/api/v4/spot/order_book?currency_pair=BTC_USDT&limit=300",
            timeout=20,
        )
        bids = _levels_from_pairs(payload.get("bids") or [])
        asks = _levels_from_pairs(payload.get("asks") or [])
        return _trim(bids, asks)


def _trim(bids: dict[int, float], asks: dict[int, float], band: float = BOOK_BAND):
    mid = _mid(bids, asks)
    if mid is None:
        return {}, {}
    low = int(mid * (1.0 - band) * 100)
    high = int(mid * (1.0 + band) * 100)
    return (
        {price: qty for price, qty in bids.items() if low <= price <= high},
        {price: qty for price, qty in asks.items() if low <= price <= high},
    )


class BinanceFeed(Feed):
    def __init__(self, key: str, title: str, ws_url: str, rest_url: str, futures: bool) -> None:
        super().__init__(key, title)
        self.ws_url = ws_url
        self.rest_url = rest_url
        self.futures = futures

    def run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            try:
                self.detail = "подключение"
                self._session()
                backoff = 2.0
            except Exception as error:
                self._fail(str(error))
            self._close_ws()
            if self._stop.wait(backoff):
                return
            backoff = min(20.0, backoff * 1.7)

    def _session(self) -> None:
        import websocket

        messages: queue.Queue = queue.Queue()

        def on_open(ws):
            self._ws = ws

        def on_message(_ws, message):
            messages.put(message)

        def on_error(_ws, error):
            messages.put(error)

        def on_close(_ws, _code, _reason):
            messages.put(None)

        ws = websocket.WebSocketApp(
            self.ws_url,
            on_open=on_open,
            on_message=on_message,
            on_error=on_error,
            on_close=on_close,
        )
        self._ws = ws
        threading.Thread(
            target=lambda: ws.run_forever(ping_interval=20, ping_timeout=10),
            name=f"{self.key}-ws",
            daemon=True,
        ).start()

        # Снимок нельзя брать, пока сокет ещё не шлёт события: иначе номера
        # обновлений уже уехали вперёд и цепочка не сходится.
        opened = time.time() + 12
        while messages.empty():
            if self._stop.is_set():
                return
            if time.time() > opened:
                raise RuntimeError("сокет молчит")
            time.sleep(0.05)

        pending: list = []

        def take(timeout: float):
            if pending:
                return pending.pop(0)
            return messages.get(timeout=timeout)

        prev_u = None
        synced = False
        for _attempt in range(5):
            if self._stop.is_set():
                return
            self.detail = "снимок стакана"
            snapshot = http_json(self.rest_url, timeout=20)
            last_id = int(snapshot["lastUpdateId"])
            bids = _levels_from_pairs(snapshot.get("bids") or [])
            asks = _levels_from_pairs(snapshot.get("asks") or [])
            if _mid(bids, asks) is None:
                raise RuntimeError("снимок без спреда")
            with self.lock:
                self.bids = bids
                self.asks = asks
            prev_u = None
            synced = False
            deadline = time.time() + 3
            while time.time() < deadline:
                try:
                    item = take(0.4)
                except queue.Empty:
                    continue
                event = _binance_event(item)
                action = _binance_action(event, last_id, prev_u, False, self.futures)
                if action == "drop":
                    continue
                if action == "gap":
                    pending.insert(0, item)
                    break
                _apply_diff(self, event)
                prev_u = int(event["u"])
                synced = True
                break
            if not synced:
                continue
            while True:
                try:
                    item = take(0)
                except queue.Empty:
                    break
                event = _binance_event(item)
                action = _binance_action(event, last_id, prev_u, True, self.futures)
                if action == "drop":
                    continue
                if action == "gap":
                    pending.insert(0, item)
                    raise RuntimeError("разрыв diff")
                _apply_diff(self, event)
                prev_u = int(event["u"])
            break
        if not synced or prev_u is None:
            raise RuntimeError("не удалось свести diff со снимком")

        self._mark("онлайн")
        last_apply = time.time()
        last_prune = time.time()
        while not self._stop.is_set():
            try:
                item = take(1.0)
            except queue.Empty:
                if time.time() - last_apply > 25:
                    raise RuntimeError("нет обновлений")
                continue
            event = _binance_event(item)
            action = _binance_action(event, last_id, prev_u, True, self.futures)
            if action == "drop":
                continue
            if action == "gap":
                raise RuntimeError("разрыв diff")
            _apply_diff(self, event)
            prev_u = int(event["u"])
            last_apply = time.time()
            if last_apply - last_prune > 2:
                _prune_far(self)
                last_prune = last_apply
            with self.lock:
                self._mark(f"{len(self.bids) + len(self.asks)} уровней")


def _binance_event(item):
    if item is None:
        raise RuntimeError("сокет закрыт")
    if not isinstance(item, str):
        raise RuntimeError(str(item)[:80])
    event = json.loads(item)
    if event.get("e") != "depthUpdate":
        return {}
    return event


def _prune_far(feed: Feed, band: float = BOOK_BAND) -> None:
    with feed.lock:
        mid = _mid(feed.bids, feed.asks)
        if mid is None:
            return
        low = int(mid * (1.0 - band) * 100)
        high = int(mid * (1.0 + band) * 100)
        if len(feed.bids) > 8000:
            feed.bids = {price: qty for price, qty in feed.bids.items() if price >= low}
        if len(feed.asks) > 8000:
            feed.asks = {price: qty for price, qty in feed.asks.items() if price <= high}


def _binance_action(event: dict, last_id: int, prev_u, started: bool, futures: bool) -> str:
    if "U" not in event or "u" not in event:
        return "drop"
    first = int(event["U"])
    final = int(event["u"])
    if not started:
        if futures:
            if final < last_id:
                return "drop"
            if first <= last_id <= final:
                return "start"
            return "gap"
        if final <= last_id:
            return "drop"
        if first <= last_id + 1 <= final:
            return "start"
        return "gap"
    if futures:
        previous = event.get("pu")
        if previous is None or int(previous) != prev_u:
            return "gap"
        return "next"
    if first != prev_u + 1:
        return "gap"
    return "next"


def _apply_diff(feed: Feed, event: dict) -> None:
    with feed.lock:
        _patch(feed.bids, event.get("b") or [])
        _patch(feed.asks, event.get("a") or [])
        feed.updated = time.time()
        feed.state = "live"


class BybitFeed(Feed):
    def run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            try:
                self.detail = "подключение"
                self._session()
                backoff = 2.0
            except Exception as error:
                self._fail(str(error))
            self._close_ws()
            if self._stop.wait(backoff):
                return
            backoff = min(20.0, backoff * 1.7)

    def _session(self) -> None:
        import websocket

        messages: queue.Queue = queue.Queue()

        def on_open(ws):
            self._ws = ws
            ws.send(json.dumps({"op": "subscribe", "args": ["orderbook.200.BTCUSDT"]}))

        def on_message(_ws, message):
            messages.put(message)

        def on_error(_ws, error):
            messages.put(error)

        def on_close(_ws, _code, _reason):
            messages.put(None)

        ws = websocket.WebSocketApp(
            "wss://stream.bybit.com/v5/public/linear",
            on_open=on_open,
            on_message=on_message,
            on_error=on_error,
            on_close=on_close,
        )
        self._ws = ws
        threading.Thread(
            target=ws.run_forever,
            name="bybit-ws",
            daemon=True,
        ).start()
        last_ping = time.time()
        last_apply = time.time()
        while not self._stop.is_set():
            if time.time() - last_ping > 20 and self._ws is not None:
                try:
                    self._ws.send(json.dumps({"op": "ping"}))
                except Exception:
                    raise RuntimeError("ping не ушёл")
                last_ping = time.time()
            try:
                item = messages.get(timeout=1.0)
            except queue.Empty:
                if time.time() - last_apply > 30 and self.updated:
                    raise RuntimeError("нет обновлений")
                continue
            if item is None:
                raise RuntimeError("сокет закрыт")
            if not isinstance(item, str):
                raise RuntimeError(str(item)[:80])
            if item in ("ping", "pong"):
                continue
            payload = json.loads(item)
            if payload.get("op") == "ping" or payload.get("ret_msg") == "pong":
                continue
            if payload.get("success") is False:
                raise RuntimeError(str(payload.get("ret_msg") or "отказ подписки")[:80])
            topic = payload.get("topic") or ""
            if "orderbook" not in topic:
                continue
            data = payload.get("data") or {}
            kind = payload.get("type")
            with self.lock:
                if kind == "snapshot":
                    self.bids = _levels_from_pairs(data.get("b") or [])
                    self.asks = _levels_from_pairs(data.get("a") or [])
                elif kind == "delta":
                    _patch(self.bids, data.get("b") or [])
                    _patch(self.asks, data.get("a") or [])
                else:
                    continue
                if _mid(self.bids, self.asks) is None and kind == "snapshot":
                    raise RuntimeError("снимок без спреда")
                self._mark(f"{len(self.bids) + len(self.asks)} уровней")
            last_apply = time.time()


class OkxFeed(Feed):
    def run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            try:
                self.detail = "подключение"
                self._session()
                backoff = 2.0
            except Exception as error:
                self._fail(str(error))
            self._close_ws()
            if self._stop.wait(backoff):
                return
            backoff = min(20.0, backoff * 1.7)

    def _contract_btc(self) -> float:
        try:
            payload = http_json(
                "https://www.okx.com/api/v5/public/instruments?instType=SWAP&instId=BTC-USDT-SWAP",
                timeout=15,
            )
            return float(payload["data"][0]["ctVal"])
        except Exception:
            return 0.01

    def _session(self) -> None:
        import websocket

        contract = self._contract_btc()
        messages: queue.Queue = queue.Queue()

        def on_open(ws):
            self._ws = ws
            ws.send(json.dumps({
                "op": "subscribe",
                "args": [{"channel": "books", "instId": "BTC-USDT-SWAP"}],
            }))

        def on_message(_ws, message):
            messages.put(message)

        def on_error(_ws, error):
            messages.put(error)

        def on_close(_ws, _code, _reason):
            messages.put(None)

        ws = websocket.WebSocketApp(
            "wss://ws.okx.com:443/ws/v5/public",
            on_open=on_open,
            on_message=on_message,
            on_error=on_error,
            on_close=on_close,
        )
        self._ws = ws
        threading.Thread(target=ws.run_forever, name="okx-ws", daemon=True).start()
        last_ping = time.time()
        last_apply = time.time()
        while not self._stop.is_set():
            if time.time() - last_ping > 20 and self._ws is not None:
                try:
                    self._ws.send("ping")
                except Exception:
                    raise RuntimeError("ping не ушёл")
                last_ping = time.time()
            try:
                item = messages.get(timeout=1.0)
            except queue.Empty:
                if time.time() - last_apply > 30 and self.updated:
                    raise RuntimeError("нет обновлений")
                continue
            if item is None:
                raise RuntimeError("сокет закрыт")
            if not isinstance(item, str) or item in ("ping", "pong"):
                if not isinstance(item, str) and item is not None:
                    raise RuntimeError(str(item)[:80])
                continue
            payload = json.loads(item)
            if payload.get("event"):
                if payload.get("event") == "error":
                    raise RuntimeError(str(payload.get("msg") or "ошибка OKX")[:80])
                continue
            action = payload.get("action")
            rows = payload.get("data") or []
            if action not in ("snapshot", "update") or not rows:
                continue
            book = rows[0]
            with self.lock:
                if action == "snapshot":
                    self.bids = _levels_from_pairs(book.get("bids") or [], contract)
                    self.asks = _levels_from_pairs(book.get("asks") or [], contract)
                else:
                    _patch(self.bids, book.get("bids") or [], contract)
                    _patch(self.asks, book.get("asks") or [], contract)
                if _mid(self.bids, self.asks) is None and action == "snapshot":
                    raise RuntimeError("снимок без спреда")
                self._mark(f"{len(self.bids) + len(self.asks)} уровней")
            last_apply = time.time()


class KrakenFeed(Feed):
    def run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            try:
                self.detail = "подключение"
                self._session()
                backoff = 2.0
            except Exception as error:
                self._fail(str(error))
            self._close_ws()
            if self._stop.wait(backoff):
                return
            backoff = min(20.0, backoff * 1.7)

    def _session(self) -> None:
        import websocket

        messages: queue.Queue = queue.Queue()
        depth = {"value": 500}

        def on_open(ws):
            self._ws = ws
            _kraken_sub(ws, depth["value"])

        def on_message(_ws, message):
            messages.put(message)

        def on_error(_ws, error):
            messages.put(error)

        def on_close(_ws, _code, _reason):
            messages.put(None)

        ws = websocket.WebSocketApp(
            "wss://ws.kraken.com/v2",
            on_open=on_open,
            on_message=on_message,
            on_error=on_error,
            on_close=on_close,
        )
        self._ws = ws
        threading.Thread(target=ws.run_forever, name="kraken-ws", daemon=True).start()
        last_apply = time.time()
        while not self._stop.is_set():
            try:
                item = messages.get(timeout=1.0)
            except queue.Empty:
                if time.time() - last_apply > 30 and self.updated:
                    raise RuntimeError("нет обновлений")
                continue
            if item is None:
                raise RuntimeError("сокет закрыт")
            if not isinstance(item, str):
                raise RuntimeError(str(item)[:80])
            payload = json.loads(item)
            if payload.get("method") == "subscribe":
                if payload.get("success") is False and depth["value"] != 100:
                    depth["value"] = 100
                    _kraken_sub(ws, 100)
                continue
            if payload.get("channel") != "book":
                continue
            kind = payload.get("type")
            rows = payload.get("data") or []
            if kind not in ("snapshot", "update") or not rows:
                continue
            book = rows[0]
            with self.lock:
                if kind == "snapshot":
                    self.bids = _kraken_side(book.get("bids") or [])
                    self.asks = _kraken_side(book.get("asks") or [])
                else:
                    _kraken_patch(self.bids, book.get("bids") or [])
                    _kraken_patch(self.asks, book.get("asks") or [])
                if _mid(self.bids, self.asks) is None and kind == "snapshot":
                    raise RuntimeError("снимок без спреда")
                self._mark(f"{len(self.bids) + len(self.asks)} уровней")
            last_apply = time.time()


def _kraken_sub(ws, depth: int) -> None:
    ws.send(json.dumps({
        "method": "subscribe",
        "params": {"channel": "book", "symbol": ["BTC/USD"], "depth": depth},
    }))


def _kraken_side(rows) -> dict[int, float]:
    book: dict[int, float] = {}
    for row in rows:
        cents = px_cents(row["price"])
        qty = float(row["qty"])
        if cents > 0 and qty > 0:
            book[cents] = qty
    return book


def _kraken_patch(book: dict[int, float], rows) -> None:
    for row in rows:
        cents = px_cents(row["price"])
        qty = float(row["qty"])
        if cents <= 0:
            continue
        if qty <= 0:
            book.pop(cents, None)
        else:
            book[cents] = qty


class FeedHub:
    def __init__(self) -> None:
        self.feeds: list[Feed] = [
            BinanceFeed(
                "binance",
                "Binance спот",
                "wss://stream.binance.com:9443/ws/btcusdt@depth@100ms",
                "https://api.binance.com/api/v3/depth?symbol=BTCUSDT&limit=5000",
                futures=False,
            ),
            BinanceFeed(
                "binance_f",
                "Binance фьюч",
                "wss://fstream.binance.com/ws/btcusdt@depth@100ms",
                "https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=1000",
                futures=True,
            ),
            BybitFeed("bybit", "Bybit"),
            OkxFeed("okx", "OKX"),
            KrakenFeed("kraken", "Kraken"),
            CoinbaseFeed("coinbase", "Coinbase"),
            GateFeed("gate", "Gate"),
        ]

    def start(self) -> None:
        for feed in self.feeds:
            feed.start()

    def stop(self) -> None:
        for feed in self.feeds:
            feed.stop()

    def aggregate(self, enabled: set[str]) -> dict[int, float]:
        levels: dict[int, float] = {}
        for feed in self.feeds:
            if feed.key in enabled:
                feed.accumulate(levels)
        return levels


def run_check(seconds: float = 14.0) -> int:
    hub = FeedHub()
    hub.start()
    time.sleep(seconds)
    print(f"проверка источников, {seconds:.0f} с")
    ok = 0
    for feed in hub.feeds:
        info = feed.stats()
        mid = None
        with feed.lock:
            mid = _mid(feed.bids, feed.asks)
        flag = "ok" if info["state"] == "live" and mid else info["state"]
        if flag == "ok":
            ok += 1
        mid_txt = f"{mid:.1f}" if mid else "-"
        print(
            f"{info['title']:16} {flag:6} mid {mid_txt:>10}  "
            f"bids {info['bids']:5} asks {info['asks']:5}  {info['detail']}"
        )
    levels = hub.aggregate({feed.key for feed in hub.feeds})
    top = sorted(levels.items(), key=lambda item: item[1], reverse=True)[:8]
    print("крупные ячейки $5:")
    for bin_id, usd in top:
        price = (bin_id + 0.5) * BIN
        print(f"  {price:10.1f}  ${usd:,.0f}")
    hub.stop()
    print(f"живых источников: {ok}/{len(hub.feeds)}")
    return 0 if ok >= 3 else 1


if __name__ == "__main__":
    raise SystemExit(run_check())
