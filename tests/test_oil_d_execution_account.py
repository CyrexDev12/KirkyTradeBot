import asyncio
from contextlib import closing
from decimal import Decimal
import json
import sqlite3
from dataclasses import asdict, replace
from threading import Event as ThreadEvent
from types import SimpleNamespace

import pytest
from backend.updown.strategy import Book, Window
from backend.wti.oil_d_paper import ENTRY_TRANSPORT_SECONDS, OilDPaper, paper_scalp_policy
from backend.wti.oil_d_quote_coverage import QuoteCoverage, report as coverage_report
from backend.wti.oil_d_scalp import POLICIES
from backend.wti.oil_d_scalp_data import MAX_REFERENCE_AGE, ScalpData
from backend.wti.live_store import LiveStore, live_path
from backend.wti.oil_d_paper_store import PAPER_ENTRY_CAP, PaperAccount, events, paper_path, report
from backend.wti.oil_d_shadow_inputs import ShadowInputs, publish_shadow_inputs
from backend.wti.tape import Tape, tape_path


WINDOW = Window("wti", "wti-15m-first", 900, 1800, 80, "MARKET_STATUS_OPEN", .095, rule="point",
                minimum_quantity="0.01", price_tick="0.01")


def paper_store(directory, now=1000, *, paused=True):
    live = LiveStore(live_path(directory))
    if paused:
        live.disable(now - 10, "New entries stopped by fixture")
    return PaperAccount(paper_path(directory), now, live_journal=live.path)


def resume_live(store, now):
    live = LiveStore(store.live_journal)
    live.heartbeat(now, {"worker_configured": True, "entries_configured": True})
    assert live.resume_operator_pause(now)
    return live


def scenario(directory, *, paused=True):
    now, quotes, paid = [1000.0], [None, False], [None]
    Tape(tape_path(directory)).record_window(WINDOW)
    publish_shadow_inputs(directory, ShadowInputs(1000, 1000, 81.0, (80.0,) * 121, None, None))
    store = paper_store(directory, now[0], paused=paused)

    def snapshot(slug):
        assert slug == WINDOW.slug
        return tuple(quotes)

    async def settlement(slug, start, end, at):
        assert (slug, start, end) == (WINDOW.slug, 900, 1800) and at >= end
        return paid[0]

    def create_runner():
        runner = OilDPaper(directory, store, snapshot, settlement, clock=lambda: now[0])
        runner.signal_source.model.model_d = lambda *args: .95
        return runner

    def quote(at, bid=.46, ask=.50, size=100):
        now[0] = at
        quotes[:] = [Book(((bid, size),), ((ask, size),), at, at, sequence=round(at * 1000)), False]

    async def send(runner):
        quote(1000)
        await runner.tick()
        assert runner.pending is not None
        _, intent = runner.pending
        quote(intent.ready_at)
        await runner.tick()
        active = store.active()
        assert active["state"] == "sent"
        assert active["sent_at"] + ENTRY_TRANSPORT_SECONDS == active["payload"]["arrival_due"]
        assert Decimal("1.00") < Decimal(active["payload"]["reserved_amount"]) <= PAPER_ENTRY_CAP
        return active["payload"]["arrival_due"]

    return now, paid, store, create_runner, quote, send


def test_order_uses_arrival_depth_and_waits_for_official_residual_payout_after_restart(tmp_path):
    now, paid, store, create_runner, quote, send = scenario(tmp_path)

    async def exercise():
        runner = create_runner()
        arrival = await send(runner)
        quote(arrival - .01, ask=.48, size=.51)
        await runner.tick()
        assert store.active()["state"] == "sent"
        quote(arrival, ask=.49, size=.63)
        await runner.tick()
        active = store.active()
        fill = active["payload"]["entry"]
        assert active["state"] == "open" and fill["outcome"] == "partial"
        assert (fill["filled_quantity"], fill["average_price"], fill["arrival_at"]) == ("0.63", "0.49", arrival)
        assert report(store.path, 0, now[0])["buying_power"] < Decimal("100")

        quote(arrival + 1)
        await runner.tick()
        assert store.active()["payload"]["exit_events"][-1]["kind"] == "target_submitted"
        runner = create_runner()
        quote(arrival + 2, bid=.48, ask=.51)
        await runner.tick()
        assert store.active()["payload"]["exit_events"][-1]["kind"] == "target_working"

        now[0] = 1800
        await runner.tick()
        assert store.active()["state"] == "settling" and store.realized() == 0
        paid[0] = Decimal(1)
        now[0] += 1
        await runner.tick()
        assert store.active() is None
        expected = Decimal("0.63") - Decimal(fill["gross"]) - Decimal(fill["fee"])
        assert store.realized() == expected
        result = report(store.path, 0, now[0], detail=True)
        assert result["closed_in_period"] == 1 and result["closed_with_coverage_gap"] == 1
        assert result["trades"][0]["payload"]["exit_events"][-1]["kind"] == "settled"
        now[0] += 5
        await create_runner().tick()
        assert store.realized() == expected
        outbox = events(store.path)
        kinds = [item["kind"] for item in outbox["events"]]
        assert kinds.count("entry_sent") == kinds.count("entry_partial") == 1
        assert kinds.count("settlement") == kinds.count("trade_closed") == 1
        assert all("balance" in item and "realized_pnl" in item for item in outbox["events"])
        closed = next(item for item in outbox["events"] if item["kind"] == "trade_closed")
        assert Decimal(closed["net_pnl"]) == Decimal(closed["realized_pnl"]) == expected
        assert Decimal(closed["balance"]) == Decimal(100) + expected
        assert events(store.path, after=closed["id"])["events"] == []

    asyncio.run(exercise())


