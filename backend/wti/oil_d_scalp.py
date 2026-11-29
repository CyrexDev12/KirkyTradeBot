"""Experimental short-horizon Oil D execution policy for paper positions."""

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_UP
from math import isfinite

from .live_books import EXIT_BUFFER, usable
from .oil_d_shadow_strategy import FIXED_FEE_RESERVE, MIN_FEE_RESERVE, ShadowIntent
from .paper_execution import (
    EXIT_SEND_BUFFER,
    ONE,
    STOP_RETRY_SECONDS,
    ZERO,
    ExitEvent,
    PaperExits,
    _aligned,
    _amount,
    modeled_fee,
)


SCALP_VERSION = "scalp-v1"
SCALP_QUANTITY = Decimal("1.00")
SCALP_MIN_PRICE = Decimal(".40")
SCALP_MAX_SPREAD = Decimal(".02")
SCALP_DEPTH_SHARE = Decimal(".25")
SCALP_TARGET_NET = Decimal(".03")
SCALP_STOP_NET = Decimal(".06")
SCALP_HOLD_SECONDS = 60.0
SCALP_MIN_SECONDS_LEFT = SCALP_HOLD_SECONDS + EXIT_BUFFER + 5.0
SCALP_EXIT_LATENCY = .25


@dataclass(frozen=True)
class ScalpEntry:
    intent: ShadowIntent | None
    reason: str


def scalp_entry(window, intent, book, *, now, reference_move) -> ScalpEntry:
    """Constrain an Oil D signal using near-term direction and two-sided executable depth."""
    if intent is None:
        return ScalpEntry(None, "no_oil_d_signal")
    if window.end - now <= SCALP_MIN_SECONDS_LEFT:
        return ScalpEntry(None, "scalp_too_late")
    if reference_move is None or not isfinite(reference_move):
        return ScalpEntry(None, "scalp_reference_move_missing")
    if reference_move == 0 or (reference_move > 0) != (intent.side == "UP"):
        return ScalpEntry(None, "scalp_reference_move_against_side")
    if book is None or not usable(book, now):
        return ScalpEntry(None, "scalp_stale_book")

    bids, asks = book.side_bids(intent.side), book.side_asks(intent.side)
    if not bids or not asks:
        return ScalpEntry(None, "scalp_two_sided_book_required")
    try:
        step, tick = map(_amount, (window.minimum_quantity, window.price_tick))
        bid, bid_size = map(_amount, bids[0])
        ask, ask_size = map(_amount, asks[0])
    except (InvalidOperation, ValueError, TypeError):
        return ScalpEntry(None, "scalp_invalid_market_terms")
    if step <= ZERO or not ZERO < tick <= Decimal(".5") or not ZERO < bid <= ask < ONE:
        return ScalpEntry(None, "scalp_invalid_market_terms")

    quantity = _aligned(SCALP_QUANTITY, step)
    if quantity < step:
        return ScalpEntry(None, "scalp_quantity_below_minimum")
    if ask < SCALP_MIN_PRICE:
        return ScalpEntry(None, "scalp_price_below_floor")
    if ask > intent.limit:
        return ScalpEntry(None, "scalp_ask_above_limit")
    if ask - bid > SCALP_MAX_SPREAD:
        return ScalpEntry(None, "scalp_spread_too_wide")
    if _aligned(SCALP_DEPTH_SHARE * ask_size, step) < quantity:
        return ScalpEntry(None, "scalp_insufficient_entry_depth")
    if _aligned(SCALP_DEPTH_SHARE * bid_size, step) < quantity:
        return ScalpEntry(None, "scalp_insufficient_exit_depth")

    entry_cost = ask * quantity + modeled_fee(((ask, quantity),), intent.theta)
    sale_proceeds = bid * quantity - modeled_fee(((bid, quantity),), intent.theta)
    if sale_proceeds - entry_cost <= -SCALP_STOP_NET * quantity:
        return ScalpEntry(None, "scalp_round_trip_already_at_stop")
    highest_sale = ONE - tick
    max_proceeds = highest_sale * quantity - modeled_fee(((highest_sale, quantity),), intent.theta)
    if max_proceeds - entry_cost < SCALP_TARGET_NET * quantity:
        return ScalpEntry(None, "scalp_target_unreachable")
    fee_per_contract = max(MIN_FEE_RESERVE, intent.theta / 4)
    budget = quantity * (ask + fee_per_contract) + FIXED_FEE_RESERVE
    return ScalpEntry(replace(intent, quantity=quantity, limit=ask, budget=budget), "scalp_candidate")


