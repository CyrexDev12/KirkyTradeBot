"""Run Oil D 15m with a separate cash ledger and modeled exchange execution."""

import argparse
import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

import httpx

from ..trading.venue import BASE, ReadOnlyVenueClient
from ..updown.feed import Feed
from ..updown.strategy import wti_products
from .commodity import WTI
from .live_books import BookUnavailable, EXCHANGE_MAX_AGE, EXIT_BUFFER, LiveBooks, TAPE_POLL_INTERVAL, usable
from .live_store import live_path
from .oil_d_paper_quotes import PaperRestBook, rest_book_consistency
from .oil_d_quote_coverage import QuoteCoverage
from .oil_d_scalp import (
    DEFAULT_POLICY, POLICIES, SCALP_DEPTH_SHARE, SCALP_MIN_PRICE, SCALP_V1, SCALP_V2, ScalpExits, scalp_entry,
)
from .oil_d_scalp_data import MAX_REFERENCE_AGE, ScalpData, scalp_data_path
from .oil_d_paper_store import PAPER_ENTRY_CAP, PAPER_LOSS_CAP, STARTING_BUDGET, ZERO, PaperAccount, paper_path, report
from .oil_d_shadow_exits import SETTLEMENT_INTERVAL, official_payout
from .oil_d_shadow_strategy import FIXED_FEE_RESERVE, MIN_FEE_RESERVE, _book_arrival_reason, simulate_arrival
from .oil_d_stream_signals import OilDStreamSignals
from .paper_execution import PaperExecution, PaperExits
from .tape import Tape, tape_path


LOG = logging.getLogger(__name__)
SCALP_READY_DELAY_SECONDS = SCALP_V1.ready_delay_seconds
ENTRY_TRANSPORT_SECONDS = 0.15
SCAN_SECONDS = 5.0
ACTIVE_SECONDS = 0.25
SETTLING_SECONDS = 5.0
HEARTBEAT_SECONDS = 5.0
REACTIVE_SCAN_SECONDS = .2
REST_BACKUP_SECONDS = .5
SCALP_SAMPLE_CONFIG = SCALP_V1.config()


def paper_scalp_policy(strategy):
    """Select the paper-only v2 WTI experiment without rotating the ledger."""
    policy = POLICIES.get(strategy)
    if policy is not SCALP_V2:
        return policy
    max_age = float(os.getenv("WTI_PAPER_REFERENCE_MAX_AGE", str(SCALP_V2.max_reference_age)))
    if max_age not in (SCALP_V2.max_reference_age, 4.0):
        raise ValueError("WTI_PAPER_REFERENCE_MAX_AGE must be 3 or 4 seconds")
    return replace(SCALP_V2, max_reference_age=max_age)


def _amount(value):
    return Decimal(str(value))


def _reference_at(inputs, reference):
    """The older of the model's WTI input and the scalp reference: the decision is only as fresh as both."""
    times = [value.index_at for value in (inputs, reference) if value is not None]
    return min(times) if len(times) == 2 else None


async def _timed_lookup(read):
    started = time.perf_counter()
    result = await read
    return result, time.perf_counter() - started