def test_zero_fill_and_interrupted_order_both_consume_the_window(tmp_path):
    for case in ("zero", "restart"):
        directory = tmp_path / case
        now, _, store, create_runner, quote, send = scenario(directory)

        async def exercise():
            runner = create_runner()
            arrival = await send(runner)
            quote(arrival, ask=.55)
            operator = create_runner() if case == "restart" else runner
            await operator.tick()
            assert store.active() is None and store.used(WINDOW.start)
            quote(arrival + 1, ask=.49)
            await operator.tick()
            assert operator.pending is None
            result = report(store.path, 0, now[0])
            assert result["entry_outcomes"] == ({"unverified": 1} if case == "restart" else {"no_fill": 1})
            assert result["balance"] == result["buying_power"] == Decimal("100")

        asyncio.run(exercise())


def test_delayed_entry_cannot_fill_after_its_signal_deadline(tmp_path):
    now, _, store, create_runner, quote, send = scenario(tmp_path)

    async def exercise():
        runner = create_runner()
        await send(runner)
        deadline = store.active()["payload"]["signal_deadline"]
        quote(deadline + .1, ask=.49)
        await runner.tick()

        assert store.active() is None and store.used(WINDOW.start)
        result = report(store.path, 0, now[0], detail=True)
        assert result["buying_power"] == Decimal("100.00")
        assert result["entry_outcomes"] == {"expired": 1}
        assert result["trades"][0]["payload"]["entry"]["reason"] == "order_after_cutoff"

    asyncio.run(exercise())


def test_loss_guard_and_closed_pnl_are_durable_and_idempotent(tmp_path):
    store = paper_store(tmp_path)
    path = store.path
    for index in range(2):
        window = replace(WINDOW, slug=f"wti-15m-{index}", start=900 * (index + 1), end=900 * (index + 2))
        now = window.start + 30
        assert not store.send(window, now - 2, now, {"reserved_amount": "10.01"})
        assert store.send(window, now - 2, now, {"reserved_amount": "10.00"})
        active = store.active()
        assert not store.send(replace(window, slug="duplicate"), now, now, {"reserved_amount": ".5"})
        assert store.update(active, now + .5, "open", {})
        opened = store.active()
        assert store.update(opened, now + 1, "closed", {"net_pnl": "-10.00"})
        assert not store.update(opened, now + 2, "closed", {"net_pnl": "-10.00"})
    assert PaperAccount(path, 3000, live_journal=store.live_journal).realized() == Decimal("-20")
    third = replace(WINDOW, slug="another", start=2700, end=3600)
    assert not store.send(third, 2800, 2802, {"reserved_amount": ".5"})
    store.heartbeat(3000, *store.entry_gate())
    result = report(path, 0, 3000)
    assert result["started_at"] == 1000 and result["loss_guard"] and result["balance"] == 80
    assert result["entry_cap"] == Decimal("10.00") and result["loss_cap"] == Decimal("20.00")
    assert not result["entries_allowed"] and result["worker_state"] == "loss_limit"


def test_enabled_live_blocks_paper_and_pause_resume_cancels_pending_order(tmp_path):
    now, _, store, create_runner, quote, send = scenario(tmp_path, paused=False)

    async def exercise():
        runner = create_runner()
        quote(1000)
        await runner.tick()
        waiting = report(store.path, 0, now[0])
        assert runner.pending is None and store.active() is None
        assert waiting["worker_state"] == "standby" and not waiting["entries_allowed"]
        live = LiveStore(store.live_journal)
        assert live.disable(1000, "New entries stopped by fixture")
        arrival = await send(runner)
        quote(arrival - .05)
        resume_live(store, now[0])
        await runner.tick()
        assert store.active() is None and store.used(WINDOW.start)
        quote(arrival)
        await runner.tick()
        result = report(store.path, 0, now[0])
        assert result["entry_outcomes"] == {"canceled": 1} and result["buying_power"] == Decimal(100)
        assert not result["entries_allowed"] and result["worker_reason"] == "live_entries_enabled"
        feed = events(store.path)["events"]
        assert [row["entries_allowed"] for row in feed if row["kind"] == "entry_gate"] == [False, True, False]
        canceled = next(row for row in feed if row["kind"] == "entry_unfilled")
        assert canceled["reason"] == "live_entries_enabled" and canceled["outcome"] == "canceled"

    asyncio.run(exercise())


