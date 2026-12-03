from dataclasses import replace
from decimal import Decimal
import asyncio
import time

from backend.gold.live_worker import GoldPilot, resume_gold, run
from backend.gold.market_data import GoldInputs, GoldSignals
from backend.updown.strategy import Book, Window
from backend.wti.live_store import LiveStore, live_path
from backend.wti.live_worker import live_pilot_in_use
from backend.wti.replay_capture import StreamBookSource


START = 1_800_000_000
NOW = START + 300


def test_gold_signal_uses_its_own_fresh_book_and_reference():
    window = Window("gold", "gold-market", START, START + 900, 100., "MARKET_STATUS_OPEN", .095,
                    rule="point", minimum_quantity="0.1", price_tick="0.01")
    book = Book(((.58, 100),), ((.60, 100),), NOW - 1, NOW - 1)
    reference = GoldInputs(NOW - 1, 101., .0001, 101., NOW - 1)
    signal = GoldSignals(lambda slug: (book if slug == window.slug else None, False), lambda: NOW)
    assert signal.evaluate(window, reference).intent.side == "UP"
    assert signal.evaluate(replace(window, asset="wti"), reference).intent is None
    assert signal.evaluate(window, replace(reference, index_at=NOW - 11)).intent is None
    assert signal.evaluate(window, replace(reference, coinbase=110.)).intent is None
    signal.snapshot = lambda _: (replace(book, exchange_at=NOW - 6), False)
    assert signal.evaluate(window, reference).intent is None


def test_gold_stream_accepts_only_gold_frames_and_honors_reconnect():
    window = Window("gold", "gold-market", START, START + 900, 100., "MARKET_STATUS_OPEN", .095,
                    rule="point", minimum_quantity="0.1", price_tick="0.01")
    source = StreamBookSource(clock=lambda: NOW, market_key="gold-15m")
    generation = source.begin(window)
    source.set_connected(generation, True)
    payload = {"yes_bids": [[.50, 5.]], "yes_offers": [[.51, 4.]], "at": NOW, "exchange_at": NOW - 1}
    source.observe(generation, ("wrong-slug", NOW, "stream", "book", payload))
    assert source.snapshot(window.slug)[0] is None
    source.observe(generation, (window.slug, NOW, "stream", "book", payload))
    assert source.snapshot(window.slug)[0].side_asks("UP")[0][0] == .51
    source.set_connected(generation, False)
    assert source.snapshot(window.slug)[0] is None


def test_gold_model_early_exit_retains_chief_fee_adjusted_threshold():
    window = Window("gold", "gold-market", START, START + 900, 100., "MARKET_STATUS_OPEN", .095,
                    rule="point", minimum_quantity="0.1", price_tick="0.01")
    inputs = GoldInputs(NOW - 1, 100., .0001, None, NOW - 1)
    book = Book(((.56, 10), (.54, 10), (.53, 10)), ((.57, 10),), NOW - 1, NOW - 1)
    assert GoldSignals.model_exit_limit(window, inputs, book, "UP", .095, NOW) == Decimal("0.54")
    assert GoldSignals.model_exit_limit(window, inputs, book, "UP", .095, NOW + 30) is None


def test_gold_live_starts_paused_even_with_the_enable_flag(monkeypatch, tmp_path):
    monkeypatch.setenv("GOLD_LIVE_ENABLED", "true")
    monkeypatch.delenv("GOLD_LIVE_KEY_ID", raising=False)
    monkeypatch.delenv("GOLD_LIVE_SECRET_KEY", raising=False)
    store = LiveStore(live_path(tmp_path))

    async def check():
        stop = asyncio.Event()
        task = asyncio.create_task(run(tmp_path, store, stop))
        await asyncio.sleep(.05)
        stop.set()
        await task

    asyncio.run(check())
    status = store.status()
    assert status["paused"] and status["last_heartbeat"] and not status["worker_configured"]
    assert not resume_gold(store, None, time.time())
    assert store.events(0, 10)["events"][0]["kind"] == "paused"


def test_gold_pilot_needs_a_funded_run_and_waits_for_other_pilot(tmp_path):
    path = tmp_path / "gold"
    store = LiveStore(live_path(path))
    peer = LiveStore(live_path(tmp_path / "wti"))
    pilot = GoldPilot(store, None, None, path, Decimal(12), StreamBookSource(), enabled=True, clock=lambda: NOW)
    asyncio.run(pilot.tick())
    assert not pilot.entries_allowed and pilot.report["state"] == "paused"

    store.disable(NOW - 3, "New entries stopped by the operator.")
    store.heartbeat(NOW - 3, {"worker_configured": True, "entries_configured": True})
    funded, _ = store.start_pilot("gold-test", Decimal(12), NOW - 2, Decimal(12))
    store.heartbeat(NOW - 1, {"worker_configured": True, "entries_configured": True, "pilot_budget": "12",
                              "pilot_run_key": funded["pilot_key"]})
    peer.heartbeat(NOW, {"worker_configured": True, "entries_configured": True})
    assert live_pilot_in_use(peer.path)
    assert not resume_gold(store, peer.path, NOW)
    peer.disable(NOW, "New entries stopped by the operator.")
    assert not live_pilot_in_use(peer.path) and resume_gold(store, peer.path, NOW)
    peer.heartbeat(NOW, {"worker_configured": True, "entries_configured": True})
    assert live_pilot_in_use(store.path)
