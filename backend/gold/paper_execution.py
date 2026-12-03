"""Gold 15-minute signals traded against a separate simulated cash ledger."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import logging
import sqlite3
import time

import httpx

from . import GOLD_PAPER_ENTRY_CAP, GOLD_PAPER_LOSS_CAP, SETTINGS
from .market_data import PRODUCT
from ..updown.feed import FeedError
from ..wti.live_books import EXCHANGE_MAX_AGE, EXIT_BUFFER, TAPE_POLL_INTERVAL, BookUnavailable, LiveBooks, usable
from ..wti.oil_d_paper_store import STARTING_BUDGET, PaperAccount, paper_path
from ..wti.oil_d_shadow_exits import SETTLEMENT_INTERVAL, official_payout
from ..wti.oil_d_shadow_strategy import DEPTH_SHARE, FIXED_FEE_RESERVE, MIN_FEE_RESERVE, simulate_arrival
from ..wti.paper_execution import ZERO, PaperExecution, PaperExits, _amount
from ..wti.tape import Tape, tape_path


LOG = logging.getLogger(__name__)
SCAN_SECONDS = 5.0
ACTIVE_SECONDS = .25
TRANSPORT_SECONDS = .15
DATA_ERRORS = (FeedError, httpx.HTTPError, TimeoutError, KeyError, TypeError, ValueError, ArithmeticError)
WORKER_ERRORS = (*DATA_ERRORS, OSError, sqlite3.Error)


def _contract_terms(window):
    return (window.slug, window.start, window.end, window.price_to_beat, window.minimum_quantity,
            window.price_tick, window.theta)


class GoldPaper:
    def __init__(self, directory, store, signals, source, feed, clock=time.time):
        self.store, self.signals, self.feed, self.clock = store, signals, feed, clock
        self.snapshot = source.snapshot
        self.tape = tape_path(paper_path(directory).parent)
        self.exit_books = LiveBooks(self.tape, feed, clock, stream_snapshot=self.snapshot)
        self.pending = None
        self.last_rejection = None
        self.sent = None
        self.exit_slug, self.exits = None, None
        self.next_settlement = 0.0
        self.next_screen = self.next_heartbeat = self.next_activity = 0.0
        self.last_status = None
        self.wait_reason = None
        self.delay = SCAN_SECONDS

    async def tick(self):
        gate = await asyncio.to_thread(self.store.entry_gate)
        active = await asyncio.to_thread(self.store.active)
        now = self.clock()
        self.delay = SCAN_SECONDS
        if active is not None:
            if self.pending is not None:
                await self.finish_entry("position_active")
            if active["state"] == "sent":
                await self.arrive(active, gate)
            else:
                await self.manage(active)
        else:
            self.exit_slug, self.exits = None, None
            realized = await asyncio.to_thread(self.store.realized)
            if realized <= -GOLD_PAPER_LOSS_CAP:
                gate = (False, "loss_cap_reached")
            if not gate[0]:
                if self.pending is not None:
                    await self.finish_entry(gate[1])
            elif self.pending is not None:
                await self.try_entry(realized)
            elif now >= self.next_screen:
                self.next_screen = now + SCAN_SECONDS
                window, inputs = self.signals.reference(now)
                self.wait_reason = getattr(self.signals, "reason", None) if inputs is None else None
                if window is not None and not await asyncio.to_thread(self.store.used, window.start):
                    intent = self.signals.evaluate(window, inputs).intent
                    if intent is not None:
                        self.pending = window, intent
                        self.last_rejection = None
                        self.delay = min(TAPE_POLL_INTERVAL, max(.01, intent.ready_at - self.clock()))
        now = self.clock()
        if active is None and gate[0] and self.pending is None and self.next_screen > now:
            self.delay = min(self.delay, self.next_screen - now)
        status = gate if not gate[0] or active is not None else (True, self.wait_reason)
        if status != self.last_status or now >= self.next_heartbeat:
            await asyncio.to_thread(self.store.heartbeat, now, *status)
            self.next_heartbeat = now + SCAN_SECONDS
            self.last_status = status
        if now >= self.next_activity:
            self.next_activity = await asyncio.to_thread(self.store.activity, now)

    async def finish_entry(self, reason):
        window, intent = self.pending
        if reason is not None:
            await asyncio.to_thread(self.store.skip, window.slug, intent.signal_at, self.clock(), reason,
                                    side=intent.side, quantity=intent.quantity, limit=intent.limit)
        self.pending = None

    async def try_entry(self, realized):
        window, intent = self.pending
        now = self.clock()
        if now < intent.ready_at:
            self.delay = min(TAPE_POLL_INTERVAL, intent.ready_at - now)
            return
        if now >= intent.deadline:
            await self.finish_entry(self.last_rejection or "signal_expired")
            return
        self.delay = min(TAPE_POLL_INTERVAL, intent.deadline - now)
        current, inputs = self.signals.reference(now)
        if not self.signals.is_entry_window(current, now) or _contract_terms(current) != _contract_terms(window):
            await self.finish_entry("contract_changed")
            return
        if not self.signals.inputs_are_current(inputs, now):
            self.last_rejection = "index_unavailable"
            return
        if self.signals.entry_hold(current, inputs, now):
            await self.finish_entry("gold_cross_check_hold")
            return
        book, halted = self.snapshot(window.slug)
        if halted:
            await self.finish_entry("market_not_open")
            return
        if book is None or not usable(book, now, intent.ready_at, exchange_max_age=EXCHANGE_MAX_AGE):
            self.last_rejection = "fresh_book_unavailable"
            return
        estimate = simulate_arrival(intent, book, now=now, minimum_quantity=window.minimum_quantity,
                                    price_tick=window.price_tick, buying_power=STARTING_BUDGET + realized,
                                    pilot_budget=STARTING_BUDGET, net_pnl=realized,
                                    entry_cap=GOLD_PAPER_ENTRY_CAP, loss_cap=GOLD_PAPER_LOSS_CAP)
        fill = estimate.fill
        if fill is None:
            self.last_rejection = estimate.reason
            if estimate.reason in ("budget_below_minimum", "loss_cap_reached", "invalid_contract_terms"):
                await self.finish_entry(estimate.reason)
            return
        reserve = fill.quantity * (fill.limit + max(MIN_FEE_RESERVE, intent.theta / 4)) + FIXED_FEE_RESERVE
        payload = {
            "strategy": "gold-15m", "side": intent.side, "quantity": fill.quantity, "limit": fill.limit,
            "reserved_amount": reserve, "ready_at": intent.ready_at, "signal_deadline": intent.deadline,
            "quote_at_send": book.at, "quote_exchange_at_send": book.exchange_at, "quote_source_at_send": "stream",
            "arrival_due": now + TRANSPORT_SECONDS, "minimum_quantity": window.minimum_quantity,
            "price_tick": window.price_tick, "fee_coefficient": intent.theta,
            "take_profit_fraction": SETTINGS.take_profit_target or .5, "stop_loss_fraction": SETTINGS.stop_loss or .5,
        }
        sent = await asyncio.to_thread(self.store.send, window, intent.signal_at, now, payload)
        if sent:
            self.sent = window.slug
            self.delay = TRANSPORT_SECONDS
        await self.finish_entry(None if sent else "paper_order_not_reserved")

    async def arrive(self, trade, gate):
        now = self.clock()
        data = trade["payload"]
        if not gate[0] or self.sent != trade["slug"]:
            reason = gate[1] if not gate[0] else "interrupted_before_arrival"
            outcome = "canceled" if not gate[0] else "unverified"
            state = "no_fill" if not gate[0] else "unverified"
            entry = {"outcome": outcome, "reason": reason, "filled_quantity": ZERO}
            await asyncio.to_thread(self.store.update, trade, now, state, {**data, "entry": entry})
            self.sent = None
            return
        if now < data["arrival_due"]:
            self.delay = max(.01, data["arrival_due"] - now)
            return
        book, halted = self.snapshot(trade["slug"])
        if book is not None and (book.exchange_at is None or book.exchange_at < data["quote_exchange_at_send"]):
            book = None
        execution = PaperExecution(depth_share=DEPTH_SHARE)
        fill = execution.match_ioc(
            book, side=data["side"], action="buy", quantity=data["quantity"], limit=data["limit"], arrival_at=now,
            cutoff=min(data["signal_deadline"], trade["window_end"] - EXIT_BUFFER),
            quantity_step=data["minimum_quantity"], fee_coefficient=data["fee_coefficient"], market_open=not halted,
            minimum_quote_at=data["quote_at_send"], exchange_max_age=EXCHANGE_MAX_AGE,
        )
        updated = {**data, "entry": {**asdict(fill), "quote_source": "stream" if book is not None else None}}
        state = "unverified" if fill.outcome == "unverified" else "no_fill"
        if fill.quantity:
            state = "open"
            updated.update(execution=execution.dump(), remaining=fill.quantity)
        saved = await asyncio.to_thread(self.store.update, trade, now, state, updated)
        if saved:
            self.sent = None
        self.delay = ACTIVE_SECONDS

    async def settlement(self, trade, now):
        slug, start, end = trade["slug"], trade["window_start"], trade["window_end"]
        if self.tape.is_file():
            payout = await asyncio.to_thread(official_payout, self.tape, slug, start, end, now)
            if payout is not None:
                return payout
        if now < self.next_settlement:
            return None
        self.next_settlement = now + SETTLEMENT_INTERVAL
        try:
            result = await asyncio.wait_for(self.feed.settlement(PRODUCT, start), timeout=4)
        except DATA_ERRORS:
            return None
        if result is None or result.slug != slug or not 0 <= result.yes_payout <= 1:
            return None
        if self.tape.is_file():
            tape = await asyncio.to_thread(Tape, self.tape)
            await asyncio.to_thread(tape.record_settlement, result, self.clock())
        return result.yes_payout

    async def manage(self, trade):
        data, slug = trade["payload"], trade["slug"]
        if self.exit_slug != slug:
            entry = data["entry"]
            self.exits = PaperExits(
                PaperExecution(state=data["execution"], depth_share=DEPTH_SHARE),
                side=data["side"], quantity=entry["filled_quantity"], entry_price=entry["average_price"],
                entry_at=entry["arrival_at"], window_end=trade["window_end"], quantity_step=data["minimum_quantity"],
                price_tick=data["price_tick"], fee_coefficient=data["fee_coefficient"],
                take_profit_fraction=data["take_profit_fraction"], stop_loss_fraction=data["stop_loss_fraction"],
                state=data.get("exit_state"),
            )
            self.exit_slug = slug
        now = self.clock()
        book, payout, model_limit = None, None, None
        market_open = True
        if now >= trade["window_end"]:
            payout = await self.settlement(trade, now)
        elif now < trade["window_end"] - EXIT_BUFFER:
            try:
                book = await self.exit_books.book(slug)
            except BookUnavailable as exc:
                market_open = exc.reason != "market_not_open"
            except DATA_ERRORS:
                pass
            if book is not None:
                now = self.clock()
                window, inputs = self.signals.reference(now)
                if window is not None and window.slug == slug:
                    model_limit = self.signals.model_exit_limit(window, inputs, book, data["side"],
                                                                _amount(data["fee_coefficient"]), now)
        now = self.clock()
        exits = self.exits
        events = exits.advance(now, book, market_open=market_open, official_yes_payout=payout,
                               model_exit_limit=model_limit)
        state = "settling" if now >= trade["window_end"] else "open"
        if not exits.remaining:
            state = "closed"
        self.delay = SCAN_SECONDS if state != "open" else ACTIVE_SECONDS
        due = exits.next_action_at
        if state == "open" and due is not None and due > now:
            self.delay = min(self.delay, due - now)
        if not events and state == trade["state"] and exits.coverage_reason == data.get("coverage"):
            return
        proceeds = exits.gross - exits.fees + exits.settled_proceeds
        updated = {**data, "execution": exits.execution.dump(), "exit_state": exits.dump(),
                   "exit_events": [*data.get("exit_events", ()), *(asdict(event) for event in events)],
                   "remaining": exits.remaining, "coverage": exits.coverage_reason, "net_exit_proceeds": proceeds}
        if state == "closed":
            updated["net_pnl"] = proceeds - _amount(data["entry"]["gross"]) - _amount(data["entry"]["fee"])
        if not await asyncio.to_thread(self.store.update, trade, now, state, updated):
            self.exit_slug = None


async def run_paper_account(directory, stop, signals, source, feed, *, live_journal, store=None):
    """Process paper orders from the shared Gold collector without any signed venue calls."""
    if store is None:
        store = await asyncio.to_thread(PaperAccount, paper_path(directory), time.time(), live_journal=live_journal,
                                        entry_cap=GOLD_PAPER_ENTRY_CAP, loss_cap=GOLD_PAPER_LOSS_CAP)
    account = GoldPaper(directory, store, signals, source, feed)
    last_error = None
    try:
        while not stop.is_set():
            try:
                await account.tick()
                delay, last_error = account.delay, None
            except WORKER_ERRORS as exc:
                account.exit_slug = None
                try:
                    await asyncio.to_thread(store.heartbeat, time.time(), False, "worker_error", error=True)
                except (OSError, sqlite3.Error):
                    pass
                account.last_status = None
                error = type(exc).__name__
                if error != last_error:
                    LOG.warning("Gold paper execution skipped a check (%s)", error, exc_info=True)
                delay, last_error = SCAN_SECONDS, error
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass
    finally:
        if account.pending is not None:
            await account.finish_entry("worker_stopped")