def test_resume_and_re_pause_invalidates_old_simulated_order_at_commit(tmp_path):
    store = paper_store(tmp_path)
    assert store.send(WINDOW, 1000, 1002, {"side": "UP", "quantity": "1", "reserved_amount": ".5"})
    active = store.active()
    live = resume_live(store, 1002.05)
    assert live.disable(1002.07, "New entries stopped by fixture")
    assert store.update(active, 1002.15, "open", {**active["payload"], "entry": {"outcome": "filled"}})
    assert store.active() is None
    unfilled = events(store.path)["events"][-1]
    assert unfilled["kind"] == "entry_unfilled" and unfilled["reason"] == "live_pause_changed"


def test_filled_paper_position_settles_after_live_resumes(tmp_path):
    now, paid, store, create_runner, quote, send = scenario(tmp_path)

    async def exercise():
        runner = create_runner()
        arrival = await send(runner)
        quote(arrival)
        await runner.tick()
        assert store.active()["state"] == "open"
        resume_live(store, arrival + .2)
        quote(arrival + 1)
        await runner.tick()
        assert store.active()["state"] == "open"
        now[0] = 1801
        paid[0] = Decimal("1")
        await runner.tick()
        now[0] += 1  # A working take-profit must finish cancellation before settlement.
        await runner.tick()
        assert store.active() is None and store.realized() > 0
        assert not report(store.path, 0, now[0])["entries_allowed"]
        assert [row["kind"] for row in events(store.path)["events"]].count("settlement") == 1

    asyncio.run(exercise())


def test_allocation_change_preserves_legacy_history_and_loss_room(tmp_path):
    store = paper_store(tmp_path)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP TABLE events")
        db.execute("DROP TABLE worker_status")
        db.execute("UPDATE account SET realized='-2.00' WHERE id=1")
        db.execute("""INSERT INTO trades VALUES('legacy-window',900,1800,1000,1002,1100,1100,
                      'closed',?)""", (json.dumps({"side": "UP", "net_pnl": "-2.00"}),))
    assert events(store.path) == {"events": [], "latest_id": 0}

    upgraded = PaperAccount(store.path, 3000, live_journal=store.live_journal)
    result = report(store.path, 0, 3000, detail=True)
    assert result["started_at"] == 1000 and result["realized_pnl"] == Decimal("-2.00")
    assert result["starting_budget"] == Decimal("100") and result["balance"] == Decimal("98.00")
    assert not result["loss_guard"]
    assert result["trades"][0]["slug"] == "legacy-window" and result["closed_in_period"] == 1
    assert events(store.path) == {"events": [], "latest_id": 0}
    next_window = replace(WINDOW, slug="new-window", start=1800, end=2700)
    assert not upgraded.send(next_window, 1900, 1902, {"reserved_amount": "10.01"})
    assert upgraded.send(next_window, 1900, 1902, {"reserved_amount": "10.00"})


def test_reserved_stake_shrinks_to_remaining_realized_loss_room(tmp_path):
    store = paper_store(tmp_path)
    for index in range(2):
        window = replace(WINDOW, slug=f"loss-{index}", start=900 * (index + 1), end=900 * (index + 2))
        at = window.start + 30
        assert store.send(window, at - 2, at, {"reserved_amount": "9.75"})
        assert store.update(store.active(), at + 1, "open", {})
        assert store.update(store.active(), at + 2, "closed", {"net_pnl": "-9.75"})
    assert store.realized() == Decimal("-19.50")
    next_window = replace(WINDOW, slug="next", start=2700, end=3600)
    assert not store.send(next_window, 2800, 2802, {"reserved_amount": ".51"})
    assert store.send(next_window, 2800, 2802, {"reserved_amount": ".50"})


def test_fresh_scalp_baseline_archives_history_and_keeps_event_ids_monotonic(tmp_path):
    store = paper_store(tmp_path)
    assert store.send(WINDOW, 1000, 1002, {"reserved_amount": "5"})
    assert store.update(store.active(), 1003, "open", {})
    assert store.update(store.active(), 1004, "closed", {"net_pnl": "-3.25"})
    store.skip("skipped", 1000, 1004, "budget_below_minimum")
    old = report(store.path, 0, 1005)

    archive, started = store.start_baseline("scalp-v1", 1010)
    assert started
    assert report(archive, 0, 1011) == old
    fresh = report(store.path, 0, 1011)
    assert fresh["strategy"] == "scalp-v1"
    assert fresh["balance"] == Decimal("100")
    assert fresh["started_at"] == 1010
    assert fresh["closed_in_period"] == 0
    assert fresh["skip_reasons"] == {}
    assert fresh["latest_id"] == old["latest_id"] + 1
    assert events(store.path, after=old["latest_id"])["events"][0]["kind"] == "baseline_started"
    assert store.start_baseline("scalp-v1", 1020) == (archive, False)
    assert report(store.path, 0, 1021) == fresh


