# -*- coding: utf-8 -*-
"""Локальная карта лимитной ликвидности: снимки стакана и жёлтая шкала."""

from __future__ import annotations

import json
import math
import os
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


# Сколько плотность стоит. Биржа возраст заявки не отдаёт — только цену и объём.
# Своё состояние пишем в маленький файл и не сбрасываем его из-за перезагрузки.
DWELL_FLOOR = 250_000.0
DWELL_KEEP = 0.40
DWELL_GAP_MS = 5 * 60 * 1000
DWELL_WEAK_MS = 45 * 1000
DWELL_STRIDE = 5
DWELL_SAVE_S = 20.0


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
    """Продлить жизнь уровней.

    Выключение компьютера отсчёт не обнуляет: если объём на месте, время
    продолжается. Заново оно начинается, когда от стенки осталось меньше 40%.
    Состояние: цена -> (since_ms, якорь объёма, weak_since).
    """
    offline = bool(dwell_ts) and ts_ms - dwell_ts > DWELL_GAP_MS
    dt = 2.0 if not dwell_ts else max(1.0, (ts_ms - dwell_ts) / 1000.0)
    updated = {}
    seen = set()
    for price, usd in buckets.items():
        if usd < DWELL_FLOOR:
            continue
        seen.add(price)
        prev = dwell.get(price)
        if prev is None:
            updated[price] = (ts_ms, usd, 0)
            continue
        since, anchor, weak_since = prev
        if offline:
            if usd >= DWELL_KEEP * anchor:
                updated[price] = (since, anchor, 0)
            else:
                updated[price] = (ts_ms, usd, 0)
            continue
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
    for price, prev in dwell.items():
        if price in seen:
            continue
        since, anchor, weak_since = prev
        if offline:
            updated[price] = (since, anchor, ts_ms)
            continue
        weak_since = weak_since or ts_ms
        if ts_ms - weak_since < DWELL_WEAK_MS:
            updated[price] = (since, anchor, weak_since)
    return updated, ts_ms


class HeatStore:
    """Текущий стакан в памяти. Время жизни — в dwell.json, без архива стаканов."""

    def __init__(self, path: Path | None = None) -> None:
        if path is None:
            self.dir = data_dir()
        elif path.is_dir():
            self.dir = path
        else:
            self.dir = path.parent
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "dwell.json"
        self.legacy = self.dir / "heatmap.sqlite"
        self.lock = threading.Lock()
        self.mem: list[tuple[int, bytes]] = []
        self.dwell: dict[int, tuple[int, float, int]] = {}
        self._dwell_ts = 0
        self._dwell_origin = 0
        self._dwell_ready = True
        self._last_save = 0.0
        self._load_state()

    def _load_state(self) -> None:
        if self.state_path.exists():
            self._read_state(self.state_path)
        elif self.legacy.exists():
            self._import_legacy()
        self._retire_legacy()

    def _read_state(self, path: Path) -> None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self._dwell_ts = int(payload.get("ts") or 0)
        self._dwell_origin = int(payload.get("origin") or 0)
        levels: dict[int, tuple[int, float, int]] = {}
        for key, row in (payload.get("levels") or {}).items():
            try:
                since, anchor, weak = row
                levels[int(key)] = (int(since), float(anchor), int(weak))
            except (TypeError, ValueError):
                continue
        self.dwell = levels
        if not self._dwell_origin and levels:
            self._dwell_origin = min(since for since, _anchor, _weak in levels.values())

    def _import_legacy(self) -> None:
        """Один раз забрать время из старой базы и больше не копить снимки стакана."""
        try:
            source = sqlite3.connect(f"file:{self.legacy}?mode=ro", uri=True)
        except sqlite3.Error:
            return
        try:
            rows = source.execute("SELECT ts, blob FROM dwell_log ORDER BY ts").fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            source.close()
        dwell: dict[int, tuple[int, float, int]] = {}
        dwell_ts = 0
        origin = int(rows[0][0]) if rows else 0
        for ts, blob in rows:
            buckets = {int(price): float(usd) for price, usd in iter_levels(blob)}
            dwell, dwell_ts = note_dwell(dwell, dwell_ts, int(ts), buckets)
        self.dwell = dwell
        self._dwell_ts = dwell_ts
        self._dwell_origin = origin
        if dwell_ts:
            self._save_state()

    def _retire_legacy(self) -> None:
        if not self.legacy.exists():
            return
        try:
            connection = sqlite3.connect(str(self.legacy), timeout=0.3)
            connection.execute("BEGIN EXCLUSIVE")
            connection.rollback()
            connection.close()
        except sqlite3.Error:
            return
        for extra in (
            self.legacy,
            Path(str(self.legacy) + "-wal"),
            Path(str(self.legacy) + "-shm"),
        ):
            try:
                extra.unlink()
            except OSError:
                pass

    def _save_state(self) -> None:
        payload = {
            "ts": self._dwell_ts,
            "origin": self._dwell_origin,
            "levels": {
                str(price): [since, anchor, weak]
                for price, (since, anchor, weak) in self.dwell.items()
            },
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        temporary = self.state_path.with_suffix(".json.tmp")
        fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, self.state_path)
        self._last_save = time.time()

    def close(self) -> None:
        with self.lock:
            if self._dwell_ts:
                self._save_state()

    def count(self) -> int:
        with self.lock:
            return len(self.mem)

    def span_seconds(self) -> float:
        return self.recorded_seconds()

    def recorded_seconds(self) -> float:
        with self.lock:
            if self._dwell_origin and self._dwell_ts > self._dwell_origin:
                return (self._dwell_ts - self._dwell_origin) / 1000.0
            return 0.0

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
            self.mem = [(ts_ms, blob)]
            buckets = buckets_100(levels.items())
            if not self._dwell_origin:
                self._dwell_origin = ts_ms
            if ts_ms >= self._dwell_ts:
                self.dwell, self._dwell_ts = note_dwell(
                    self.dwell, self._dwell_ts, ts_ms, buckets
                )
            if time.time() - self._last_save >= DWELL_SAVE_S:
                self._save_state()

    def dwell_ready(self) -> bool:
        return True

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

    def window(self, t0: float, t1: float) -> list[tuple[int, bytes]]:
        latest = self.latest()
        if not latest:
            return []
        ts = latest[0] / 1000.0
        if t0 - 1 <= ts <= t1 + 1:
            return [latest]
        return []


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
