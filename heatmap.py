# -*- coding: utf-8 -*-
"""Локальная карта лимитной ликвидности: снимки стакана и жёлтая шкала."""

from __future__ import annotations

import math
import sqlite3
import struct
import threading
import time
from pathlib import Path

BIN = 5.0  # долларов в одной ячейке цены
SAMPLE_MS = 2000
MIN_USD = 800.0

# От тёмного золота к яркому жёлтому. Малый объём — тусклый, крупный — почти белый.
STOPS = (
    (0.00, (0.20, 0.11, 0.02, 0.00)),
    (0.12, (0.48, 0.28, 0.04, 0.55)),
    (0.34, (0.82, 0.55, 0.05, 0.84)),
    (0.62, (0.98, 0.76, 0.08, 0.94)),
    (0.84, (1.00, 0.88, 0.10, 1.00)),
    (1.00, (1.00, 0.92, 0.18, 1.00)),
)


def data_dir() -> Path:
    preferred = Path.home() / ".local" / "share" / "btc-liquidity"
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return preferred
    except OSError:
        fallback = Path(__file__).resolve().parent / "cache"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def pack_levels(levels: dict[int, float]) -> bytes:
    buf = bytearray(len(levels) * 8)
    pos = 0
    for bin_id, usd in levels.items():
        struct.pack_into("<if", buf, pos, int(bin_id), float(usd))
        pos += 8
    return bytes(buf)


def iter_levels(blob: bytes):
    count = len(blob) // 8
    for index in range(count):
        yield struct.unpack_from("<if", blob, index * 8)


def _lerp(t: float) -> tuple[float, float, float, float]:
    if t <= STOPS[0][0]:
        return STOPS[0][1]
    for (left, color_a), (right, color_b) in zip(STOPS, STOPS[1:]):
        if t <= right:
            mix = (t - left) / (right - left) if right > left else 0.0
            return tuple(a + (b - a) * mix for a, b in zip(color_a, color_b))
    return STOPS[-1][1]


def heat_strength(usd: float, ref: float, gamma: float) -> float:
    """0..1. Логарифм: стенка в несколько миллионов яркая, даже если у цены сумма больше.

    Линейная шкала прятала дальние круглые уровни, потому что плотный стакан
    у цены в сумме всегда больше одной дальней стенки.
    """
    if usd <= 0 or ref <= 0:
        return 0.0
    floor = 250_000.0
    top = max(ref, floor * 8)
    if usd <= floor:
        strength = 0.07 * (usd / floor)
    else:
        strength = math.log(usd / floor) / math.log(top / floor)
    strength = max(0.0, min(1.0, strength))
    return strength ** gamma


def heat_rgba(usd: float, ref: float, gamma: float):
    """None — клетку не рисовать. Иначе RGBA 0..1."""
    strength = heat_strength(usd, ref, gamma)
    if strength < 0.045:
        return None
    return _lerp(strength)


def reference(values) -> float:
    """Яркость привязана к крупным клеткам в кадре, пыль остаётся тусклой."""
    present = sorted(value for value in values if value > 0)
    if not present:
        return 40_000.0
    index = min(len(present) - 1, int((len(present) - 1) * 0.93))
    return max(40_000.0, present[index])


def fmt_usd(value: float) -> str:
    if value >= 1_000_000:
        text = f"{value / 1_000_000:.1f}"
        if text.endswith(".0"):
            text = text[:-2]
        return f"${text}M"
    if value >= 10_000:
        return f"${value / 1000:.0f}k"
    if value >= 1000:
        return f"${value / 1000:.1f}k"
    return f"${value:.0f}"


def fmt_price(price: float) -> str:
    return f"{price:,.1f}".replace(",", " ")


# Сколько плотность стоит. Биржа возраст отдельной заявки не отдаёт:
# считаем по своим снимкам, пока объём на этой цене не срезали.
DWELL_FLOOR = 250_000.0
DWELL_KEEP = 0.40
DWELL_GAP_MS = 5 * 60 * 1000
DWELL_WEAK_MS = 45 * 1000
DWELL_STRIDE = 5
DWELL_KEEP_DAYS = 14