def test_entry_skip_posts_once_and_activity_includes_no_trade_decisions(tmp_path):
    store = paper_store(tmp_path)
    decision_data = ScalpData(tmp_path)
    decision_data.record_decision(1005, WINDOW, None, None, None, "fresh_stream_unavailable", state="flat")
    decision_data.record_decision(1010, WINDOW, None, None, None, "scalp_candidate", state="flat")
    store.heartbeat(1015, True, None)
    store.skip(WINDOW.slug, 1010, 1015, "fresh_book_unavailable", side="UP",
               quantity=Decimal("1"), limit=Decimal(".50"))
    store.skip(WINDOW.slug, 1010, 1017, "signal_expired")
    assert store.activity(1020, decision_data.path) == 1920
    assert store.activity(1030, decision_data.path) == 1920

    notices = events(store.path)["events"]
    skips = [item for item in notices if item["kind"] == "entry_skipped"]
    assert len(skips) == 1
    assert (skips[0]["reason"], skips[0]["side"], skips[0]["limit_price"]) == ("fresh_book_unavailable", "UP", "0.50")
    activity = [item for item in notices if item["kind"] == "activity_update"]
    assert len(activity) == 1
    assert activity[0]["entries_allowed"]
    assert "Orders sent 0 · Entries filled 0 · Skipped signals 1" in activity[0]["message"]
    assert "2 sampled entry checks · 1 skipped checks" in activity[0]["message"]
    assert "fresh_stream_unavailable ×1" in activity[0]["message"]
    assert activity[0]["latest_trade"] is None


def test_activity_reports_baseline_fills_after_their_interval(tmp_path):
    store = paper_store(tmp_path)
    order = {"reserved_amount": "5", "side": "UP"}
    assert store.send(WINDOW, 1000, 1002, order)
    fill = {**order, "entry": {"arrival_at": 1003, "filled_quantity": "1", "average_price": "0.50"}}
    assert store.update(store.active(), 1003, "open", fill)
    assert store.update(store.active(), 1004, "closed", {**fill, "net_pnl": "0.20"})
    store.skip("skipped-signal", 1010, 1015, "fresh_book_unavailable")

    next_window = replace(WINDOW, slug="wti-15m-next", start=1800, end=2700)
    assert store.send(next_window, 1800, 1802, order)
    assert store.update(store.active(), 1803, "no_fill", {**order, "entry": {"filled_quantity": "0"}})
    store.heartbeat(1900, True, None)
    assert store.activity(1900) == 2800
    assert store.activity(2799) == 2800
    assert store.activity(2800) == 3700

    first, second = [item for item in events(store.path)["events"] if item["kind"] == "activity_update"]
    assert first["period_since"] == "1970-01-01T00:16:40+00:00"
    assert "Orders sent 2 · Entries filled 1 · Skipped signals 1 · Trades closed 1" in first["message"]
    assert second["period_since"] == "1970-01-01T00:31:40+00:00"
    assert "Orders sent 0 · Entries filled 0 · Skipped signals 0 · Trades closed 0" in second["message"]
    assert first["baseline_totals"] == second["baseline_totals"] == {
        "orders_sent": 2, "filled_entries": 1, "closed_trades": 1, "skipped_signals": 1,
    }
    assert first["latest_trade"] == second["latest_trade"] == {
        "slug": WINDOW.slug, "side": "UP", "entry_at": "1970-01-01T00:16:43+00:00",
        "filled_quantity": "1", "average_price": "0.50", "state": "closed", "net_pnl": "0.20",
    }


def test_scalp_baseline_rejects_unresolved_paper_and_live_accounts(tmp_path):
    store = paper_store(tmp_path)
    assert store.send(WINDOW, 1000, 1002, {"reserved_amount": "5"})
    with pytest.raises(ValueError, match="paper account"):
        store.start_baseline("scalp-v1", 1010)
    assert store.active()["state"] == "sent"
    assert not list(store.path.parent.glob("paper-archive-*"))

    assert store.update(store.active(), 1011, "no_fill", {})
    with closing(sqlite3.connect(store.live_journal)) as db, db:
        db.execute("UPDATE control SET disabled_at=NULL WHERE id=1")
    with pytest.raises(ValueError, match="Live entries must already be paused"):
        store.start_baseline("scalp-v1", 1020)


def test_scalp_worker_fills_fixed_size_and_records_active_window_observations(tmp_path):
    now, _, store, create_runner, quote, _ = scenario(tmp_path)
    records = []
    runner = create_runner()
    runner.scalp_data = SimpleNamespace(
        reference=lambda at: SimpleNamespace(index_at=at, change_15s=0.25),
        record_decision=lambda *args, **kwargs: records.append((args, kwargs)),
    )

    async def exercise():
        quote(1000, bid=.49)
        await runner.tick()
        assert runner.pending is not None
        quote(runner.pending[1].ready_at, bid=.49)
        await runner.tick()
        assert store.active()["payload"]["strategy"] == "scalp-v1"
        quote(store.active()["payload"]["arrival_due"], bid=.49)
        await runner.tick()
        assert Decimal(store.active()["payload"]["entry"]["filled_quantity"]) == 1
        quote(now[0] + 5, bid=.60, ask=.61)
        await runner.tick()
        await runner.tick()
        quote(now[0] + .25, bid=.60, ask=.61)
        await runner.tick()
        assert store.active() is None
        assert store.realized() > 0
        assert records[0][0][-1] == "scalp_candidate"
        assert any(fields["state"] == "position_active" for _, fields in records)
        assert all(set(fields["lookup_timing"]) == {"contract_seconds", "oil_15s_seconds", "parallel_seconds"}
                   for _, fields in records)

    asyncio.run(exercise())


