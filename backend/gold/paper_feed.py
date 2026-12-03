"""Gold paper runner using the market-data access already mounted in the WTI worker."""
import asyncio
import logging
import time

import httpx

from . import GOLD_PAPER_ENTRY_CAP, GOLD_PAPER_LOSS_CAP, data_directory
from .market_data import PRODUCT, GoldSignals, collect_market_data
from .paper_execution import run_paper_account
from ..trading.venue import BASE, ReadOnlyVenueClient
from ..updown.feed import Feed
from ..wti.live_store import live_path
from ..wti.oil_d_paper_store import PaperAccount, paper_path
from ..wti.replay_capture import MarketStream, StreamBookSource
from ..wti.tape import Tape, tape_path


LOG = logging.getLogger(__name__)


async def run_gold_paper_feed(*, credentials, stop):
    while not stop.is_set():
        try:
            await _run(credentials, stop)
        except Exception:
            LOG.exception("Gold paper feed stopped unexpectedly; restarting after a delay.")
        if not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=10)
            except TimeoutError:
                pass


async def _run(credentials, stop):
    directory = data_directory()
    journal = live_path(directory)
    paper_journal = paper_path(directory)
    store = await asyncio.to_thread(PaperAccount, paper_journal, time.time(), live_journal=journal,
                                    entry_cap=GOLD_PAPER_ENTRY_CAP, loss_cap=GOLD_PAPER_LOSS_CAP)
    tape = await asyncio.to_thread(Tape, tape_path(paper_journal.parent))
    source = StreamBookSource(market_key=PRODUCT.key)
    stream = MarketStream(tape, time.time, credentials, quote_source=source, label="Gold paper")
    signals = GoldSignals(source.snapshot)
    if not stream.configured:
        signals.reason = "Gold paper is waiting for market-data streaming access."
    async with httpx.AsyncClient(base_url=BASE, timeout=2) as public, httpx.AsyncClient(timeout=2) as external:
        feed = Feed(ReadOnlyVenueClient(public, min_interval=.2, max_retries=0), external)
        collect = collect_market_data(signals, stream, tape, feed, stop,
                                      entries_allowed=lambda: store.entry_gate()[0], active=lambda: store.active() is not None)
        run = run_paper_account(directory, stop, signals, source, feed, live_journal=journal, store=store)
        tasks = (asyncio.create_task(collect), asyncio.create_task(run))
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