def fmt_age(seconds: float) -> str:
    """Коротко: 12м, 4ч 20м, 15ч, 2д 5ч."""
    seconds = int(max(0, seconds))
    if seconds < 60:
        return "<1м"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}м"
    hours, rest = divmod(minutes, 60)
    if hours < 24:
        if hours < 6 and rest >= 20:
            return f"{hours}ч {rest}м"
        return f"{hours}ч"
    days, hours = divmod(hours, 24)
    if hours:
        return f"{days}д {hours}ч"
    return f"{days}д"


def age_rgb(seconds: float) -> tuple[float, float, float]:
    """Недавняя плотность тусклая, та что стоит часами — яркая."""
    if seconds < 20 * 60:
        return (0.55, 0.48, 0.38)
    if seconds < 2 * 3600:
        return (0.95, 0.78, 0.32)
    return (1.0, 0.95, 0.72)


def buckets_100(pairs) -> dict[int, float]:
    """Сумма в долларах по уровням, как в биржевой книге: шаг $100."""
    buckets: dict[int, float] = {}
    for bin_id, usd in pairs:
        if usd <= 0:
            continue
        price = (bin_id + 0.5) * BIN
        key = int(price // 100) * 100
        buckets[key] = buckets.get(key, 0.0) + usd
    return buckets


def note_dwell(dwell, dwell_ts: int, ts_ms: int, buckets: dict[int, float]):
    """Продлить жизнь уровней. Срез больше чем на 60% и пауза дольше 45 с начинают отсчёт заново.

    Возвращает (новое состояние, ts). Состояние: цена -> (since_ms, якорь объёма, weak_since).
    """
    gap = bool(dwell_ts) and ts_ms - dwell_ts > DWELL_GAP_MS
    previous = {} if gap else dwell
    dt = 2.0 if not dwell_ts else max(1.0, (ts_ms - dwell_ts) / 1000.0)
    updated = {}
    seen = set()
    for price, usd in buckets.items():
        if usd < DWELL_FLOOR:
            continue
        seen.add(price)
        prev = previous.get(price)
        if prev is None:
            updated[price] = (ts_ms, usd, 0)
            continue
        since, anchor, weak_since = prev
        tau = 30.0 if usd >= anchor else 1800.0
        alpha = 1.0 - math.exp(-dt / tau)
        anchor = anchor + (usd - anchor) * alpha
        if usd >= DWELL_KEEP * anchor:
            updated[price] = (since, anchor, 0)
        else:
            weak_since = weak_since or ts_ms
            if ts_ms - weak_since >= DWELL_WEAK_MS:
                updated[price] = (ts_ms, usd, 0)
            else:
                updated[price] = (since, anchor, weak_since)
    for price, prev in previous.items():
        if price in seen:
            continue
        since, anchor, weak_since = prev
        weak_since = weak_since or ts_ms
        if ts_ms - weak_since < DWELL_WEAK_MS:
            updated[price] = (since, anchor, weak_since)
    return updated, ts_ms


class HeatStore:
    """Снимки суммарного стакана. Биржи прошлый стакан не отдают — пишем сами."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (data_dir() / "heatmap.sqlite")
        self.lock = threading.Lock()
        self.mem: list[tuple[int, bytes]] = []
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS snaps (ts INTEGER PRIMARY KEY, blob BLOB NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS dwell_log (ts INTEGER PRIMARY KEY, blob BLOB NOT NULL)"
        )
        self._load()
        self._last_prune = time.time()
        self.dwell: dict[int, tuple[int, float, int]] = {}
        self._dwell_ts = 0
        self._dwell_origin = 0
        self._dwell_ready = False
        row = self.db.execute("SELECT MAX(ts) FROM dwell_log").fetchone()
        self._dwell_log_ts = int(row[0] or 0)
        self._dwell_thread = threading.Thread(
            target=self._rebuild_dwell, name="dwell", daemon=True
        )
        self._dwell_thread.start()

    def _load(self) -> None:
        cutoff = int((time.time() - 18 * 3600) * 1000)
        rows = self.db.execute(
            "SELECT ts, blob FROM snaps WHERE ts >= ? ORDER BY ts", (cutoff,)
        ).fetchall()
        self.mem = [(int(ts), bytes(blob)) for ts, blob in rows]

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def count(self) -> int:
        with self.lock:
            return len(self.mem)

    def span_seconds(self) -> float:
        with self.lock:
            if len(self.mem) < 2:
                return 0.0
            return (self.mem[-1][0] - self.mem[0][0]) / 1000.0

    def recorded_seconds(self) -> float:
        """Сколько уже копим время жизни: журнал дольше, чем оперативная карта."""
        with self.lock:
            if self._dwell_origin and self._dwell_ts > self._dwell_origin:
                return (self._dwell_ts - self._dwell_origin) / 1000.0
            if len(self.mem) < 2:
                return 0.0
            return (self.mem[-1][0] - self.mem[0][0]) / 1000.0

    def latest(self):
        with self.lock:
            if not self.mem:
                return None
            return self.mem[-1]

    def add(self, ts_ms: int, levels: dict[int, float]) -> None:
        if not levels:
            return
        blob = pack_levels(levels)
        with self.lock:
            if self.mem and ts_ms < self.mem[-1][0]:
                return
            if self.mem and self.mem[-1][0] == ts_ms:
                self.mem[-1] = (ts_ms, blob)
            else:
                self.mem.append((ts_ms, blob))
            cutoff = ts_ms - 12 * 3600 * 1000
            if self.mem and self.mem[0][0] < cutoff:
                drop = 0
                while drop < len(self.mem) and self.mem[drop][0] < cutoff:
                    drop += 1
                if drop:
                    del self.mem[:drop]
            self.db.execute(
                "INSERT OR REPLACE INTO snaps (ts, blob) VALUES (?, ?)",
                (ts_ms, blob),
            )
            now = time.time()
            stride_ms = DWELL_STRIDE * SAMPLE_MS
            if ts_ms - self._dwell_log_ts >= stride_ms:
                buckets = buckets_100(levels.items())
                kept = {price: usd for price, usd in buckets.items() if usd >= DWELL_FLOOR}
                self.db.execute(
                    "INSERT OR REPLACE INTO dwell_log (ts, blob) VALUES (?, ?)",
                    (ts_ms, pack_levels(kept)),
                )
                self._dwell_log_ts = ts_ms
            if now - self._last_prune > 3600:
                self.db.execute(
                    "DELETE FROM snaps WHERE ts < ?",
                    (int((now - 36 * 3600) * 1000),),
                )
                self.db.execute(
                    "DELETE FROM dwell_log WHERE ts < ?",
                    (int((now - DWELL_KEEP_DAYS * 86400) * 1000),),
                )
                self._last_prune = now
            self.db.commit()
            if self._dwell_ready and ts_ms > self._dwell_ts:
                buckets = buckets_100(levels.items())
                self.dwell, self._dwell_ts = note_dwell(
                    self.dwell, self._dwell_ts, ts_ms, buckets
                )

    def dwell_ready(self) -> bool:
        with self.lock:
            return self._dwell_ready

    def dwell_table(self) -> dict[int, tuple[float, bool]]:
        """Цена $100 -> (секунды непрерывной жизни, уже стоял в начале записи)."""
        with self.lock:
            if not self._dwell_ts:
                return {}
            now = self._dwell_ts
            origin = self._dwell_origin
            slack = DWELL_STRIDE * SAMPLE_MS
            return {
                price: ((now - since) / 1000.0, since <= origin + slack)
                for price, (since, _anchor, _weak) in self.dwell.items()
            }

    def _write_dwell_log(self, rows: list[tuple[int, bytes]]) -> None:
        if not rows:
            return
        with self.lock:
            self.db.executemany(
                "INSERT OR REPLACE INTO dwell_log (ts, blob) VALUES (?, ?)",
                rows,
            )
            self.db.commit()
            self._dwell_log_ts = max(self._dwell_log_ts, rows[-1][0])

    def _backfill_dwell_log(self) -> None:
        """Сжать уже записанные стаканы в журнал времени. Полные снимки живут 36 ч, журнал — дни."""
        with self.lock:
            last = int(self._dwell_log_ts)
        source = sqlite3.connect(str(self.path))
        try:
            source.execute("PRAGMA query_only=ON")
            cursor = source.execute(
                "SELECT ts, blob FROM snaps WHERE ts > ? ORDER BY ts", (last,)
            )
            batch: list[tuple[int, bytes]] = []
            prev = last
            stride_ms = DWELL_STRIDE * SAMPLE_MS
            for ts, blob in cursor:
                ts = int(ts)
                if prev and ts - prev < stride_ms:
                    continue
                buckets = buckets_100(iter_levels(blob))
                kept = {price: usd for price, usd in buckets.items() if usd >= DWELL_FLOOR}
                batch.append((ts, pack_levels(kept)))
                prev = ts
                if len(batch) >= 400:
                    self._write_dwell_log(batch)
                    batch = []
            self._write_dwell_log(batch)
        finally:
            source.close()

    def _rebuild_dwell(self) -> None:
        try:
            self._backfill_dwell_log()
            with self.lock:
                rows = self.db.execute(
                    "SELECT ts, blob FROM dwell_log ORDER BY ts"
                ).fetchall()
            dwell: dict[int, tuple[int, float, int]] = {}
            dwell_ts = 0
            origin = int(rows[0][0]) if rows else 0
            for ts, blob in rows:
                buckets = {int(price): float(usd) for price, usd in iter_levels(blob)}
                dwell, dwell_ts = note_dwell(dwell, dwell_ts, int(ts), buckets)
            with self.lock:
                for ts, blob in self.mem:
                    if ts <= dwell_ts:
                        continue
                    dwell, dwell_ts = note_dwell(
                        dwell, dwell_ts, ts, buckets_100(iter_levels(blob))
                    )
                self.dwell = dwell
                self._dwell_ts = dwell_ts
                self._dwell_origin = origin
                self._dwell_ready = True
        except Exception:
            import traceback

            traceback.print_exc()

    def window(self, t0: float, t1: float) -> list[tuple[int, bytes]]:
        left = int(t0 * 1000) - SAMPLE_MS
        right = int(t1 * 1000) + SAMPLE_MS
        with self.lock:
            if not self.mem:
                return []
            lo = _lower(self.mem, left)
            hi = _upper(self.mem, right)
            return list(self.mem[lo:hi])


def _lower(rows, ts: int) -> int:
    lo, hi = 0, len(rows)
    while lo < hi:
        mid = (lo + hi) // 2
        if rows[mid][0] < ts:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _upper(rows, ts: int) -> int:
    lo, hi = 0, len(rows)
    while lo < hi:
        mid = (lo + hi) // 2
        if rows[mid][0] <= ts:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _cluster_buckets(blob: bytes) -> list[tuple[int, float]]:
    buckets: dict[int, float] = {}
    for bin_id, usd in iter_levels(blob):
        if usd < 50_000:
            continue
        price = (bin_id + 0.5) * BIN
        key = int(price // 100) * 100
        buckets[key] = buckets.get(key, 0.0) + usd
    return sorted(buckets.items(), key=lambda item: item[1], reverse=True)


def _pick_spaced(ranked, limit: int, accept) -> list[tuple[int, float]]:
    picked: list[tuple[int, float]] = []
    for price, usd in ranked:
        if not accept(price):
            continue
        if any(abs(price - prev) < 1500 for prev, _usd in picked):
            continue
        picked.append((price, usd))
        if len(picked) >= limit:
            break
    return picked


def top_clusters(blob: bytes, limit: int = 6) -> list[dict]:
    """Крупные уровни шагом $100, как в биржевой книге, без склейки всего стакана."""
    picked = _pick_spaced(_cluster_buckets(blob), limit, lambda _price: True)
    return [{"price": float(price), "usd": usd} for price, usd in picked]


def side_clusters(blob: bytes, mid: float, per_side: int = 4) -> list[dict]:
    """Крупные уровни отдельно выше цены и ниже. Иначе нижние стенки занимают весь список."""
    ranked = _cluster_buckets(blob)
    above = _pick_spaced(ranked, per_side, lambda price: price >= mid)
    below = _pick_spaced(ranked, per_side, lambda price: price + 100 <= mid)
    above.sort(key=lambda item: item[0], reverse=True)
    below.sort(key=lambda item: item[0], reverse=True)
    rows = []
    for price, usd in above + below:
        rows.append({"price": float(price), "usd": usd, "above": price >= mid})
    return rows