def test_scalp_inputs_measure_both_legs_and_their_parallel_span(tmp_path):
    now, _, _, create_runner, _, _ = scenario(tmp_path)
    runner = create_runner()
    model_inputs = object()
    oil_reference = object()

    async def exercise():
        loop = asyncio.get_running_loop()
        contract_started, oil_started = asyncio.Event(), asyncio.Event()
        release_contract, release_oil = ThreadEvent(), asyncio.Event()

        def contract_reference(at):
            assert at == now[0]
            loop.call_soon_threadsafe(contract_started.set)
            assert release_contract.wait(timeout=3)
            return WINDOW, model_inputs

        async def oil_move(at):
            assert at == now[0]
            oil_started.set()
            await release_oil.wait()
            return oil_reference

        runner.signal_source.reference = contract_reference
        runner.scalp_reference = oil_move
        lookup = asyncio.create_task(runner.read_scalp_inputs(now[0]))
        try:
            await asyncio.wait_for(asyncio.gather(contract_started.wait(), oil_started.wait()), timeout=2)
            assert not lookup.done()
        finally:
            release_contract.set()
            release_oil.set()
            terms, reference, timing = await lookup

        assert terms == (WINDOW, model_inputs) and reference is oil_reference
        assert set(timing) == {"contract_seconds", "oil_15s_seconds", "parallel_seconds"}
        assert 0 < timing["contract_seconds"] <= timing["parallel_seconds"]
        assert 0 < timing["oil_15s_seconds"] <= timing["parallel_seconds"]

    asyncio.run(exercise())


@pytest.mark.parametrize("source", ("stream", "rest"))
def test_scalp_waits_for_confirmation_and_reuses_at_most_one_rest_request(tmp_path, source):
    now, _, store, create_runner, quote, _ = scenario(tmp_path)
    requests = []
    runner = create_runner()
    runner.scalp_data = SimpleNamespace(
        reference=lambda at: SimpleNamespace(index_at=at, change_15s=0.25),
        record_decision=lambda *args, **kwargs: None,
    )
    runner.coverage = QuoteCoverage(tmp_path)

    async def rest_book(slug):
        requests.append(slug)
        return Book(((.49, 10),), ((.50, 10),), now[0], now[0], requested_at=now[0])

    runner.quote_feed = SimpleNamespace(book=rest_book)

    async def exercise():
        quote(1000, bid=.45)
        await runner.tick()
        assert runner.pending is None
        quote(1000.2, bid=.49)
        await runner.tick(book_changed=True)
        _, intent = runner.pending
        now[0] = intent.ready_at
        await runner.tick()
        assert runner.pending is not None
        assert store.active() is None
        if source == "stream":
            quote(intent.ready_at + .1, bid=.49)
        else:
            now[0] = intent.ready_at + .5
            await runner.tick()
            await asyncio.sleep(0)
        await runner.tick()
        sent = store.active()
        assert sent["payload"]["quote_source_at_send"] == source
        now[0] = sent["payload"]["arrival_due"]
        await runner.tick()
        assert store.active()["payload"]["entry"]["quote_source"] == source
        assert len(requests) == (1 if source == "rest" else 0)
        assert coverage_report(tmp_path, 0, now[0])["sources"] == {source: 1}

    asyncio.run(exercise())


@pytest.mark.parametrize("at_limit_arrives", (False, True))
def test_scalp_shorter_ready_preserves_deadline_and_requires_a_post_ready_ask_at_limit(tmp_path, at_limit_arrives):
    now, _, store, create_runner, quote, _ = scenario(tmp_path)
    move = [0.25]
    runner = create_runner()
    runner.scalp_data = SimpleNamespace(
        reference=lambda at: SimpleNamespace(index_at=at, change_15s=move[0]),
        record_decision=lambda *args, **kwargs: None,
    )
    runner.coverage = QuoteCoverage(tmp_path)

    async def unexpected_rest_book(slug):
        pytest.fail(f"No REST fallback expected for {slug}")

    runner.quote_feed = SimpleNamespace(book=unexpected_rest_book)

    async def exercise():
        quote(1000, bid=.49)
        await runner.tick()
        _, intent = runner.pending
        assert (intent.ready_at, intent.deadline, intent.limit) == (1000.5, 1008, Decimal("0.50"))

        quote(1000.25, bid=.49)
        await runner.tick()
        now[0] = intent.ready_at
        await runner.tick()
        assert runner.pending == (WINDOW, intent) and store.active() is None

        quote(1000.6, bid=.50, ask=.51)
        await runner.tick()
        assert runner.pending == (WINDOW, intent) and store.active() is None
        if not at_limit_arrives:
            now[0] = intent.deadline
            await runner.tick()
            assert runner.pending is None and store.active() is None
            assert report(store.path, 0, now[0])["skip_reasons"] == {"scalp_ask_above_limit": 1}
            return

        move[0] = None
        quote(1000.75, bid=.49)
        await runner.tick()
        assert runner.pending == (WINDOW, intent) and store.active() is None

        move[0] = 0.25
        quote(1000.9, bid=.49)
        await runner.tick()
        sent = store.active()
        assert sent["state"] == "sent" and sent["sent_at"] == 1000.9
        assert Decimal(sent["payload"]["limit"]) == intent.limit
        arrival = sent["payload"]["arrival_due"]
        assert arrival == sent["sent_at"] + .15
        quote(arrival - .01, bid=.49)
        await runner.tick()
        assert store.active()["state"] == "sent"
        quote(arrival, bid=.49)
        await runner.tick()
        filled = store.active()
        assert filled["state"] == "open"
        assert filled["payload"]["entry"]["arrival_at"] == arrival
        assert Decimal(filled["payload"]["entry"]["filled_quantity"]) == 1

    asyncio.run(exercise())
    coverage = coverage_report(tmp_path, 0, now[0])
    assert coverage["fresh_in_time"] == 1 and coverage["ready_to_book_seconds"]["median"] == .1
    at_limit = coverage["at_limit"]
    assert at_limit["tracked_signals"] == 1
    assert at_limit["fresh_at_or_below_limit"] == int(at_limit_arrives)
    assert at_limit["signal_to_book_seconds"]["median"] == (.75 if at_limit_arrives else None)
    assert at_limit["ready_to_book_seconds"]["median"] == (.25 if at_limit_arrives else None)
    assert at_limit["orders_sent"] == at_limit["paper_fills"] == int(at_limit_arrives)


