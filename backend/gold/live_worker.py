"""Separately armed Gold 15-minute pilot using Polymarket market-data streams."""
from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal
import fcntl
import logging
import os
import signal
import sqlite3
import sys
import time

import httpx

from . import data_directory
from .live_venue import GoldLiveVenue
from .market_data import LIVE_SETTINGS, PRODUCT, GoldSignals, collect_market_data
from ..trading.venue import BASE, ReadOnlyVenueClient
from ..updown.feed import Feed
from ..wti.live_books import EXCHANGE_MAX_AGE
from ..wti.live_store import LiveStore, live_path
from ..wti.live_venue import VenueError
from ..wti.live_worker import STREAM_MODE, Pilot, begin_pilot, decimal, live_pilot_in_use, resume_exclusive_pilot, run_pilot
from ..wti.replay_capture import MarketStream, StreamBookSource
from ..wti.tape import Tape, tape_path


LOG = logging.getLogger(__name__)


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

    def model_exit_limit(self, trade, entry, book, now):
        window, inputs = self.stream_signals.reference(now)
        if window is None or window.slug != trade["slug"] or window.end != trade["window_end"]:
            return None
        return self.stream_signals.model_exit_limit(window, inputs, book, entry["request"]["side"], window.theta, now)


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
                source = StreamBookSource(market_key=PRODUCT.key)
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
        collector = collect_market_data(
            pilot.stream_signals, stream, tape, feed, stop,
            entries_allowed=lambda: store.enabled(pilot.entries_allowed) and not live_pilot_in_use(pilot.other_journal),
            active=lambda: store.active_trade() is not None,
        )
        tasks = (asyncio.create_task(collector), asyncio.create_task(run_pilot(store, pilot, enabled, message, stop)))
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
