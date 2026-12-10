#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""График биткоина и карта лимитных скоплений.

Жёлтые полосы — объём лимитных ордеров: тусклые это мало, яркие это крупная
стенка. Время у уровня — сколько эта плотность стоит без сильного съёма.
Свечи — Binance спот. Стакан суммируется с Binance (спот и фьючерсы),
Bybit, OKX, Kraken, Coinbase и Gate.

Биржи не отдают прошлый стакан бесплатно, поэтому карта пишется здесь,
на диске, и продолжается после перезапуска.

Запуск: ./btc-liquidity
"""

from __future__ import annotations

import argparse
import json
import math
import signal
import struct
import threading
import time
from datetime import datetime

import cairo

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")

from gi.repository import Gdk, GLib, Gtk, Pango, PangoCairo

from feeds import FeedHub, http_json
from heatmap import (
    BIN,
    SAMPLE_MS,
    HeatStore,
    _lerp,
    age_rgb,
    data_dir,
    fmt_age,
    fmt_price,
    fmt_usd,
    heat_rgba,
    heat_strength,
    iter_levels,
    reference,
    side_clusters,
)

TF = (
    ("1m", 60, "1м"),
    ("5m", 300, "5м"),
    ("15m", 900, "15м"),
    ("30m", 1800, "30м"),
    ("1h", 3600, "1ч"),
    ("4h", 14400, "4ч"),
    ("1d", 86400, "1д"),
)
TF_SEC = {key: sec for key, sec, _label in TF}

BG = (0.055, 0.062, 0.078)
PLOT = (0.035, 0.040, 0.050)
GRID = (1, 1, 1, 0.045)
AXIS = (0.62, 0.67, 0.74)
UP = (0.78, 0.93, 0.84)
DOWN = (0.93, 0.55, 0.58)
PRICE_LINE = (0.86, 0.90, 0.95, 0.55)


def _tf_label(key: str) -> str:
    for item, _sec, label in TF:
        if item == key:
            return label
    return key


class CandleBook:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tf = "5m"
        self.rows: list[tuple[float, float, float, float, float]] = []
        self.error = ""
        self._wake = threading.Event()
        self._stop = threading.Event()

    def request(self, tf: str) -> None:
        with self.lock:
            if tf != self.tf:
                self.tf = tf
                self.rows = []
                self.error = ""
        self._wake.set()

    def snapshot(self):
        with self.lock:
            return self.tf, list(self.rows), self.error

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        while not self._stop.is_set():
            with self.lock:
                tf = self.tf
            try:
                payload = http_json(
                    "https://api.binance.com/api/v3/klines"
                    f"?symbol=BTCUSDT&interval={tf}&limit=1000",
                    timeout=20,
                )
                rows = [
                    (
                        float(item[0]) / 1000.0,
                        float(item[1]),
                        float(item[2]),
                        float(item[3]),
                        float(item[4]),
                    )
                    for item in payload
                ]
                with self.lock:
                    if self.tf == tf:
                        self.rows = rows
                        self.error = ""
            except Exception as error:
                with self.lock:
                    if self.tf == tf:
                        self.error = str(error)[:80]
            self._wake.wait(5.0)
            self._wake.clear()


class Sampler(threading.Thread):
    def __init__(self, hub: FeedHub, store: HeatStore, enabled_fn) -> None:
        super().__init__(name="liquidity-sample", daemon=True)
        self.hub = hub
        self.store = store
        self.enabled_fn = enabled_fn
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        if self._stop.wait(1.0):
            return
        while not self._stop.is_set():
            try:
                levels = self.hub.aggregate(self.enabled_fn())
                if levels:
                    ts = int(time.time() * 1000)
                    ts -= ts % SAMPLE_MS
                    self.store.add(ts, levels)
            except Exception:
                pass
            if self._stop.wait(2.0):
                return


class Chart(Gtk.DrawingArea):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__()
        self.window = window
        self.hover = None
        self._heat_key = None
        self._heat = None
        self.view = None
        self.set_size_request(640, 420)
        self.add_events(
            Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.SMOOTH_SCROLL_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        self.connect("draw", self._draw)
        self.connect("motion-notify-event", self._motion)
        self.connect("leave-notify-event", self._leave)
        self.connect("button-press-event", self._press)
        self.connect("button-release-event", self._release)
        self.connect("scroll-event", self._scroll)
        self._drag = None

    def _leave(self, *_args):
        self.hover = None
        self.queue_draw()

    def _motion(self, _widget, event):
        self.hover = (event.x, event.y)
        if self._drag and self.view:
            self.window.pan(self._drag, event.x, event.y, self.view)
        self.queue_draw()
        return True

    def _press(self, _widget, event):
        self.grab_focus()
        if event.type == Gdk.EventType._2BUTTON_PRESS:
            self._drag = None
            self.window.reset_view()
            return True
        if event.button == 1 and self.view:
            self._drag = (event.x, event.y, self.view["t1"], self.view["pmid"])
        return True

    def _release(self, *_args):
        self._drag = None
        return True

    def _scroll(self, _widget, event):
        direction = 0.0
        if event.direction == Gdk.ScrollDirection.UP:
            direction = 1
        elif event.direction == Gdk.ScrollDirection.DOWN:
            direction = -1
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            if event.delta_y < -0.05:
                direction = 1
            elif event.delta_y > 0.05:
                direction = -1
        if not direction:
            return False
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        self.window.zoom(direction, ctrl, event.x, event.y, self.view)
        return True

    def _draw(self, _widget, ctx):
        width = self.get_allocated_width()
        height = self.get_allocated_height()
        ctx.set_source_rgb(*BG)
        ctx.paint()
        if width < 80 or height < 80:
            return False

        win = self.window
        tf, candles, _err = win.candles.snapshot()
        sec = TF_SEC[win.tf]
        t0, t1 = win.time_window()
        prices = win.price_window(candles, t0, t1, sec)
        pad_l, pad_r, pad_t, pad_b = 14, 78, 10, 28
        lane_w = 132
        plot_w = width - pad_l - pad_r - lane_w
        plot = (pad_l, pad_t, plot_w, height - pad_t - pad_b)
        lane = (pad_l + plot_w + 6, pad_t, lane_w - 10, height - pad_t - pad_b)
        px, py, pw, ph = plot
        ctx.set_source_rgb(*PLOT)
        ctx.rectangle(px, py, pw, ph)
        ctx.fill()
        lx, ly, lw, lh = lane
        ctx.set_source_rgb(0.05, 0.055, 0.068)
        ctx.rectangle(lx, ly, lw, lh)
        ctx.fill()
        if prices is None or pw < 40 or ph < 40:
            self._label(ctx, width / 2, height / 2, "Жду свечи Binance…", 12, AXIS, "center")
            self.view = None
            return False
        p0, p1, pmid = prices
        self.view = {
            "t0": t0,
            "t1": t1,
            "p0": p0,
            "p1": p1,
            "pmid": pmid,
            "plot": plot,
            "sec": sec,
        }

        self._live_strips(ctx, plot, p0, p1)
        self._grid(ctx, plot, t0, t1, p0, p1)
        ctx.save()
        ctx.rectangle(px, py, pw, ph)
        ctx.clip()
        self._candles(ctx, candles, sec, t0, t1, p0, p1, plot)
        self._price_line(ctx, candles, t0, t1, p0, p1, plot)
        ctx.restore()
        last = candles[-1][4] if candles else pmid
        self._age_marks(ctx, plot, p0, p1, last)
        self._axes(ctx, plot, t0, t1, p0, p1, candles, lane)
        self._book_squares(ctx, lane, p0, p1)
        self._legend(ctx, plot)
        self._walls(ctx, plot, last)
        if not win.store.count():
            self._label(
                ctx,
                px + 16,
                py + 14,
                "Собираю стаканы… жёлтые полосы появятся у правого края",
                11,
                (0.78, 0.72, 0.48),
            )
        self._hover(ctx, plot, p0, p1)
        return False

    def _ensure_heat(self, plot, t0, t1, p0, p1):
        _px, _py, pw, ph = plot
        pw, ph = int(pw), int(ph)
        win = self.window
        latest = win.store.latest()
        last_ts = latest[0] if latest else 0
        key = (
            pw,
            ph,
            int(t0 // 2),
            int(t1 // 2),
            round(p0, 1),
            round(p1, 1),
            round(win.gamma, 2),
            win.mask(),
            last_ts,
        )
        if key == self._heat_key and self._heat is not None:
            return self._heat
        surface, grid = render_heat(
            win.store.window(t0, t1), t0, t1, p0, p1, pw, ph, win.gamma
        )
        self._heat = (surface, grid)
        self._heat_key = key
        return self._heat

    def _grid(self, ctx, plot, t0, t1, p0, p1):
        px, py, pw, ph = plot
        ctx.set_line_width(1)
        ctx.set_source_rgba(*GRID)
        step = _nice_step(p1 - p0)
        price = math.ceil(p0 / step) * step
        while price < p1:
            y = _y(price, plot, p0, p1)
            ctx.move_to(px, y)
            ctx.line_to(px + pw, y)
            price += step
        ctx.stroke()
        ctx.set_source_rgba(*GRID)
        for ts in _time_ticks(t0, t1):
            x = _x(ts, plot, t0, t1)
            ctx.move_to(x, py)
            ctx.line_to(x, py + ph)
        ctx.stroke()

    def _candles(self, ctx, candles, sec, t0, t1, p0, p1, plot):
        px, _py, pw, _ph = plot
        visible = [row for row in candles if row[0] <= t1 and row[0] + sec >= t0]
        if not visible:
            return
        slot = max(( _x(visible[0][0] + sec, plot, t0, t1) - _x(visible[0][0], plot, t0, t1)), 2)
        body = max(1.5, min(slot * 0.68, 18))
        ctx.set_line_width(1)
        for opened, open_, high, low, close in visible:
            center = _x(opened + sec * 0.5, plot, t0, t1)
            if center < px - body or center > px + pw + body:
                continue
            up = close >= open_
            color = UP if up else DOWN
            y_high = _y(high, plot, p0, p1)
            y_low = _y(low, plot, p0, p1)
            y_open = _y(open_, plot, p0, p1)
            y_close = _y(close, plot, p0, p1)
            top = min(y_open, y_close)
            height = max(1.0, abs(y_close - y_open))
            ctx.set_source_rgba(color[0], color[1], color[2], 0.95)
            ctx.move_to(center, y_high)
            ctx.line_to(center, y_low)
            ctx.stroke()
            ctx.set_source_rgba(color[0], color[1], color[2], 0.28)
            ctx.rectangle(center - body / 2, top, body, height)
            ctx.fill()
            ctx.set_source_rgba(color[0], color[1], color[2], 0.95)
            ctx.rectangle(center - body / 2, top, body, height)
            ctx.stroke()

    def _price_line(self, ctx, candles, t0, t1, p0, p1, plot):
        if not candles:
            return
        _opened, _o, _h, _l, close = candles[-1]
        y = _y(close, plot, p0, p1)
        px, py, pw, ph = plot
        if y < py or y > py + ph:
            return
        ctx.set_source_rgba(*PRICE_LINE)
        ctx.set_dash([4, 4], 0)
        ctx.set_line_width(1)
        ctx.move_to(px, y)
        ctx.line_to(px + pw, y)
        ctx.stroke()
        ctx.set_dash([], 0)

    def _book_rows(self, area_h, p0, p1):
        blob = self.window.latest_blob()
        span = p1 - p0
        if not blob or span <= 0 or area_h < 20:
            return None
        rows = max(8, int(area_h / 8))
        buckets = [0.0] * rows
        for bin_id, usd in iter_levels(blob):
            price = (bin_id + 0.5) * BIN
            if price < p0 or price > p1 or usd <= 0:
                continue
            row = int((p1 - price) / span * rows)
            if 0 <= row < rows:
                buckets[row] += usd
        return rows, buckets, reference(buckets), span

    def _live_strips(self, ctx, plot, p0, p1):
        """Полоски текущего стакана у правого края графика, под свечами."""
        packed = self._book_rows(plot[3], p0, p1)
        if not packed:
            return
        rows, buckets, ref, span = packed
        px, _py, pw, _ph = plot
        ctx.set_antialias(cairo.ANTIALIAS_NONE)
        for row, usd in enumerate(buckets):
            color = heat_rgba(usd, ref, self.window.gamma)
            if color is None:
                continue
            red, green, blue, alpha = color
            price = p1 - (row + 0.5) / rows * span
            y_mid = _y(price, plot, p0, p1)
            share = heat_strength(usd, ref, self.window.gamma)
            reach = 12 + share * pw * 0.62
            thickness = 2.0 + 5.0 * share
            ctx.set_source_rgba(red, green, blue, 0.22 + 0.58 * min(1.0, alpha))
            ctx.rectangle(px + pw - reach, y_mid - thickness / 2, reach, thickness)
            ctx.fill()

    def _book_squares(self, ctx, lane, p0, p1):
        """Квадратики справа: тусклые — малый объём, яркие — крупное скопление."""
        lx, ly, lw, lh = lane
        self._label(ctx, lx + 6, ly + 4, "сейчас", 9, (0.55, 0.58, 0.64))
        packed = self._book_rows(lh - 16, p0, p1)
        if not packed:
            return
        rows, buckets, ref, span = packed
        ctx.set_antialias(cairo.ANTIALIAS_NONE)
        for row, usd in enumerate(buckets):
            color = heat_rgba(usd, ref, self.window.gamma)
            if color is None:
                continue
            red, green, blue, alpha = color
            price = p1 - (row + 0.5) / rows * span
            y_mid = _y(price, (lx, ly, lw, lh), p0, p1)
            size = 7.0
            share = heat_strength(usd, ref, self.window.gamma)
            bar = max(size, share * (lw - 8))
            x = lx + 4
            ctx.set_source_rgba(red, green, blue, max(alpha, 0.5))
            while x + size <= lx + 4 + bar and x + size <= lx + lw - 2:
                ctx.rectangle(x, y_mid - size / 2, size, size)
                ctx.fill()
                x += size + 1

    def _axes(self, ctx, plot, t0, t1, p0, p1, candles, lane):
        px, py, pw, ph = plot
        lx, _ly, lw, _lh = lane
        axis_x = lx + lw + 8
        step = _nice_step(p1 - p0)
        price = math.ceil(p0 / step) * step
        while price < p1:
            y = _y(price, plot, p0, p1)
            self._label(ctx, axis_x, y - 7, fmt_price(price), 9, AXIS)
            price += step
        if candles:
            close = candles[-1][4]
            y = _y(close, plot, p0, p1)
            if py <= y <= py + ph:
                text = fmt_price(close)
                _w, h = self._label_size(ctx, text, 9)
                ctx.set_source_rgba(0.93, 0.78, 0.28, 0.95)
                ctx.rectangle(axis_x - 4, y - h / 2 - 2, 70, h + 4)
                ctx.fill()
                self._label(ctx, axis_x, y - h / 2, text, 9, (0.12, 0.10, 0.04))
        for ts in _time_ticks(t0, t1):
            x = _x(ts, plot, t0, t1)
            label = _fmt_tick(ts, t1 - t0)
            self._label(ctx, x, py + ph + 6, label, 9, AXIS, "center")

    def _legend(self, ctx, plot):
        px, py, _pw, ph = plot
        x = px + 12
        y = py + ph - 28
        ctx.set_source_rgba(0.03, 0.035, 0.045, 0.82)
        ctx.rectangle(x - 6, y - 6, 214, 24)
        ctx.fill()
        self._label(ctx, x, y, "мало", 9, (0.55, 0.48, 0.28))
        for index in range(8):
            strength = (index + 1) / 8
            red, green, blue, alpha = _lerp(max(strength, 0.12))
            ctx.set_source_rgba(red, green, blue, max(alpha, 0.45))
            ctx.rectangle(x + 36 + index * 16, y - 1, 13, 13)
            ctx.fill()
        self._label(ctx, x + 172, y, "много", 9, (1.0, 0.95, 0.7))

    def _age_marks(self, ctx, plot, p0, p1, mid):
        """У крупных уровней выше и ниже цены — сколько эта плотность уже стоит."""
        blob = self.window.latest_blob()
        packed = self._book_rows(plot[3], p0, p1)
        if not blob or not packed:
            return
        rows, buckets, ref, span = packed
        dwell = self.window.store.dwell_table()
        if not dwell or span <= 0:
            return
        px, py, pw, ph = plot
        for item in side_clusters(blob, mid, 4):
            info = dwell.get(int(item["price"]))
            if not info:
                continue
            seconds, plus = info
            price = item["price"] + 50
            if price < p0 or price > p1:
                continue
            row = int((p1 - price) / span * rows)
            usd = buckets[row] if 0 <= row < rows else item["usd"]
            share = heat_strength(usd, ref, self.window.gamma)
            reach = 12 + share * pw * 0.62
            label = fmt_age(seconds) + ("+" if plus else "")
            tw, th = self._label_size(ctx, label, 9)
            y_mid = _y(price, plot, p0, p1)
            x = px + pw - reach - tw - 8
            if x < px + 8:
                x = px + 8
            top = y_mid - th / 2
            if top < py or top + th > py + ph:
                continue
            ctx.set_source_rgba(0.03, 0.035, 0.045, 0.78)
            ctx.rectangle(x - 3, top - 1, tw + 6, th + 2)
            ctx.fill()
            self._label(ctx, x, top, label, 9, age_rgb(seconds))

    def _walls(self, ctx, plot, mid):
        blob = self.window.latest_blob()
        if not blob:
            return
        clusters = side_clusters(blob, mid, 4)
        if not clusters:
            return
        dwell = self.window.store.dwell_table()
        ready = self.window.store.dwell_ready()
        px, py, _pw, _ph = plot
        width = 268
        height = 22 + 16 * len(clusters)
        x = px + 12
        y = py + 10
        ctx.set_source_rgba(0.03, 0.035, 0.045, 0.78)
        ctx.rectangle(x, y, width, height)
        ctx.fill()
        self._label(ctx, x + 8, y + 4, "крупные уровни", 9, (0.55, 0.58, 0.64))
        self._label(ctx, x + width - 8, y + 4, "стоит", 9, (0.55, 0.58, 0.64), "right")
        for index, item in enumerate(clusters):
            row_y = y + 22 + index * 16
            text = f"{fmt_price(item['price'])}   {fmt_usd(item['usd'])}"
            self._label(ctx, x + 8, row_y, text, 10, (1.0, 0.92, 0.55))
            info = dwell.get(int(item["price"]))
            if info:
                seconds, plus = info
                clock = fmt_age(seconds) + ("+" if plus else "")
                color = age_rgb(seconds)
            elif ready:
                clock = "—"
                color = (0.45, 0.42, 0.36)
            else:
                clock = "…"
                color = (0.45, 0.42, 0.36)
            self._label(ctx, x + width - 8, row_y, clock, 10, color, "right")

    def _hover(self, ctx, plot, p0, p1):
        if not self.hover:
            return
        hx, hy = self.hover
        px, py, pw, ph = plot
        if not (px <= hx <= px + pw and py <= hy <= py + ph) or p1 <= p0:
            return
        span = p1 - p0
        price = p1 - (hy - py) / ph * span
        usd = 0.0
        packed = self._book_rows(ph, p0, p1)
        if packed:
            rows, buckets, _ref, span = packed
            row = int((p1 - price) / span * rows)
            if 0 <= row < rows:
                usd = buckets[row]
                price = p1 - (row + 0.5) / rows * span
        text = fmt_price(price)
        if usd > 0:
            btc = usd / price if price else 0
            text += f"\n{fmt_usd(usd)}    {btc:.2f} BTC"
            table = self.window.store.dwell_table()
            key = int(price // 100) * 100
            info = table.get(key)
            if info is None:
                info = max(
                    (
                        candidate
                        for level, candidate in table.items()
                        if abs(level + 50 - price) <= 200
                    ),
                    default=None,
                    key=lambda item: item[0],
                )
            if info:
                seconds, plus = info
                text += "\nстоит " + fmt_age(seconds) + ("+" if plus else "")
        self._bubble(ctx, hx + 14, hy + 14, text, px, py, pw, ph)

    def _bubble(self, ctx, x, y, text, px, py, pw, ph):
        layout = PangoCairo.create_layout(ctx)
        layout.set_font_description(Pango.font_description_from_string("Sans 10"))
        layout.set_text(text, -1)
        tw, th = layout.get_pixel_size()
        if x + tw + 16 > px + pw:
            x = px + pw - tw - 16
        if y + th + 12 > py + ph:
            y = py + ph - th - 12
        ctx.set_source_rgba(0.05, 0.05, 0.07, 0.92)
        ctx.rectangle(x - 6, y - 4, tw + 12, th + 8)
        ctx.fill()
        ctx.set_source_rgba(0.96, 0.94, 0.86, 1)
        ctx.move_to(x, y)
        PangoCairo.show_layout(ctx, layout)

    def _label(self, ctx, x, y, text, size, color, align="left"):
        layout = PangoCairo.create_layout(ctx)
        layout.set_font_description(Pango.font_description_from_string(f"Sans {size}"))
        layout.set_text(text, -1)
        tw, th = layout.get_pixel_size()
        if align == "right":
            x -= tw
        elif align == "center":
            x -= tw / 2
        red, green, blue = color[:3]
        alpha = color[3] if len(color) > 3 else 1
        ctx.set_source_rgba(red, green, blue, alpha)
        ctx.move_to(x, y)
        PangoCairo.show_layout(ctx, layout)
        return tw, th

    def _label_size(self, ctx, text, size):
        layout = PangoCairo.create_layout(ctx)
        layout.set_font_description(Pango.font_description_from_string(f"Sans {size}"))
        layout.set_text(text, -1)
        return layout.get_pixel_size()


def render_heat(snaps, t0, t1, p0, p1, width, height, gamma):
    cell = 8
    cols = max(8, width // cell)
    rows = max(8, height // cell)
    values = [0.0] * (cols * rows)
    span_t = t1 - t0
    span_p = p1 - p0
    if span_t <= 0 or span_p <= 0 or not snaps:
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        return surface, (cols, rows, values)
    for ts_ms, blob in snaps:
        moment = ts_ms / 1000.0
        if moment < t0 or moment > t1:
            continue
        col = min(cols - 1, max(0, int((moment - t0) / span_t * cols)))
        column = {}
        count = len(blob) // 8
        for index in range(count):
            bin_id, usd = struct.unpack_from("<if", blob, index * 8)
            price = (bin_id + 0.5) * BIN
            if price < p0 or price > p1 or usd <= 0:
                continue
            row = int((p1 - price) / span_p * rows)
            if row < 0 or row >= rows:
                continue
            column[row] = column.get(row, 0.0) + usd
        for row, usd in column.items():
            slot = row * cols + col
            if usd > values[slot]:
                values[slot] = usd
    ref = reference(values)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    ctx = cairo.Context(surface)
    ctx.set_antialias(cairo.ANTIALIAS_NONE)
    cell_w = width / cols
    cell_h = height / rows
    gap = 1.0 if cell_w >= 4 and cell_h >= 4 else 0.0
    for index, usd in enumerate(values):
        color = heat_rgba(usd, ref, gamma)
        if color is None:
            continue
        row, col = divmod(index, cols)
        ctx.set_source_rgba(*color)
        ctx.rectangle(
            col * cell_w + gap * 0.5,
            row * cell_h + gap * 0.5,
            max(0.8, cell_w - gap),
            max(0.8, cell_h - gap),
        )
        ctx.fill()
    return surface, (cols, rows, values)


def _x(moment, plot, t0, t1):
    px, _py, pw, _ph = plot
    return px + (moment - t0) / (t1 - t0) * pw


def _y(price, plot, p0, p1):
    _px, py, _pw, ph = plot
    return py + (p1 - price) / (p1 - p0) * ph


def _nice_step(span: float) -> float:
    if span <= 0:
        return 1
    raw = span / 7
    magnitude = 10 ** math.floor(math.log10(raw))
    for multiplier in (1, 2, 2.5, 5, 10):
        step = multiplier * magnitude
        if raw <= step:
            return step
    return magnitude * 10


def _time_ticks(t0: float, t1: float) -> list[float]:
    span = t1 - t0
    if span <= 0:
        return []
    step = _nice_step(span)
    # Время в секундах, шаг не меньше 30 секунд и кратен удобным отметкам.
    for candidate in (30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400, 172800):
        if span / candidate <= 8:
            step = candidate
            break
    else:
        step = 86400
    start = math.ceil(t0 / step) * step
    ticks = []
    value = start
    while value < t1:
        ticks.append(value)
        value += step
    return ticks


def _fmt_tick(moment: float, span: float) -> str:
    stamp = datetime.fromtimestamp(moment)
    if span >= 5 * 86400:
        return stamp.strftime("%d.%m")
    if span >= 18 * 3600:
        return stamp.strftime("%d.%m %H:%M")
    return stamp.strftime("%H:%M")


class MainWindow(Gtk.Window):
    def __init__(self, preview: str | None = None) -> None:
        super().__init__(title="BTC — лимитные скопления")
        self.preview = preview
        self.set_default_size(1280, 820)
        self.cfg = _load_cfg()
        self.tf = self.cfg.get("tf") if self.cfg.get("tf") in TF_SEC else "5m"
        self.bars = float(self.cfg.get("bars") or 110)
        self.bars = min(800.0, max(24.0, self.bars))
        self.gamma = float(self.cfg.get("gamma") or 0.8)
        self.gamma = min(1.4, max(0.45, self.gamma))
        self.follow = True
        self.manual_price = False
        self.price_mid = None
        self.price_zoom = 1.0
        self.t1 = time.time()
        saved = self.cfg.get("enabled") or {}

        self.hub = FeedHub()
        self.store = HeatStore()
        self.candles = CandleBook()
        self.enabled = {
            feed.key: bool(saved.get(feed.key, True)) for feed in self.hub.feeds
        }
        if not any(self.enabled.values()):
            self.enabled = {feed.key: True for feed in self.hub.feeds}
        self._enabled_lock = threading.Lock()

        self.candles.request(self.tf)
        self._candle_thread = threading.Thread(target=self.candles.run, name="candles", daemon=True)
        self._candle_thread.start()
        self.hub.start()
        self.sampler = Sampler(self.hub, self.store, self._enabled_set)
        self.sampler.start()

        self._build()
        self.connect("destroy", self._shutdown)
        self.connect("key-press-event", self._key)
        GLib.timeout_add(1000, self._tick)
        if preview:
            self._grab_tries = 0
            GLib.timeout_add(500, self._grab_preview)

    def _enabled_set(self) -> set[str]:
        with self._enabled_lock:
            return {key for key, on in self.enabled.items() if on}

    def mask(self) -> tuple:
        return tuple(sorted(self._enabled_set()))

    def _build(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add(root)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bar.set_margin_start(10)
        bar.set_margin_end(10)
        bar.set_margin_top(8)
        self.tf_buttons = []
        group = None
        for key, _sec, label in TF:
            button = Gtk.RadioButton.new_with_label_from_widget(group, label)
            if group is None:
                group = button
            button.set_mode(False)
            button.get_style_context().add_class("tf")
            button._tf = key
            self.tf_buttons.append(button)
            bar.pack_start(button, False, False, 0)
        for button in self.tf_buttons:
            button.set_active(button._tf == self.tf)
            button.connect("toggled", self._on_tf)

        self.price_label = Gtk.Label()
        self.price_label.set_margin_start(16)
        bar.pack_start(self.price_label, False, False, 0)

        sens = Gtk.Label(label="чувствительность")
        sens.set_margin_start(18)
        bar.pack_start(sens, False, False, 0)
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.45, 1.4, 0.05)
        self.scale.set_value(self.gamma)
        self.scale.set_draw_value(False)
        self.scale.set_size_request(150, -1)
        self.scale.set_tooltip_text(
            "Левее — видны и небольшие лимиты. Правее — на графике остаются крупные скопления."
        )
        self.scale.connect("value-changed", self._on_gamma)
        # Ползунок растёт вправо к «только крупные», а гамма как раз так и устроена.
        bar.pack_start(self.scale, False, False, 0)
        root.pack_start(bar, False, False, 0)

        checks = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        checks.set_margin_start(12)
        checks.set_margin_top(4)
        self._checks = {}
        for feed in self.hub.feeds:
            box = Gtk.CheckButton(label=feed.title)
            box.set_active(self.enabled[feed.key])
            box.connect("toggled", self._on_feed, feed.key)
            checks.pack_start(box, False, False, 0)
            self._checks[feed.key] = box
        root.pack_start(checks, False, False, 0)

        hint = Gtk.Label()
        hint.set_xalign(0)
        hint.set_margin_start(12)
        hint.set_margin_top(2)
        hint.set_markup(
            '<span size="8800" foreground="#8b939e">'
            "Жёлтые полосы — объём в стакане: тусклые мало, яркие много. "
            "Время у уровня — сколько он стоит без сильного съёма; плюс — уже стоял, когда началась запись. "
            "Колесо меняет масштаб времени, Ctrl+колесо — цены, двойной щелчок возвращает к текущей цене."
            "</span>"
        )
        hint.set_line_wrap(True)
        root.pack_start(hint, False, False, 0)

        self.chart = Chart(self)
        self.chart.set_can_focus(True)
        root.pack_start(self.chart, True, True, 0)

        self.status = Gtk.Label()
        self.status.set_xalign(0)
        self.status.set_margin_start(12)
        self.status.set_margin_bottom(6)
        self.status.set_margin_top(2)
        root.pack_start(self.status, False, False, 0)
        self._tick()

    def _on_tf(self, button):
        if not button.get_active():
            return
        self.tf = button._tf
        self.candles.request(self.tf)
        self.chart._heat_key = None
        self._save()
        self.chart.queue_draw()

    def _on_gamma(self, scale):
        self.gamma = scale.get_value()
        self.chart._heat_key = None
        self._save()
        self.chart.queue_draw()

    def _on_feed(self, button, key):
        with self._enabled_lock:
            self.enabled[key] = button.get_active()
        self.chart._heat_key = None
        self._save()
        try:
            levels = self.hub.aggregate(self._enabled_set())
            if levels:
                ts = int(time.time() * 1000)
                ts -= ts % SAMPLE_MS
                self.store.add(ts, levels)
        except Exception:
            pass
        self.chart.queue_draw()

    def time_window(self) -> tuple[float, float]:
        span = self.bars * TF_SEC[self.tf]
        if self.follow:
            now = math.floor(time.time() / 2.0) * 2.0
            right = now + TF_SEC[self.tf] * 0.45
        else:
            right = self.t1
        return right - span, right

    def price_window(self, candles, t0, t1, sec):
        visible = [row for row in candles if row[0] <= t1 and row[0] + sec >= t0]
        if not visible and candles:
            visible = candles[-30:]
        if not visible:
            return None
        low = min(row[3] for row in visible)
        high = max(row[2] for row in visible)
        last = visible[-1][4]
        # Дальние круглые стенки (40k, 45k, 50k, 55k) не влезают в размах свечей.
        # Пока цену не сдвинули вручную, окно не уже ±28% от последней цены.
        candle_span = max(high - low, last * 0.004)
        book_span = last * 0.56
        span = max(candle_span * 1.12, book_span) * self.price_zoom
        if self.manual_price and self.price_mid:
            mid = self.price_mid
        else:
            mid = last
        return mid - span / 2.0, mid + span / 2.0, mid

    def zoom(self, direction: float, price: bool, x: float, y: float, view) -> None:
        factor = 0.84 if direction > 0 else 1.2
        if price:
            self.price_zoom = min(8.0, max(0.08, self.price_zoom * factor))
        else:
            self.bars = min(800.0, max(24.0, self.bars * factor))
            if view and not self.follow:
                span = self.bars * TF_SEC[self.tf]
                px, _py, pw, _ph = view["plot"]
                frac = min(1.0, max(0.0, (x - px) / pw))
                cursor = view["t0"] + frac * (view["t1"] - view["t0"])
                self.t1 = cursor + (1.0 - frac) * span
        self.chart._heat_key = None
        self._save()
        self.chart.queue_draw()

    def pan(self, drag, x, y, view) -> None:
        x0, y0, t1, pmid = drag
        _px, _py, pw, ph = view["plot"]
        span_t = view["t1"] - view["t0"]
        span_p = view["p1"] - view["p0"]
        self.follow = False
        self.t1 = t1 - (x - x0) / pw * span_t
        self.manual_price = True
        self.price_mid = pmid + (y - y0) / ph * span_p
        self.chart._heat_key = None

    def reset_view(self) -> None:
        self.follow = True
        self.manual_price = False
        self.price_zoom = 1.0
        self.chart._heat_key = None
        self.chart.queue_draw()

    def latest_blob(self):
        latest = self.store.latest()
        if not latest:
            return None
        return latest[1]

    def _tick(self):
        _tf, candles, candle_error = self.candles.snapshot()
        if candles and _tf == self.tf:
            self.price_label.set_markup(
                f'<span size="17600" weight="bold" foreground="#f2f4f8">{fmt_price(candles[-1][4])}</span>'
                f'<span size="9000" foreground="#8b939e">  BTCUSDT  {_tf_label(self.tf)}</span>'
            )
        elif candle_error:
            self.price_label.set_text("нет свечей")
        parts = []
        tips = []
        for feed in self.hub.feeds:
            info = feed.stats()
            if not self.enabled.get(feed.key, True):
                color = "#5c6570"
                tips.append(f"{info['title']}: выключена")
            elif info["state"] == "live":
                color = "#d6b25e"
                tips.append(f"{info['title']}: онлайн, {info['detail']}")
            elif info["state"] == "down":
                color = "#e07070"
                tips.append(f"{info['title']}: {info['detail']}")
            else:
                color = "#e0a060"
                tips.append(f"{info['title']}: {info['detail']}")
            parts.append(f'<span foreground="{color}">● {info["title"]}</span>')
        recorded = self.store.recorded_seconds()
        if recorded >= 86400:
            days = int(recorded // 86400)
            hours = int((recorded % 86400) // 3600)
            record = f"запись {days}д" if hours < 1 else f"запись {days}д {hours}ч"
        elif recorded >= 3600:
            record = f"запись {int(recorded // 3600)}ч {int((recorded % 3600) // 60)}м"
        elif recorded >= 60:
            record = f"запись {int(recorded // 60)} мин"
        elif self.store.count():
            record = "запись только началась"
        else:
            record = "запись ещё пустая"
        extra = f'<span foreground="#8b939e">{record}</span>'
        if candle_error and not candles:
            extra += f'  <span foreground="#e07070">свечи: {candle_error}</span>'
        self.status.set_markup("   ".join(parts) + "    " + extra)
        self.status.set_tooltip_text("\n".join(tips))
        self.chart.queue_draw()
        return True

    def _key(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape:
            return False
        view = self.chart.view
        if event.keyval in (Gdk.KEY_Left, Gdk.KEY_Right) and view:
            self.follow = False
            delta = (view["t1"] - view["t0"]) * 0.12
            self.t1 = view["t1"] + (delta if event.keyval == Gdk.KEY_Right else -delta)
            self.chart._heat_key = None
            self.chart.queue_draw()
            return True
        if event.keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self.zoom(1, False, 0, 0, view)
            return True
        if event.keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self.zoom(-1, False, 0, 0, view)
            return True
        if event.keyval == Gdk.KEY_Home:
            self.reset_view()
            return True
        return False

    def _save(self) -> None:
        payload = {
            "tf": self.tf,
            "bars": self.bars,
            "gamma": self.gamma,
            "enabled": self.enabled,
        }
        try:
            (data_dir() / "config.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _shutdown(self, *_args):
        self._save()
        self.sampler.stop()
        self.candles.stop()
        self.hub.stop()
        try:
            self.store.close()
        except Exception:
            pass
        Gtk.main_quit()

    def _grab_preview(self):
        self._grab_tries += 1
        _tf, candles, _err = self.candles.snapshot()
        live = any(feed.stats()["state"] == "live" for feed in self.hub.feeds)
        ready = (
            live
            and self.store.count() >= 1
            and len(candles) > 10
            and self._grab_tries >= 12
            and self.store.dwell_ready()
        )
        if not ready and self._grab_tries < 46:
            return True
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        gdkwin = self.get_window()
        width = self.get_allocated_width()
        height = self.get_allocated_height()
        if gdkwin is None or width < 200 or height < 200:
            if self._grab_tries > 60:
                print("preview failed")
                Gtk.main_quit()
                return False
            return True
        pix = Gdk.pixbuf_get_from_window(gdkwin, 0, 0, width, height)
        if pix is None:
            return self._grab_tries <= 60
        pix.savev(self.preview, "png", [], [])
        print(f"preview {self.preview} {width}x{height} snaps {self.store.count()}")
        Gtk.main_quit()
        return False


def _load_cfg() -> dict:
    path = data_dir() / "config.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _css() -> None:
    provider = Gtk.CssProvider()
    provider.load_from_data(
        b"""
        window, box { background-color: #0e1116; }
        label { color: #d5dbe3; }
        button.tf {
            background: #1a1f29;
            color: #c5ccd6;
            border: 1px solid #2c3444;
            border-radius: 3px;
            padding: 3px 9px;
            box-shadow: none;
        }
        button.tf:checked {
            background: #3a3118;
            color: #ffe7a3;
            border-color: #a6843a;
        }
        checkbutton label { color: #c5ccd6; }
        scale { min-height: 22px; }
        scale trough { min-height: 4px; background: #2a3140; }
        scale highlight { background: #c6a15a; }
        scale slider { background: #f0d48a; min-width: 14px; min-height: 14px; }
        """
    )
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(),
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )


def main():
    parser = argparse.ArgumentParser(description="Карта лимитных скоплений BTC")
    parser.add_argument("--preview", metavar="PNG", help="сохранить снимок окна и выйти")
    parser.add_argument("--check", action="store_true", help="проверить биржи и выйти")
    args = parser.parse_args()
    if args.check:
        from feeds import run_check

        raise SystemExit(run_check())

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda: Gtk.main_quit() or False)
    GLib.set_prgname("btc-liquidity")
    settings = Gtk.Settings.get_default()
    if settings is not None:
        settings.set_property("gtk-application-prefer-dark-theme", True)
    _css()
    window = MainWindow(preview=args.preview)
    window.show_all()
    window.chart.grab_focus()
    Gtk.main()


if __name__ == "__main__":
    main()