def test_scalp_starts_rest_refresh_while_reference_confirmation_is_pending(tmp_path):
    now, _, store, create_runner, quote, _ = scenario(tmp_path)
    runner = create_runner()
    runner.scalp_data = SimpleNamespace(
        reference=lambda at: SimpleNamespace(index_at=at, change_15s=0.25),
        record_decision=lambda *args, **kwargs: None,
    )
    requests = []

    async def exercise():
        reference_started = asyncio.Event()
        release_reference = asyncio.Event()
        rest_started = asyncio.Event()

        async def rest_book(slug):
            requests.append(slug)
            rest_started.set()
            return Book(((.49, 10),), ((.50, 10),), now[0], now[0], requested_at=now[0])

        async def delayed_reference(_):
            reference_started.set()
            await release_reference.wait()
            return SimpleNamespace(index_at=now[0], change_15s=0.25)

        runner.quote_feed = SimpleNamespace(book=rest_book)
        quote(1000, bid=.49)
        await runner.tick()
        _, intent = runner.pending
        runner.scalp_reference = delayed_reference
        now[0] = intent.ready_at + .5
        confirmation = asyncio.create_task(runner.tick())
        try:
            await asyncio.wait_for(reference_started.wait(), timeout=1)
            await asyncio.wait_for(rest_started.wait(), timeout=1)
            assert store.active() is None
        finally:
            release_reference.set()
            await confirmation
            if runner.rest_task is not None:
                await runner.rest_task

        if store.active() is None:
            await runner.tick()
        sent = store.active()
        assert sent is not None and sent["state"] == "sent"
        assert sent["payload"]["quote_source_at_send"] == "rest"
        assert requests == [WINDOW.slug]

    asyncio.run(exercise())


@pytest.mark.parametrize("recovers", (True, False))
def test_scalp_retries_missing_reference_only_until_signal_deadline(tmp_path, recovers):
    now, _, store, create_runner, quote, _ = scenario(tmp_path)
    move = [0.25]
    runner = create_runner()
    runner.scalp_data = SimpleNamespace(
        reference=lambda at: SimpleNamespace(index_at=at, change_15s=move[0]),
        record_decision=lambda *args, **kwargs: None,
    )
    runner.coverage = QuoteCoverage(tmp_path)

    async def unexpected_rest_book(slug):
        pytest.fail(f"The fresh WebSocket book for {slug} should not need REST")

    runner.quote_feed = SimpleNamespace(book=unexpected_rest_book)

    async def exercise():
        quote(1000, bid=.49)
        await runner.tick()
        _, intent = runner.pending
        move[0] = None
        quote(intent.ready_at, bid=.49)
        await runner.tick()
        assert runner.pending == (WINDOW, intent)
        status = report(store.path, 0, now[0])
        assert status["active"] is None and status["skip_reasons"] == {}

        move[0] = 0.25 if recovers else None
        quote(intent.deadline - .5, bid=.49)
        await runner.tick()
        if recovers:
            sent = store.active()
            assert sent is not None and sent["state"] == "sent"
            assert sent["payload"]["quote_source_at_send"] == "stream"
            assert sent["sent_at"] < intent.deadline
        else:
            assert runner.pending == (WINDOW, intent)
            now[0] = intent.deadline
            await runner.tick()
            assert runner.pending is None and store.active() is None
            assert report(store.path, 0, now[0])["skip_reasons"] == {"scalp_reference_move_missing": 1}

        rechecks = coverage_report(tmp_path, 0, now[0])["lookup_timing"]["entry_rechecks"]
        assert {key: summary["samples"] for key, summary in rechecks.items()} == {
            "contract_seconds": 2, "oil_15s_seconds": 2, "parallel_seconds": 2,
        }

    asyncio.run(exercise())


