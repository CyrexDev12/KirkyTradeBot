"""Separately armed Gold 15-minute pilot using Polymarket market-data streams."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, replace
from decimal import Decimal
import fcntl
import logging
import math
import os
import signal
import sqlite3
import sys
import time

import httpx

from . import SETTINGS, data_directory
from .live_venue import GoldLiveVenue
from ..trading.venue import BASE, ReadOnlyVenueClient
from ..updown.feed import Feed, FeedError
from ..updown.model import fair_up_point, sigma_per_second
from ..updown.strategy import gold_products
from ..wti.live_books import EXCHANGE_MAX_AGE, usable
from ..wti.live_store import LiveStore, live_path
from ..wti.live_venue import VenueError
from ..wti.live_worker import STREAM_MODE, Pilot, begin_pilot, decimal, live_pilot_in_use, resume_exclusive_pilot, run_pilot
from ..wti.oil_d_shadow_strategy import ShadowDecision, signal_for_quote
from ..wti.replay_capture import MarketStream, StreamBookSource
from ..wti.tape import Tape, tape_path


LOG = logging.getLogger(__name__)
PRODUCT, = gold_products(("15m",))
LIVE_SETTINGS = replace(SETTINGS, products=(PRODUCT,), max_index_age=min(10, SETTINGS.max_index_age))
DATA_ERRORS = (FeedError, httpx.HTTPError, TimeoutError, KeyError, ValueError, ArithmeticError)
PRICE_SAMPLE_SECONDS = 5
MARKET_RETRY_SECONDS = 30
COLLECT_ERRORS = (*DATA_ERRORS, VenueError, sqlite3.Error, OSError)


@dataclass(frozen=True)
class GoldInputs:
    index_at: float
    index: float
    sigma: float
    coinbase: float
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
                and all(math.isfinite(value) and value > 0 for value in (inputs.index, inputs.sigma, inputs.coinbase)))

    @staticmethod
    def entry_hold(window, inputs, now):
        if abs(inputs.coinbase / inputs.index - 1) > LIVE_SETTINGS.coinbase_max_gap:
            return "PAXG and the Gold settlement index disagree."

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
        fair = fair_up_point(window.price_to_beat, inputs.index, window.end - now, inputs.sigma)
        return signal_for_quote(window, book, now=now, fair_up=fair, settings=LIVE_SETTINGS,
                                balance=100, open_stake=0, today_pnl=0,
                                minimum_quantity=window.minimum_quantity, market_key=PRODUCT.key)


class GoldPilot(Pilot):
    label = "Gold"
    reference_label = "Gold"
    model = "Gold point settlement"
    market = PRODUCT.key
    entry_exchange_max_age = EXCHANGE_MAX_AGE
    cuck_enabled = False
    fifteen_enabled = True
    settings = LIVE_SETTINGS
    product = PRODUCT

    def __init__(self, store, venue, feed, directory, amount, stream, *, enabled=False, clock=time.time):
        self.activation_enabled = enabled
        self._initialize_execution(store, venue, feed, directory, amount, clock, False, stream.snapshot,
                                   STREAM_MODE, live_path(directory.parent / "wti"))
        self.stream_signals = GoldSignals(stream.snapshot, clock)

    async def tick(self):
        self.entries_allowed = self.activation_enabled and self.store.active_pilot() is not None
        await super().tick()
        self.report["funded_pilot_configured"] = self.pilot_run is not None
        self.report["stream_signal_check"] = self.stream_check or self.stream_signals.reason

    def product_for(self, start, end):
        if end - start != PRODUCT.seconds:
            raise VenueError("Gold live settlement requires the original 15-minute window.")
        return self.product

    def compare_paper(self, closed):
        return {}


async def collect_market_data(pilot, stream, tape, stop):
    window = None
    next_lookup = next_price = 0.
    stream_task = None
    try:
        while not stop.is_set():
            now = pilot.clock()
            start = PRODUCT.current_start(now)
            monitoring = pilot.activation_enabled or pilot.store.active_trade() is not None
            if not monitoring or (window is not None and start != window.start):
                if stream_task is not None:
                    stream_task.cancel()
                    await asyncio.gather(stream_task, return_exceptions=True)
                    stream_task = None
                window = None
                pilot.stream_signals.latest = (None, None)
                next_lookup = 0.
            if monitoring and window is None and now >= next_lookup:
                next_lookup = now + MARKET_RETRY_SECONDS
                try:
                    current = await pilot.feed.window(PRODUCT, start)
                    if (current.start != start or current.end != start + PRODUCT.seconds or current.key != PRODUCT.key
                            or current.status != "MARKET_STATUS_OPEN" or current.price_to_beat is None
                            or not current.minimum_quantity or not current.price_tick
                            or pilot.venue._window_end(current.slug) != current.end):
                        raise FeedError("No open Gold 15-minute market for this window.")
                    await asyncio.to_thread(tape.record_window, current)
                    window = current
                    pilot.stream_signals.latest = (window, None)
                    stream_task = asyncio.create_task(stream.run(window))
                except COLLECT_ERRORS:
                    pilot.stream_signals.reason = "Waiting for the current Gold 15-minute market."
            if stream_task is not None and stream_task.done():
                stream_task.result()
                stream_task = None
                window = None
            now = pilot.clock()
            if (pilot.store.enabled(pilot.entries_allowed) and GoldSignals.is_entry_window(window, now)
                    and now >= next_price and not live_pilot_in_use(pilot.other_journal)):
                next_price = now + PRICE_SAMPLE_SECONDS
                book, halted = pilot.stream_signals.snapshot(window.slug)
                if not halted and book is not None and usable(book, now):
                    ids = [PRODUCT.index_id]
                    results = await asyncio.gather(pilot.feed.seconds(ids), pilot.feed.minutes(ids),
                                                   pilot.feed.coinbase(PRODUCT.coinbase), return_exceptions=True)
                    if any(isinstance(value, BaseException) for value in results):
                        pilot.stream_signals.latest = (window, None)
                        pilot.stream_signals.reason = "Gold reference data is unavailable."
                    else:
                        seconds, minutes, coinbase = results
                        recent, closes = seconds.get(PRODUCT.symbol), minutes.get(PRODUCT.symbol)
                        try:
                            at, price = recent[-1]
                            sigma = sigma_per_second([p for _, p in closes[-121:]])
                        except (TypeError, ValueError, ArithmeticError, IndexError):
                            pilot.stream_signals.latest = (window, None)
                            pilot.stream_signals.reason = "Gold reference history is incomplete."
                        else:
                            inputs = GoldInputs(at, price, sigma, coinbase, pilot.clock())
                            pilot.stream_signals.latest = (window, inputs)
            try:
                await asyncio.wait_for(stop.wait(), timeout=1)
            except TimeoutError:
                pass
    finally:
        if stream_task is not None:
            stream_task.cancel()
            await asyncio.gather(stream_task, return_exceptions=True)


def configuration():
    key, secret = (os.getenv(name, "").strip() for name in ("GOLD_LIVE_KEY_ID", "GOLD_LIVE_SECRET_KEY"))
    enabled = os.getenv("GOLD_LIVE_ENABLED", "false").strip().lower() == "true"
    amount = decimal(os.getenv("GOLD_LIVE_BUDGET_USD", "12"))
    if not 0 < amount <= 12:
        raise ValueError("The Gold live budget must be greater than $0 and at most $12.")
    return key, secret, enabled, amount


async def run(directory, store, stop):
    if store.active_pilot() is None:
        store.disable(time.time(), "New entries stopped by default for the Gold live pilot.")
    async with httpx.AsyncClient(timeout=3, follow_redirects=False) as private, \
            httpx.AsyncClient(base_url=BASE, timeout=2) as public, httpx.AsyncClient(timeout=2) as external:
        pilot = None
        message = "Gold live credentials are not configured."
        try:
            key, secret, enabled, amount = configuration()
            if key and secret:
                venue = GoldLiveVenue(private, key, secret)
                feed = Feed(ReadOnlyVenueClient(public, min_interval=.2, max_retries=0), external)
                source = StreamBookSource()
                tape = Tape(tape_path(directory))
                stream = MarketStream(tape, time.time, (key, secret), quote_source=source,
                                      label="Gold live", credential_env=None)
                if stream.configured:
                    pilot = GoldPilot(store, venue, feed, directory, amount, source, enabled=enabled)
        except (ValueError, ArithmeticError, VenueError):
            message = "Gold live configuration is invalid. Check its dedicated credentials and budget."
        if pilot is None:
            await run_pilot(store, None, False, message, stop)
            return
        tasks = (asyncio.create_task(collect_market_data(pilot, stream, tape, stop)),
                 asyncio.create_task(run_pilot(store, pilot, enabled, message, stop)))
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def serve():
    directory = data_directory()
    path = live_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        await run(directory, LiveStore(path), stop)


async def configure_pilot(key, budget):
    directory = data_directory()
    account_key, secret, enabled, cap = configuration()
    if not (account_key and secret and enabled):
        raise ValueError("Configure and enable the Gold worker before preparing a funded pilot.")
    if live_pilot_in_use(live_path(directory.parent / "wti")):
        raise ValueError("Pause the other live pilot and resolve its exposure first.")
    async with httpx.AsyncClient(timeout=3, follow_redirects=False) as private:
        venue = GoldLiveVenue(private, account_key, secret)
        return await begin_pilot(LiveStore(live_path(directory)), venue, key, budget, configured_cap=cap)


def resume_gold(store, other_journal, at):
    return store.active_pilot() is not None and resume_exclusive_pilot(store, other_journal, at)


def main():
    logging.basicConfig(level=logging.INFO)
    if len(sys.argv) == 1:
        asyncio.run(serve())
        return
    parser = argparse.ArgumentParser(description="Prepare or resume the separately configured Gold live pilot.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--begin-pilot", metavar="KEY")
    mode.add_argument("--resume-operator-pause", action="store_true")
    parser.add_argument("--budget-usd")
    args = parser.parse_args()
    try:
        if args.begin_pilot:
            if args.budget_usd is None:
                parser.error("--begin-pilot requires --budget-usd")
            asyncio.run(configure_pilot(args.begin_pilot, decimal(args.budget_usd)))
            print("Gold pilot configured. Entries remain paused.")
        else:
            directory = data_directory()
            if not resume_gold(LiveStore(live_path(directory)), live_path(directory.parent / "wti"), time.time()):
                raise ValueError("Check the funded pilot, current heartbeat, operator pause, and other live exposure.")
            print("Gold live entries resumed.")
    except (ValueError, ArithmeticError, VenueError, TimeoutError, httpx.HTTPError, OSError, sqlite3.Error) as exc:
        raise SystemExit(f"Gold pilot state was not changed. {exc}") from None


if __name__ == "__main__":
    main()
