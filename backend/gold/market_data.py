"""Share verified Gold market data and the point-settlement strategy across execution modes."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import math
import sqlite3
import time

import httpx

from . import SETTINGS
from ..updown.feed import FeedError
from ..updown.model import fair_up_point, sigma_per_second, taker_fee
from ..updown.strategy import gold_products
from ..wti.live_books import usable
from ..wti.oil_d_shadow_strategy import ShadowDecision, signal_for_quote


PRODUCT, = gold_products(("15m",))
LIVE_SETTINGS = replace(SETTINGS, products=(PRODUCT,), max_index_age=min(10, SETTINGS.max_index_age))
DATA_ERRORS = (FeedError, httpx.HTTPError, TimeoutError, KeyError, ValueError, ArithmeticError)
PRICE_SAMPLE_SECONDS = 5
MARKET_RETRY_SECONDS = 30
COLLECT_ERRORS = (*DATA_ERRORS, sqlite3.Error, OSError)


def market_slug(start):
    stamp = datetime.fromtimestamp(start, timezone.utc)
    return f"cpausp-gold-updown-15m-{stamp:%Y-%m-%d-%H%Mz}"


@dataclass(frozen=True)
class GoldInputs:
    index_at: float
    index: float
    sigma: float
    coinbase: float | None
    checked_at: float


class GoldSignals:
    def __init__(self, snapshot, clock=time.time):
        self.snapshot, self.clock = snapshot, clock
        self.latest = (None, None)
        self.reason = "Waiting for Gold market data."

    def reference(self, now):
        return self.latest

    @staticmethod
    def is_entry_window(window, now):
        return (window is not None and window.key == PRODUCT.key and window.end - window.start == PRODUCT.seconds
                and window.status == "MARKET_STATUS_OPEN" and window.price_to_beat is not None
                and math.isfinite(window.price_to_beat) and window.price_to_beat > 0
                and LIVE_SETTINGS.entry_after_seconds <= now - window.start
                and now < window.end - LIVE_SETTINGS.entry_before_end_seconds)

    @staticmethod
    def inputs_are_current(inputs, now):
        return (inputs is not None and 0 <= now - inputs.index_at <= LIVE_SETTINGS.max_index_age
                and 0 <= now - inputs.checked_at <= LIVE_SETTINGS.max_index_age
                and all(math.isfinite(value) and value > 0 for value in (inputs.index, inputs.sigma)))

    @staticmethod
    def entry_hold(window, inputs, now):
        if inputs.coinbase is None or not math.isfinite(inputs.coinbase) or inputs.coinbase <= 0:
            return "Waiting for a fresh PAXG cross-check."
        if abs(inputs.coinbase / inputs.index - 1) > LIVE_SETTINGS.coinbase_max_gap:
            return "PAXG and the Gold settlement index disagree."

    @classmethod
    def fair_value(cls, window, inputs, now):
        if (window is None or window.key != PRODUCT.key or not window.start <= now < window.end
                or not window.price_to_beat or not math.isfinite(window.price_to_beat)
                or window.price_to_beat <= 0 or not cls.inputs_are_current(inputs, now)):
            return None
        return fair_up_point(window.price_to_beat, inputs.index, window.end - now, inputs.sigma)

    @classmethod
    def model_exit_limit(cls, window, inputs, book, side, theta, now):
        """The Chief Gold desk's after-fee early exit, with the qualifying bid as its floor."""
        fair = cls.fair_value(window, inputs, now)
        if fair is None or book is None or not usable(book, now):
            return None
        fair_side = fair if side == "UP" else 1 - fair
        limit = None
        for price, _ in book.side_bids(side):
            if price - taker_fee(price, float(theta)) < fair_side + LIVE_SETTINGS.take_profit_edge:
                break
            limit = Decimal(str(price))
        return limit

    def evaluate(self, window, inputs):
        now = self.clock()
        if not self.is_entry_window(window, now):
            return ShadowDecision("Outside the Gold entry window.")
        book, halted = self.snapshot(window.slug)
        if halted or book is None or not usable(book, now):
            return ShadowDecision("Waiting for a fresh Gold WebSocket book.")
        if not self.inputs_are_current(inputs, now):
            return ShadowDecision(self.reason if inputs is None else "Gold reference prices are stale or invalid.")
        if hold := self.entry_hold(window, inputs, now):
            return ShadowDecision(hold)
        if not (window.minimum_quantity and window.price_tick):
            return ShadowDecision("Gold contract increments are unavailable.")
        fair = self.fair_value(window, inputs, now)
        return signal_for_quote(window, book, now=now, fair_up=fair, settings=LIVE_SETTINGS,
                                balance=100, open_stake=0, today_pnl=0,
                                minimum_quantity=window.minimum_quantity, market_key=PRODUCT.key)