def test_scalp_rechecks_reference_age_after_parallel_confirmation(tmp_path):
    now, _, store, create_runner, quote, _ = scenario(tmp_path)
    runner = create_runner()
    runner.scalp_data = SimpleNamespace(
        reference=lambda at: SimpleNamespace(index_at=at, change_15s=0.25),
        record_decision=lambda *args, **kwargs: None,
    )

    async def unexpected_rest_book(slug):
        pytest.fail(f"The fresh WebSocket book for {slug} should not need REST")

    runner.quote_feed = SimpleNamespace(book=unexpected_rest_book)

    async def exercise():
        quote(1000, bid=.49)
        await runner.tick()
        _, intent = runner.pending

        async def reference_aging_during_lookup(at):
            quote(at + .2, bid=.49)
            return SimpleNamespace(index_at=at - MAX_REFERENCE_AGE + .1, change_15s=0.25)

        read_reference = runner.scalp_reference
        runner.scalp_reference = reference_aging_during_lookup
        quote(intent.ready_at, bid=.49)
        await runner.tick()
        assert runner.pending == (WINDOW, intent) and store.active() is None

        runner.scalp_reference = read_reference
        quote(now[0] + .1, bid=.49)
        await runner.tick()
        assert store.active()["state"] == "sent"

    asyncio.run(exercise())


def test_pause_gate_requires_readable_live_control_and_does_not_change_it(tmp_path):
    missing = tmp_path / "not-yet-configured.sqlite3"
    absent = PaperAccount(paper_path(tmp_path / "other"), 1000, live_journal=missing)
    assert absent.entry_gate() == (False, "live_control_unavailable")
    assert not absent.send(WINDOW, 1000, 1002, {"reserved_amount": ".50"}) and not missing.exists()

    store = paper_store(tmp_path)
    with closing(sqlite3.connect(store.live_journal)) as control:
        before = control.execute("SELECT disabled_at,disabled_reason FROM control").fetchone()
        control.execute("BEGIN IMMEDIATE")
        assert store.entry_gate() == (True, None)
        assert not store.send(WINDOW, 1000, 1002, {"reserved_amount": ".50"})
        control.rollback()
        assert store.send(WINDOW, 1000, 1002, {"reserved_amount": ".50"})
        assert control.execute("SELECT disabled_at,disabled_reason FROM control").fetchone() == before


def test_paused_live_journal_allows_paper_even_while_real_exits_are_open(tmp_path):
    store = paper_store(tmp_path, paused=False)
    live = LiveStore(store.live_journal)
    signal = live.record_signal(WINDOW.slug, WINDOW.start, WINDOW.end, 999, {"side": "UP"})
    assert live.claim_entry(signal, "real-order-fixture", 1000, {"price": ".50", "quantity": "1", "side": "UP"})
    live.disable(1001, "Pilot loss limit reached")
    assert live.active_trade() is not None and store.entry_gate() == (True, None)
    assert store.send(WINDOW, 1001, 1002, {"reserved_amount": ".50"})


def test_v2_paper_worker_buys_on_fresh_reference_without_a_move_and_holds_to_settlement(tmp_path):
    now, paid, store, create_runner, quote, _ = scenario(tmp_path)
    runner = create_runner()
    runner.policy = POLICIES["scalp-v2"]
    runner.scalp_data = SimpleNamespace(
        reference=lambda at: SimpleNamespace(index_at=at, change_15s=-0.25),  # moving against the side
        record_decision=lambda *args, **kwargs: None,
    )

    async def exercise():
        quote(1000, bid=.49)
        await runner.tick()
        assert runner.pending is not None
        quote(runner.pending[1].ready_at, bid=.49)
        await runner.tick()
        payload = store.active()["payload"]
        assert payload["strategy"] == "scalp-v2" and Decimal(str(payload["limit"])) == Decimal(".90")
        assert payload["scalp_config"]["hold_seconds"] is None
        quote(payload["arrival_due"], bid=.49)
        await runner.tick()
        assert Decimal(store.active()["payload"]["entry"]["filled_quantity"]) == 1
        for at in (now[0] + 5, now[0] + 70, now[0] + 120):  # a v1 scalp would have sold by now
            quote(at, bid=.60, ask=.61)
            await runner.tick()
        assert store.active()["state"] == "open"
        paid[0] = Decimal(1)
        now[0] = 1805
        await runner.tick()
        assert store.active() is None
        assert store.realized() > Decimal(".45")

    asyncio.run(exercise())