class OilDPaper:
    def __init__(self, directory, store, snapshot, settlement, clock=time.time, *, scalp_data=None,
                 quote_feed=None, quote_watermark=None, coverage=None, policy=SCALP_V1):
        self.store, self.snapshot, self.settlement, self.clock = store, snapshot, settlement, clock
        self.policy = policy
        self.signal_source = OilDStreamSignals(directory, snapshot, clock)
        self.exit_books = LiveBooks(tape_path(directory), None, clock, stream_snapshot=snapshot)
        self.pending = None
        self.last_rejection = None
        self.sent = None
        self.exit_engine = None
        self.exit_slug = None
        self.delay = SCAN_SECONDS
        self.last_heartbeat = float("-inf")
        self.last_gate = None
        self.next_activity = float("-inf")
        self.decisions_path = scalp_data_path(directory) if scalp_data is not None else None
        self.scalp_data = scalp_data
        self.next_sample = float("-inf")
        self.telemetry_error = False
        self.quote_feed, self.quote_watermark, self.coverage = quote_feed, quote_watermark, coverage
        self.wake_on_book = False
        self.pending_rest = self.rest_task = self.order_rest = self.first_confirmation = None
        self.first_limit_confirmation = None
        self.entry_lookup_checks = []

    async def tick(self, *, book_changed=False):
        gate = await asyncio.to_thread(self.store.entry_gate)
        await self._tick(gate, book_changed)
        now = self.clock()
        if gate != self.last_gate or now - self.last_heartbeat >= HEARTBEAT_SECONDS:
            gate = await asyncio.to_thread(self.store.entry_gate)
            await asyncio.to_thread(self.store.heartbeat, now, *gate)
            self.last_gate, self.last_heartbeat = gate, now
            if now >= self.next_activity:
                self.next_activity = now + 60
                try:
                    self.next_activity = await asyncio.to_thread(self.store.activity, now, self.decisions_path)
                except (OSError, sqlite3.Error):
                    LOG.warning("Oil D paper activity update could not be recorded", exc_info=True)

    async def _tick(self, gate, book_changed):
        self.wake_on_book = False
        active = await asyncio.to_thread(self.store.active)
        if active is not None:
            if self.pending is not None:
                await self.finish_entry("position_active")
            if active["state"] == "sent":
                if gate[0]:
                    await self.entry_arrival(active)
                else:
                    data = active["payload"]
                    await asyncio.to_thread(self.store.update, active, self.clock(), "no_fill",
                                            {**data, "entry": {"outcome": "canceled", "reason": gate[1],
                                                               "filled_quantity": ZERO}})
                    self.sent = None
                    self.order_rest = None
                    self.delay = SCAN_SECONDS
            else:
                await self.manage_exits(active)
            await self.sample_scalp("position_active")
            return
        self.exit_engine = None
        self.exit_slug = None
        self.delay = SCAN_SECONDS
        realized = await asyncio.to_thread(self.store.realized)
        if not gate[0] or realized <= -PAPER_LOSS_CAP or STARTING_BUDGET + realized <= ZERO:
            if self.pending is not None:
                await self.finish_entry(gate[1] or "loss_cap_reached")
            await self.sample_scalp(gate[1] or "loss_cap_reached")
            return
        if self.pending is not None:
            self.delay = TAPE_POLL_INTERVAL
            await self.try_entry(realized)
            return
        if self.scalp_data is not None:
            self.wake_on_book = True
            sample = await self.sample_scalp(reactive=book_changed)
            if sample is None:
                return
            window, intent = sample
        else:
            window, inputs = await asyncio.to_thread(self.signal_source.reference, self.clock())
            if window is None or await asyncio.to_thread(self.store.used, window.start):
                return
            intent = self.signal_source.evaluate(window, inputs).intent
        if intent is not None:
            if self.scalp_data is not None:
                # Start confirmation sooner without extending or moving the original expiry.
                intent = replace(intent, ready_at=min(intent.ready_at,
                                                      intent.signal_at + self.policy.ready_delay_seconds))
            self.pending = window, intent
            self.last_rejection = None
            self.delay = TAPE_POLL_INTERVAL

    async def scalp_reference(self, now):
        try:
            return await asyncio.to_thread(self.scalp_data.reference, now)
        except (OSError, sqlite3.Error):
            if not self.telemetry_error:
                LOG.warning("Oil D scalp reference is unavailable", exc_info=True)
                self.telemetry_error = True
            return None

    async def read_scalp_inputs(self, now):
        started = time.perf_counter()
        (contract, contract_seconds), (reference, oil_seconds) = await asyncio.gather(
            _timed_lookup(asyncio.to_thread(self.signal_source.reference, now)),
            _timed_lookup(self.scalp_reference(now)),
        )
        return contract, reference, {"contract_seconds": contract_seconds, "oil_15s_seconds": oil_seconds,
                                     "parallel_seconds": time.perf_counter() - started}

    async def sample_scalp(self, blocked=None, *, reactive=False):
        now = self.clock()
        sample_due = now >= self.next_sample
        if self.scalp_data is None or not (reactive or sample_due):
            return None
        if sample_due:
            self.next_sample = now + SCAN_SECONDS
        (window, inputs), reference, lookup_timing = await self.read_scalp_inputs(now)
        evaluation = self.signal_source.evaluate(window, inputs)
        if not blocked and window is not None and await asyncio.to_thread(self.store.used, window.start):
            blocked = "window_already_attempted"

        screening_recorded = None
        if (sample_due and not blocked and self.policy.version == SCALP_V2.version
                and window is not None and evaluation.reason == "fresh_stream_unavailable"):
            reference_at = _reference_at(inputs, reference)
            if reference_at is None or not 0 <= self.clock() - reference_at <= self.policy.max_reference_age:
                screening_recorded = "reference_stale"
            else:
                observations = []
                fallback = await asyncio.to_thread(self.exit_books.recorded_entry_snapshot, window.slug, window.start,
                                                   observations.append)
                screening_recorded = observations[-1]["reason"] if observations else "recorded_missing"
                if fallback is not None:
                    screening_recorded = ("request_timestamp_missing" if fallback.requested_at is None else
                                          rest_book_consistency(fallback, window.slug, self.snapshot,
                                                                self.quote_watermark))
                evaluation = self.signal_source.evaluate(window, inputs,
                                                         fallback_book=fallback if screening_recorded == "usable" else None)
        book = evaluation.book
        if book is None and window is not None:
            book, _ = self.snapshot(window.slug)
        intent, reason = None, evaluation.reason
        if evaluation.intent is not None:
            decision = scalp_entry(window, evaluation.intent, book, now=evaluation.at,
                                   reference_move=reference.change_15s if reference else None,
                                   policy=self.policy, reference_at=_reference_at(inputs, reference))
            intent, reason = decision.intent, decision.reason
        if sample_due or (intent is not None and not blocked):
            try:
                await asyncio.to_thread(self.scalp_data.record_decision, evaluation.at, window, book, evaluation,
                                        reference, reason, state=blocked or "flat", inputs=inputs,
                                        config=self.policy.config(), lookup_timing=lookup_timing,
                                        book_source=evaluation.book_source, screening_recorded=screening_recorded)
                self.telemetry_error = False
            except (OSError, sqlite3.Error, TypeError, ValueError):
                if not self.telemetry_error:
                    LOG.warning("Oil D scalp decision could not be recorded", exc_info=True)
                    self.telemetry_error = True
        return (window, intent) if not blocked else None

    async def finish_entry(self, reason):
        window, intent = self.pending
        task, rest, confirmation = self.rest_task, self.pending_rest, self.first_confirmation
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if reason != "order_sent":
            await asyncio.to_thread(self.store.skip, window.slug, intent.signal_at, self.clock(), reason,
                                    side=intent.side, quantity=intent.quantity, limit=intent.limit)
        self.pending = self.pending_rest = self.rest_task = self.first_confirmation = None
        limit_confirmation, self.first_limit_confirmation = self.first_limit_confirmation, None
        lookup_checks, self.entry_lookup_checks = self.entry_lookup_checks, []
        if self.coverage is not None:
            source, book, at = confirmation if confirmation else (None, None, self.clock())
            tracked_limit = intent.limit if self.scalp_data is not None and self.quote_feed is not None else None
            if at >= intent.ready_at:
                try:
                    await asyncio.to_thread(self.coverage.record, window.slug, intent.signal_at, intent.ready_at,
                                            intent.deadline, completed_at=at,
                                            outcome="fresh" if confirmation else reason, source=source, book=book,
                                            rest_result=rest.reason if rest and rest.attempted else None,
                                            lookup_checks=lookup_checks, entry_limit=tracked_limit,
                                            limit_confirmation=limit_confirmation)
                except (OSError, sqlite3.Error, ValueError):
                    LOG.warning("Oil D quote coverage could not be recorded", exc_info=True)

    def confirming_book(self, window, intent, now):
        book, halted = self.snapshot(window.slug)
        if halted or (self.pending_rest and self.pending_rest.halted):
            return None, None, True
        if (book is not None and book.yes_bids and book.yes_offers and usable(book, now)
                and _book_arrival_reason(intent, book, now) is None):
            return book, "stream", False
        if self.pending_rest is not None:
            book = self.pending_rest.cached()
            if book is not None:
                reason = _book_arrival_reason(intent, book, self.clock())
                if reason is None:
                    return book, "rest", False
                self.pending_rest.reason = f"rest_{reason}"
        elif now >= intent.ready_at + REST_BACKUP_SECONDS:
            self.pending_rest = PaperRestBook(self.quote_feed, self.snapshot, slug=window.slug,
                                             ready_at=intent.ready_at, deadline=intent.deadline,
                                             clock=self.clock, watermark=self.quote_watermark)
            self.rest_task = asyncio.create_task(self.pending_rest.fetch())
        return None, None, False

    def check_pending_book(self, window, intent, now):
        book, source, halted = self.confirming_book(window, intent, now)
        if book is not None:
            confirmation = (source, book, now)
            if self.first_confirmation is None:
                self.first_confirmation = confirmation
            if self.first_limit_confirmation is None and _amount(book.side_asks(intent.side)[0][0]) <= intent.limit:
                self.first_limit_confirmation = confirmation
        elif self.first_confirmation is None and self.last_rejection is None:
            self.last_rejection = "fresh_book_unavailable"
        return book, source, halted

    async def try_entry(self, realized):
        window, intent = self.pending
        now = self.clock()
        if now < intent.ready_at:
            if self.quote_feed is not None:
                self.delay = min(HEARTBEAT_SECONDS, intent.ready_at - now)
            return
        if now >= intent.deadline:
            await self.finish_entry(self.last_rejection or "signal_expired")
            return
        use_quote_feed = self.scalp_data is not None and self.quote_feed is not None
        if use_quote_feed:
            self.wake_on_book = True
            self.delay = min(TAPE_POLL_INTERVAL, intent.deadline - now)
            book, _, halted = self.check_pending_book(window, intent, now)
            if halted:
                await self.finish_entry("market_not_open")
                return
            if book is None and (self.rest_task is None or self.rest_task.done()):
                if self.pending_rest is None:
                    self.delay = min(self.delay, intent.ready_at + REST_BACKUP_SECONDS - now)
                return
        if self.scalp_data is not None:
            (terms, inputs), reference, lookup_timing = await self.read_scalp_inputs(now)
            self.entry_lookup_checks.append((now, lookup_timing))
        else:
            terms, inputs = await asyncio.to_thread(self.signal_source.reference, now)
        now = self.clock()
        if now >= intent.deadline:
            await self.finish_entry(self.last_rejection or "signal_expired")
            return
        if (not self.signal_source.is_entry_window(terms, now)
                or (terms.slug, terms.start, terms.end, terms.price_to_beat, terms.price_tick,
                    terms.minimum_quantity, terms.theta) != (window.slug, window.start, window.end, window.price_to_beat,
                    window.price_tick, window.minimum_quantity, window.theta)):
            await self.finish_entry("contract_changed")
            return
        if not self.signal_source.inputs_are_current(inputs, now):
            if use_quote_feed:
                self.last_rejection = "index_unavailable"
            else:
                await self.finish_entry("index_unavailable")
            return
        if self.signal_source.entry_hold(terms, inputs, now):
            await self.finish_entry("news_or_shock_hold")
            return
        source = "stream"
        reference_at = None
        if self.scalp_data is not None:
            if reference is not None and not 0 <= now - reference.index_at <= MAX_REFERENCE_AGE:
                reference = None
            if use_quote_feed:
                book, source, halted = self.check_pending_book(window, intent, now)
                if halted:
                    await self.finish_entry("market_not_open")
                    return
                if book is None:
                    if self.policy.require_move and (reference is None or reference.change_15s is None):
                        self.last_rejection = "scalp_reference_move_missing"
                    elif not self.policy.require_move and reference is None:
                        self.last_rejection = "scalp_reference_stale"
                    return
            else:
                book, halted = self.snapshot(window.slug)
            reference_at = _reference_at(inputs, reference)
            allowed = scalp_entry(window, intent, book, now=now,
                                  reference_move=reference.change_15s if reference else None,
                                  policy=self.policy, reference_at=reference_at)
            if halted or allowed.intent is None:
                reason = "market_not_open" if halted else allowed.reason
                if use_quote_feed and (reason in ("scalp_reference_move_missing", "scalp_reference_stale")
                                       or reason.startswith(
                        ("scalp_ask", "scalp_price", "scalp_spread", "scalp_insufficient", "scalp_two_sided",
                         "scalp_round_trip", "scalp_target"))):
                    self.last_rejection = reason
                    return
                await self.finish_entry(reason)
                return
        else:
            book, halted = self.snapshot(window.slug)
        result = simulate_arrival(intent, book, now=now, minimum_quantity=window.minimum_quantity,
                                  price_tick=window.price_tick, buying_power=STARTING_BUDGET + realized,
                                  pilot_budget=STARTING_BUDGET, net_pnl=realized, market_open=not halted,
                                  entry_cap=PAPER_ENTRY_CAP, loss_cap=PAPER_LOSS_CAP)
        if result.fill is None:
            self.last_rejection = result.reason
            if halted or result.reason in ("budget_below_minimum", "loss_cap_reached", "invalid_contract_terms"):
                await self.finish_entry(result.reason)
            return
        filled = result.fill
        if self.scalp_data is not None and filled.quantity != intent.quantity:
            await self.finish_entry("scalp_full_size_unavailable")
            return
        settings = self.signal_source.settings
        reserved = filled.quantity * (filled.limit + max(MIN_FEE_RESERVE, intent.theta / 4)) + FIXED_FEE_RESERVE
        payload = {"side": intent.side, "limit": filled.limit, "quantity": filled.quantity, "ready_at": intent.ready_at,
                   "quote_at_send": book.at, "quote_exchange_at_send": book.exchange_at,
                   "quote_source_at_send": source, "signal_deadline": intent.deadline,
                   "reserved_amount": reserved,
                   "minimum_quantity": window.minimum_quantity, "price_tick": window.price_tick,
                   "fee_coefficient": intent.theta, "take_profit_fraction": settings.take_profit_target or .5,
                   "stop_loss_fraction": settings.stop_loss or .5, "arrival_due": now + ENTRY_TRANSPORT_SECONDS}
        if self.scalp_data is not None:
            payload.update(strategy=self.policy.version,
                           wti_move_15s=reference.change_15s if reference is not None else None,
                           scalp_config=self.policy.config())
            if self.policy.version == SCALP_V2.version and reference_at is not None:
                payload["wti_reference_age_seconds_at_send"] = now - reference_at
        sent = await asyncio.to_thread(self.store.send, window, intent.signal_at, now, payload)
        if sent:
            self.sent = window.slug
            self.order_rest = self.pending_rest
            self.delay = ENTRY_TRANSPORT_SECONDS
        self.wake_on_book = False
        await self.finish_entry("order_sent" if sent else "paper_order_not_reserved")

    async def entry_arrival(self, trade):
        now = self.clock()
        data = trade["payload"]
        self.delay = max(.01, data["arrival_due"] - now)
        if self.sent != trade["slug"]:
            await asyncio.to_thread(self.store.update, trade, now, "unverified",
                                    {**data, "entry": {"outcome": "unverified", "reason": "interrupted_before_arrival"}})
            return
        if now < data["arrival_due"]:
            return
        book, halted = self.snapshot(trade["slug"])
        rest, self.order_rest = self.order_rest, None
        now = self.clock()
        scalp = data.get("strategy") in POLICIES
        source = "stream"
        if scalp and rest is not None:
            if rest.halted:
                book, halted = None, True
            elif not halted and (book is None or not usable(book, now)
                                 or book.at < data["quote_at_send"]
                                 or book.exchange_at < data["quote_exchange_at_send"]):
                book = rest.cached()
                source = "rest"
                now = self.clock()
        if scalp and book is not None:
            asks = book.side_asks(data["side"])
            if asks and _amount(asks[0][0]) < SCALP_MIN_PRICE:
                await asyncio.to_thread(self.store.update, trade, now, "no_fill",
                                        {**data, "entry": {"outcome": "no_fill", "reason": "scalp_price_below_floor",
                                                           "filled_quantity": ZERO}})
                self.sent = None
                self.delay = SCAN_SECONDS
                return
        engine = PaperExecution(depth_share=SCALP_DEPTH_SHARE if scalp else Decimal(1))
        window_cutoff = trade["window_end"] - EXIT_BUFFER
        cutoff = min(data.get("signal_deadline", window_cutoff), window_cutoff)
        match = engine.match_ioc(book, side=data["side"], action="buy", quantity=_amount(data["quantity"]),
                                 limit=_amount(data["limit"]), arrival_at=now, cutoff=cutoff,
                                 quantity_step=_amount(data["minimum_quantity"]), fee_coefficient=_amount(data["fee_coefficient"]),
                                 market_open=not halted, minimum_quote_at=data["quote_at_send"],
                                 exchange_max_age=EXCHANGE_MAX_AGE if scalp else None)
        updated = {**data, "entry": {**asdict(match), "quote_source": source if book is not None else None}}
        state = "unverified" if match.outcome == "unverified" else "no_fill"
        if match.filled_quantity:
            updated.update(execution=engine.dump(), remaining=match.filled_quantity)
            state = "open"
        await asyncio.to_thread(self.store.update, trade, now, state, updated)
        self.sent = None
        self.delay = ACTIVE_SECONDS

    @staticmethod
    def restore_exits(trade):
        data = trade["payload"]
        entry = data["entry"]
        policy = POLICIES.get(data.get("strategy"))
        scalp = policy is not None
        engine = PaperExecution(state=data["execution"], depth_share=SCALP_DEPTH_SHARE if scalp else Decimal(1))
        terms = dict(side=data["side"], quantity=_amount(entry["filled_quantity"]),
                     entry_price=_amount(entry["average_price"]), entry_at=entry["arrival_at"],
                     window_end=trade["window_end"], quantity_step=_amount(data["minimum_quantity"]),
                     price_tick=_amount(data["price_tick"]), fee_coefficient=_amount(data["fee_coefficient"]),
                     state=data.get("exit_state"))
        if scalp:
            return ScalpExits(engine, **terms, entry_cost=_amount(entry["gross"]) + _amount(entry["fee"]),
                              policy=policy)
        return PaperExits(engine, **terms, take_profit_fraction=_amount(data["take_profit_fraction"]),
                          stop_loss_fraction=_amount(data["stop_loss_fraction"]))

    async def manage_exits(self, trade):
        slug = trade["slug"]
        if self.exit_slug != slug:
            self.exit_engine = self.restore_exits(trade)
            self.exit_slug = slug
        exits = self.exit_engine
        now = self.clock()
        payout = None
        book, market_open = None, True
        if now >= trade["window_end"]:
            if exits.remaining:
                payout = await self.settlement(slug, trade["window_start"], trade["window_end"], now)
        else:
            try:
                book = await asyncio.to_thread(self.exit_books.exit_snapshot, slug)
            except BookUnavailable:
                market_open = False
        now = self.clock()
        events = exits.advance(now, book, market_open=market_open, official_yes_payout=payout)
        state = "settling" if now >= trade["window_end"] else "open"
        if not exits.remaining:
            state = "closed"
        self.delay = SETTLING_SECONDS if state == "settling" else ACTIVE_SECONDS
        next_action = exits.next_action_at
        if state == "open" and next_action is not None and next_action > now:
            self.delay = min(self.delay, max(.01, next_action - now))
        data = trade["payload"]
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