async def collect_market_data(signals, stream, tape, feed, stop, *, entries_allowed, active, clock=time.time):
    window = None
    next_lookup = next_price = 0.
    stream_task = None
    try:
        while not stop.is_set():
            now = clock()
            start = PRODUCT.current_start(now)
            monitoring = stream.configured and (entries_allowed() or active())
            if not monitoring or (window is not None and start != window.start):
                if stream_task is not None:
                    stream_task.cancel()
                    await asyncio.gather(stream_task, return_exceptions=True)
                    stream_task = None
                window = None
                signals.latest = (None, None)
                next_lookup = 0.
            if monitoring and window is None and now >= next_lookup:
                next_lookup = now + MARKET_RETRY_SECONDS
                try:
                    current = await feed.window(PRODUCT, start)
                    if (current.start != start or current.end != start + PRODUCT.seconds or current.key != PRODUCT.key
                            or current.status != "MARKET_STATUS_OPEN" or current.price_to_beat is None
                            or not current.minimum_quantity or not current.price_tick
                            or current.slug != market_slug(start)):
                        raise FeedError("No open Gold 15-minute market for this window.")
                    await asyncio.to_thread(tape.record_window, current)
                    window = current
                    signals.latest = (window, None)
                    stream_task = asyncio.create_task(stream.run(window))
                except COLLECT_ERRORS:
                    signals.reason = "Waiting for the current Gold 15-minute market."
            if stream_task is not None and stream_task.done():
                stream_task.result()
                stream_task = None
                window = None
            now = clock()
            if (monitoring and window is not None and (active() or GoldSignals.is_entry_window(window, now))
                    and now >= next_price):
                next_price = now + PRICE_SAMPLE_SECONDS
                book, halted = signals.snapshot(window.slug)
                if not halted and book is not None and usable(book, now):
                    ids = [PRODUCT.index_id]
                    results = await asyncio.gather(feed.seconds(ids), feed.minutes(ids),
                                                   feed.coinbase(PRODUCT.coinbase), return_exceptions=True)
                    seconds, minutes, coinbase = results
                    if any(isinstance(value, BaseException) for value in (seconds, minutes)):
                        signals.latest = (window, None)
                        signals.reason = "Gold reference data is unavailable."
                    else:
                        if isinstance(coinbase, BaseException):
                            coinbase = None
                        recent, closes = seconds.get(PRODUCT.symbol), minutes.get(PRODUCT.symbol)
                        try:
                            at, price = recent[-1]
                            sigma = sigma_per_second([p for _, p in closes[-121:]])
                        except (TypeError, ValueError, ArithmeticError, IndexError):
                            signals.latest = (window, None)
                            signals.reason = "Gold reference history is incomplete."
                        else:
                            inputs = GoldInputs(at, price, sigma, coinbase, clock())
                            signals.latest = (window, inputs)
            try:
                await asyncio.wait_for(stop.wait(), timeout=1)
            except TimeoutError:
                pass
    finally:
        if stream_task is not None:
            stream_task.cancel()
            await asyncio.gather(stream_task, return_exceptions=True)