@pytest.mark.parametrize(("configured_age", "screen_age", "screened", "sent"), [
    (None, 3.2, False, False),
    ("4", 3.2, True, True),
    ("4", 3.7, True, False),
])
def test_v2_paper_reference_age_override_applies_to_screening_and_confirmation(
        tmp_path, monkeypatch, configured_age, screen_age, screened, sent):
    if configured_age is None:
        monkeypatch.delenv("WTI_PAPER_REFERENCE_MAX_AGE", raising=False)
    else:
        monkeypatch.setenv("WTI_PAPER_REFERENCE_MAX_AGE", configured_age)
    _, _, store, create_runner, quote, _ = scenario(tmp_path)
    expected_age = 3.0 if configured_age is None else 4.0
    runner = create_runner()
    runner.policy = paper_scalp_policy("scalp-v2")
    assert runner.policy.max_reference_age == expected_age
    assert POLICIES["scalp-v2"].max_reference_age == 3.0
    assert paper_scalp_policy("scalp-v1") == POLICIES["scalp-v1"]

    reference_at = 1000 - screen_age
    publish_shadow_inputs(tmp_path, ShadowInputs(1000, reference_at + .1, 81.0, (80.0,) * 121, None, None))
    runner.scalp_data = ScalpData(tmp_path, runner.policy.version)
    runner.scalp_data.record_reference([(reference_at, 81.0)], available_at=1000)

    async def unexpected_rest_book(slug):
        pytest.fail(f"Fresh WebSocket book should make REST unnecessary for {slug}")

    runner.quote_feed = SimpleNamespace(book=unexpected_rest_book)

    async def exercise():
        quote(1000, bid=.49)
        await runner.tick()
        assert (runner.pending is not None) == screened
        if not screened:
            assert store.active() is None
            return

        _, intent = runner.pending
        assert intent.limit == Decimal(".90")
        assert intent.ready_at == 1000.5
        quote(intent.ready_at, bid=.49)
        await runner.tick()
        order = store.active()
        assert (order is not None) == sent
        if not sent:
            assert runner.last_rejection == "scalp_reference_stale"
            return

        payload = order["payload"]
        assert Decimal(str(payload["limit"])) == Decimal(".90")
        assert payload["scalp_config"]["max_reference_age"] == expected_age
        assert payload["wti_reference_age_seconds_at_send"] == pytest.approx(intent.ready_at - reference_at)
        quote(payload["arrival_due"], bid=.49)
        await runner.tick()
        assert Decimal(store.active()["payload"]["entry"]["filled_quantity"]) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize(("case", "reason", "book_source", "recorded_result"), [
    ("fresh_rest", "scalp_candidate", "recorded_rest", "usable"),
    ("fresh_stream", "scalp_candidate", "stream", None),
    ("stale_rest", "fresh_stream_unavailable", None, "exchange_stale"),
    ("entry_stale_rest", "scalp_stale_book", "recorded_rest", "usable"),
    ("reference_stale", "fresh_stream_unavailable", None, "reference_stale"),
    ("gap", "fresh_stream_unavailable", None, "recorded_gap"),
])
def test_v2_screening_uses_existing_rest_record_without_a_request(
        tmp_path, case, reason, book_source, recorded_result):
    now, _, store, create_runner, quote, _ = scenario(tmp_path)
    runner = create_runner()
    runner.policy = POLICIES["scalp-v2"]
    data = ScalpData(tmp_path, runner.policy.version)
    ref_at = 996.95 if case == "reference_stale" else 1000
    data.record_reference([(ref_at, 81)], available_at=1000)
    runner.scalp_data = data
    tape = Tape(tape_path(tmp_path))
    exchange_age = {"stale_rest": 16, "entry_stale_rest": 6}.get(case, .2)
    book = Book(((.49, 10),), ((.50, 10),), 999.9, 1000 - exchange_age, requested_at=999.8)
    tape.append(WINDOW.slug, book.at, "rest", "book", asdict(book))
    if case == "fresh_rest":
        future = replace(book, at=1000.2, exchange_at=1000.1, requested_at=1000.1,
                         yes_bids=((.91, 10),), yes_offers=((.92, 10),))
        tape.append(WINDOW.slug, future.at, "rest", "book", asdict(future))
    elif case == "gap":
        tape.append(WINDOW.slug, 999.95, "rest", "gap", {})

    async def unexpected_rest_book(slug):
        pytest.fail(f"Unexpected screening or pre-ready HTTP request for {slug}")

    runner.quote_feed = SimpleNamespace(book=unexpected_rest_book)

    async def exercise():
        if case == "fresh_stream":
            quote(1000, bid=.49)
        await runner.tick()
        with closing(sqlite3.connect(data.path)) as db:
            strategy, recorded_reason, raw = db.execute(
                "SELECT strategy_version, reason, payload FROM decisions"
            ).fetchone()
        assert (strategy, recorded_reason) == ("scalp-v2", reason)
        payload = json.loads(raw)
        assert (payload["book"] or {}).get("source") == book_source
        assert payload.get("screening_recorded") == recorded_result
        assert payload.get("screening_rest") is None

        if reason != "scalp_candidate":
            assert runner.pending is None
            for _ in range(3):
                now[0] += .2
                await runner.tick(book_changed=True)
            assert store.active() is None
        else:
            _, intent = runner.pending
            assert intent.limit == Decimal(".90")
            if case == "fresh_rest":
                assert (intent.signal_book_at, intent.signal_book_exchange_at) == (book.at, book.exchange_at)
                now[0] = intent.ready_at
                await runner.tick()
                assert store.active() is None
                quote(intent.ready_at + .1, bid=.49)
                await runner.tick()
                assert store.active()["payload"]["quote_source_at_send"] == "stream"

    asyncio.run(exercise())