async def run_oil_d_paper(directory, stop, snapshot, *, live_journal, book_updates=None):
    """Use the shared WTI stream and budgeted public requests for fallback evidence."""
    account = None
    next_lookup = float("-inf")
    tape = tape_path(directory)
    product, = wti_products(("15m",))
    async with httpx.AsyncClient(base_url=BASE, timeout=3) as client:
        feed = None
        quote_feed = Feed(ReadOnlyVenueClient(client, min_interval=.2, max_retries=0, priority="wti_signal"),
                          client)

        async def settlement(slug, start, end, now):
            nonlocal feed, next_lookup
            if not tape.is_file():
                return None
            payout = await asyncio.to_thread(official_payout, tape, slug, start, end, now)
            if payout is not None or time.monotonic() < next_lookup:
                return payout
            next_lookup = time.monotonic() + SETTLEMENT_INTERVAL
            if feed is None:
                feed = Feed(ReadOnlyVenueClient(client, min_interval=.2, max_retries=0), client)
            try:
                result = await asyncio.wait_for(feed.settlement(product, start), timeout=4)
            except (TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError):
                return None
            if result is None or result.slug != slug:
                return None
            recorded = await asyncio.to_thread(Tape, tape)
            await asyncio.to_thread(recorded.record_settlement, result, time.time())
            return _amount(result.yes_payout)

        last_error, last_revision = None, None
        try:
            while not stop.is_set():
                started = time.monotonic()
                revision = book_updates.book_revision() if book_updates is not None else None
                wake = False
                try:
                    if account is None:
                        store = await asyncio.to_thread(PaperAccount, paper_path(directory), time.time(),
                                                        live_journal=live_journal)
                        strategy = await asyncio.to_thread(store.strategy)
                        policy = paper_scalp_policy(strategy)
                        scalp_data = ((await asyncio.to_thread(ScalpData, directory, policy.version))
                                      if policy is not None else None)
                        coverage = (await asyncio.to_thread(QuoteCoverage, directory)) if scalp_data is not None else None
                        account = OilDPaper(directory, store, snapshot, settlement, scalp_data=scalp_data,
                                            quote_feed=quote_feed if scalp_data is not None else None,
                                            quote_watermark=book_updates.latest_exchange_time if book_updates else None,
                                            coverage=coverage, policy=policy or SCALP_V1)
                    await account.tick(book_changed=revision is not None and revision != last_revision)
                    last_revision = revision
                    delay, last_error = account.delay, None
                    wake = book_updates is not None and account.wake_on_book
                except (OSError, sqlite3.Error, ValueError, ArithmeticError, TypeError, KeyError) as exc:
                    if account is not None:
                        account.exit_slug = None
                        try:
                            await asyncio.to_thread(account.store.heartbeat, time.time(), False, "worker_error", error=True)
                        except (OSError, sqlite3.Error):
                            pass
                        account.last_gate = None
                    error = type(exc).__name__
                    if error != last_error:
                        LOG.warning("Oil D paper execution skipped a check (%s)", error, exc_info=True)
                    delay, last_error = SCAN_SECONDS, error
                try:
                    if wake:
                        newest = await book_updates.wait_for_book(revision, timeout=delay)
                        if newest != revision:
                            throttle = REACTIVE_SCAN_SECONDS - (time.monotonic() - started)
                            if throttle > 0:
                                await asyncio.wait_for(stop.wait(), timeout=min(delay, throttle))
                    else:
                        await asyncio.wait_for(stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
        finally:
            if account is not None and account.pending is not None:
                await account.finish_entry("worker_stopped")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--journal", type=Path, default=paper_path(WTI.directory()))
    parser.add_argument("--json", action="store_true", help="include all orders and transitions in the period")
    parser.add_argument("--start-scalp-baseline", action="store_true",
                        help="archive the paper ledger and start --strategy while the worker is stopped")
    parser.add_argument("--strategy", choices=sorted(POLICIES), default=DEFAULT_POLICY.version,
                        help=f"paper experiment for --start-scalp-baseline (default {DEFAULT_POLICY.version})")
    args = parser.parse_args()
    if args.hours < 1:
        parser.error("--hours must be positive")
    now = time.time()
    if args.start_scalp_baseline:
        import fcntl

        directory = WTI.directory()
        live = live_path(directory)
        if args.journal != paper_path(directory) or not args.journal.is_file() or not live.is_file():
            parser.error("the active paper and live journals must already exist")
        with live.with_suffix(".lock").open("a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                parser.error("stop the Oil D worker before starting a new paper baseline")
            store = PaperAccount(args.journal, now, live_journal=live)
            archive, started = store.start_baseline(args.strategy, now)
        print(f"{args.strategy} {'started with $100.00' if started else 'already started'} | archive {archive.name}")
        return
    result = report(args.journal, now - args.hours * 3600, now, detail=args.json)
    if args.json:
        print(json.dumps(result, default=str, indent=2))
        return
    print(f"Oil D 15m execution paper | {result['strategy']} | {args.hours}h | PAPER ONLY")
    if result["started_at"] is None:
        print("Waiting for the Oil D execution paper account to start.")
        return
    started = datetime.fromtimestamp(result["started_at"], timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    print(f"Started {started} | ${result['starting_budget']:g} starting budget | ${result['entry_cap']:g} entry cap | "
          f"${result['loss_cap']:g} realized loss limit")
    print(f"Balance ${result['balance']:.2f} | buying power ${result['buying_power']:.2f} | "
          f"realized ${result['realized_pnl']:+.2f} | loss guard {'stopped' if result['loss_guard'] else 'ready'}")
    if result["last_heartbeat"]:
        state = result["worker_state"]
        gate = "allowed" if result["entries_allowed"] else "blocked"
        print(f"Worker {state} | new entries {gate} | last check {result['last_heartbeat']}")
    print(f"Period P&L ${result['period_net']:+.2f} on {result['closed_in_period']} closed trades | "
          f"quote gaps affected {result['closed_with_coverage_gap']} trades")
    for label, key in (("Entry outcomes", "entry_outcomes"), ("Entry checks skipped", "skip_reasons")):
        if result[key]:
            print(label + " | " + ", ".join(f"{name} {count}" for name, count in result[key].items()))
    if result["active"]:
        print("Active | " + " | ".join(str(value) for value in result["active"].values() if value is not None))


if __name__ == "__main__":
    main()