class ScalpExits(PaperExits):
    """Close on an executable net target, an adverse mark, or a short holding limit."""

    def __init__(self, execution, *, side, quantity, entry_price, entry_cost, entry_at, window_end,
                 quantity_step, price_tick, fee_coefficient, state=None, exit_latency=SCALP_EXIT_LATENCY):
        state = state or {"state": "scalp_monitoring"}
        super().__init__(execution, side=side, quantity=quantity, entry_price=entry_price, entry_at=entry_at,
                         window_end=window_end, quantity_step=quantity_step, price_tick=price_tick,
                         fee_coefficient=fee_coefficient, state=state)
        self.entry_cost = _amount(entry_cost)
        if self.entry_cost <= ZERO:
            raise ValueError("The scalp entry cost must be positive")
        if not isfinite(exit_latency) or exit_latency <= 0:
            raise ValueError("The modeled scalp exit latency must be positive")
        self.position_size = _amount(quantity)
        self.time_exit_at = entry_at + SCALP_HOLD_SECONDS
        self.exit_latency = exit_latency
        self._liquidation_kind = state.get("liquidation_kind")
        self._pending_kind = state.get("pending_kind")
        self._pending_limit = _amount(state["pending_limit"]) if state.get("pending_limit") is not None else None
        self._submitted_book_at = state.get("submitted_book_at")

    @property
    def next_action_at(self):
        if not self.remaining:
            return None
        if self.state == "awaiting_settlement":
            return self.window_end if self._last_at < self.window_end else None
        if self._action_at is not None:
            return min(self.cutoff, self._action_at)
        if self._last_at < self.time_exit_at and not self._liquidation_kind:
            return min(self.cutoff, self.time_exit_at)
        return min(self.cutoff, max(self._last_at, self._retry_at))

    def dump(self):
        return {**super().dump(), "liquidation_kind": self._liquidation_kind, "pending_kind": self._pending_kind,
                "pending_limit": str(self._pending_limit) if self._pending_limit is not None else None,
                "submitted_book_at": self._submitted_book_at, "time_exit_at": self.time_exit_at}

    def _sale(self, at, book, limit, *, market_open=True, consume=False, minimum_quote_at=None):
        return self.execution.match_ioc(
            book, side=self.side, action="sell", quantity=self.remaining, limit=limit, arrival_at=at,
            cutoff=self.cutoff, quantity_step=self.step, fee_coefficient=self.theta, market_open=market_open,
            consume=consume, minimum_quote_at=minimum_quote_at,
        )

    def _target_limit(self):
        needed = self.entry_cost + SCALP_TARGET_NET * self.position_size - (self.gross - self.fees)
        # At or above the pre-fee floor, the most expensive fee is at 50 cents or the floor.
        pre_fee_floor = max(self.tick, _aligned(needed / self.remaining, self.tick, ROUND_UP))
        if pre_fee_floor >= ONE:
            return pre_fee_floor
        fee_price = max(Decimal(".50"), pre_fee_floor)
        fee_bound = modeled_fee(((fee_price, self.remaining),), self.theta)
        return max(self.tick, _aligned((needed + fee_bound) / self.remaining, self.tick, ROUND_UP))

    def _submit(self, kind, at, book, limit, events):
        self._pending_kind = kind
        self._pending_limit = limit
        self._submitted_book_at = book.at
        self._action_at = at + self.exit_latency
        self.state = "scalp_exit_pending"
        events.append(ExitEvent(f"{kind}_submitted", at, quantity=self.remaining, limit=limit))

    def _record_arrival(self, at, book, market_open, events):
        match = self._sale(at, book, self._pending_limit, market_open=market_open, consume=True,
                           minimum_quote_at=self._submitted_book_at)
        if match.outcome in ("unverified", "expired"):
            self.coverage_reason = self.coverage_reason or match.reason
        kind, limit = self._pending_kind, self._pending_limit
        self.state, self._action_at = "scalp_monitoring", None
        self._pending_kind = self._pending_limit = self._submitted_book_at = None
        self._retry_at = at + STOP_RETRY_SECONDS
        self._apply(at, match, f"{kind}_ioc", events, limit=limit, record_unfilled=True)

    def advance(self, at, book, *, market_open=True, official_yes_payout=None):
        if not isfinite(at) or at < self._last_at:
            raise ValueError("Paper exit time went backwards")
        if not self.remaining:
            return ()
        self._last_at = at
        events = []
        book = self._observe(at, book, market_open)
        if self._action_at is not None and at >= self._action_at:
            self._record_arrival(at, book, market_open, events)
        if not self.remaining:
            return tuple(events)
        if at >= self.cutoff:
            self.state, self._action_at = "awaiting_settlement", None
            self._settle(at, official_yes_payout, events)
            return tuple(events)
        if at >= self.time_exit_at and self._liquidation_kind is None:
            self._liquidation_kind = "timeout"
            events.append(ExitEvent("timeout_triggered", at, quantity=self.remaining))
        if (self._action_at is not None or book is None or at < self._retry_at
                or at + max(EXIT_SEND_BUFFER, self.exit_latency) >= self.cutoff):
            return tuple(events)

        best = self.execution._best_bid(self.side)
        if best is None or best < self.tick:
            return tuple(events)
        liquidation = self._sale(at, book, self.tick)
        if not liquidation.quantity:
            return tuple(events)

        # Use the quote's executable depth, including partial liquidity, for downside checks.
        mark = (liquidation.gross - liquidation.fee) / liquidation.quantity
        if self._liquidation_kind is None and self.entry_cost / self.position_size - mark >= SCALP_STOP_NET:
            self._liquidation_kind, self.stop_at = "stop", at
            events.append(ExitEvent("stop_triggered", at, quantity=self.remaining, limit=best))
        if self._liquidation_kind is not None:
            worst_executable = liquidation.levels[-1][0]
            floor = max(self.tick, _aligned(worst_executable - 2 * self.tick, self.tick))
            self._submit(self._liquidation_kind, at, book, floor, events)
            return tuple(events)

        target = self._target_limit()
        if target < ONE and self._sale(at, book, target).quantity == self.remaining:
            self._submit("target", at, book, target, events)
        return tuple(events)
