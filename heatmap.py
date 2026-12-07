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
        self._load()
        self._last_prune = time.time()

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
            if now - self._last_prune > 3600:
                self.db.execute(
                    "DELETE FROM snaps WHERE ts < ?",
                    (int((now - 36 * 3600) * 1000),),
                )
                self._last_prune = now
            self.db.commit()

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


def top_clusters(blob: bytes, limit: int = 6) -> list[dict]:
    """Крупные уровни шагом $100, как в биржевой книге, без склейки всего стакана."""
    buckets: dict[int, float] = {}
    for bin_id, usd in iter_levels(blob):
        if usd < 50_000:
            continue
        price = (bin_id + 0.5) * BIN
        key = int(price // 100) * 100
        buckets[key] = buckets.get(key, 0.0) + usd
    ranked = sorted(buckets.items(), key=lambda item: item[1], reverse=True)
    picked: list[tuple[int, float]] = []
    for price, usd in ranked:
        if any(abs(price - prev) < 1500 for prev, _usd in picked):
            continue
        picked.append((price, usd))
        if len(picked) >= limit:
            break
    return [{"price": float(price), "usd": usd} for price, usd in picked]
