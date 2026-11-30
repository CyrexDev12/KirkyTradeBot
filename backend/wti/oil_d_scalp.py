"""Oil D execution policies for the paper account.

``scalp-v1`` is the original short-horizon scalp. ``scalp-v2`` keeps the same live-modeled
execution (WebSocket books, latency, 25% of displayed depth, official settlement) and changes
the strategy:

* the buy limit is the highest price that still clears the model's edge after the entry fee,
  instead of the first ask seen (so a price that moved the signal's way is not rejected while
  the edge is still there);
* the 15-second WTI move is recorded but no longer required, and the WTI price behind the
  decision must be at most 3 seconds old (a stale reference shows an edge that is only old news);
* positions hold to official settlement, which charges no exit fee, with only a large
  take-profit (half the remaining upside) and no 60-second timeout or adverse-mark stop.
"""

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP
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


@dataclass(frozen=True)
class ScalpPolicy:
    """Entry and exit rules for one named paper experiment."""
    version: str
    limit: str  # "ask": freeze the first ask seen; "fair": highest price that keeps the modeled edge
    require_move: bool  # require a 15-second WTI move in the signal direction
    max_reference_age: float | None  # seconds; None keeps v1's 10-second reference window
    require_exit_depth: bool  # a scalp needs bids to sell into; a settlement hold does not
    target_net: Decimal  # fixed net profit per contract to take
    target_share: Decimal  # share of the remaining upside (1 - cost per contract) to take
    stop_net: Decimal | None  # adverse executable mark per contract; None = no stop
    hold_seconds: float | None  # time exit; None = hold to settlement
    max_price: Decimal = Decimal(".90")
    ready_delay_seconds: float = .5

    @property
    def min_seconds_left(self):
        return (self.hold_seconds or 0) + EXIT_BUFFER + 5.0

    def target(self, entry_cost, quantity):
        """Net profit on the position at which to take profit."""
        return self.target_net * quantity + self.target_share * (quantity - entry_cost)

    def config(self):
        return {"quantity": str(SCALP_QUANTITY), "minimum_ask": str(SCALP_MIN_PRICE),
                "maximum_spread": str(SCALP_MAX_SPREAD), "depth_share": str(SCALP_DEPTH_SHARE),
                "hold_seconds": self.hold_seconds, "target_net_per_contract": str(self.target_net),
                "target_share_of_upside": str(self.target_share),
                "stop_net_per_contract": str(self.stop_net) if self.stop_net is not None else None,
                "ready_delay_seconds": self.ready_delay_seconds, "limit": self.limit,
                "require_wti_move": self.require_move, "max_reference_age": self.max_reference_age,
                "require_exit_depth": self.require_exit_depth, "maximum_price": str(self.max_price)}


SCALP_V1 = ScalpPolicy(SCALP_VERSION, "ask", True, None, True, SCALP_TARGET_NET, ZERO, SCALP_STOP_NET,
                       SCALP_HOLD_SECONDS)
SCALP_V2 = ScalpPolicy("scalp-v2", "fair", False, 3.0, False, ZERO, Decimal(".5"), None, None)
POLICIES = {policy.version: policy for policy in (SCALP_V1, SCALP_V2)}
DEFAULT_POLICY = SCALP_V2


def fair_limit(fair_side, theta, min_edge, tick, ceiling=Decimal(".90")):
    """Highest tick price with ``fair - price - entry fee >= min_edge``; None if none qualifies."""
    try:
        fair, theta, edge, tick, ceiling = map(_amount, (fair_side, theta, min_edge, tick, ceiling))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not ZERO < tick < ONE:
        return None
    price = ((min(fair - edge, ceiling, ONE - tick)) / tick).to_integral_value(rounding=ROUND_DOWN) * tick
    while price >= tick:
        # The same tolerance as the simulated fill's edge check.
        if fair - price - theta * price * (ONE - price) + Decimal("0.0000000001") >= edge:
            return price
        price -= tick
    return None


def scalp_entry(window, intent, book, *, now, reference_move, policy=SCALP_V1, reference_at=None) -> ScalpEntry:
    """Constrain an Oil D signal using the policy's reference, price and depth rules."""
    if intent is None:
        return ScalpEntry(None, "no_oil_d_signal")
    if window.end - now <= policy.min_seconds_left:
        return ScalpEntry(None, "scalp_too_late")
    if policy.require_move:
        if reference_move is None or not isfinite(reference_move):
            return ScalpEntry(None, "scalp_reference_move_missing")
        if reference_move == 0 or (reference_move > 0) != (intent.side == "UP"):
            return ScalpEntry(None, "scalp_reference_move_against_side")
    if policy.max_reference_age is not None and (
            reference_at is None or not isfinite(reference_at)
            or not 0 <= now - reference_at <= policy.max_reference_age):
        return ScalpEntry(None, "scalp_reference_stale")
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
    if policy.limit == "fair":
        fair_side = intent.fair_up if intent.side == "UP" else 1 - intent.fair_up
        limit = fair_limit(fair_side, intent.theta, intent.min_edge, tick, policy.max_price)
        if limit is None or ask > limit:
            return ScalpEntry(None, "scalp_ask_above_limit")
    else:
        if ask > intent.limit:
            return ScalpEntry(None, "scalp_ask_above_limit")
        limit = ask
    if ask - bid > SCALP_MAX_SPREAD:
        return ScalpEntry(None, "scalp_spread_too_wide")
    if _aligned(SCALP_DEPTH_SHARE * ask_size, step) < quantity:
        return ScalpEntry(None, "scalp_insufficient_entry_depth")
    if policy.require_exit_depth and _aligned(SCALP_DEPTH_SHARE * bid_size, step) < quantity:
        return ScalpEntry(None, "scalp_insufficient_exit_depth")

    entry_cost = ask * quantity + modeled_fee(((ask, quantity),), intent.theta)
    sale_proceeds = bid * quantity - modeled_fee(((bid, quantity),), intent.theta)
    if policy.stop_net is not None and sale_proceeds - entry_cost <= -policy.stop_net * quantity:
        return ScalpEntry(None, "scalp_round_trip_already_at_stop")
    highest_sale = ONE - tick
    max_proceeds = highest_sale * quantity - modeled_fee(((highest_sale, quantity),), intent.theta)
    if max_proceeds - entry_cost < policy.target(entry_cost, quantity):
        return ScalpEntry(None, "scalp_target_unreachable")
    fee_per_contract = max(MIN_FEE_RESERVE, intent.theta / 4)
    budget = quantity * (limit + fee_per_contract) + FIXED_FEE_RESERVE
    return ScalpEntry(replace(intent, quantity=quantity, limit=limit, budget=budget), "scalp_candidate")


class ScalpExits(PaperExits):
    """Close on an executable net target, an adverse mark, a holding limit, or official settlement."""

    def __init__(self, execution, *, side, quantity, entry_price, entry_cost, entry_at, window_end,
                 quantity_step, price_tick, fee_coefficient, state=None, exit_latency=SCALP_EXIT_LATENCY,
                 policy=SCALP_V1):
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
        self.policy = policy
        self.time_exit_at = entry_at + policy.hold_seconds if policy.hold_seconds is not None else None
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
        if self.time_exit_at is not None and self._last_at < self.time_exit_at and not self._liquidation_kind:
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
        needed = (self.entry_cost + self.policy.target(self.entry_cost, self.position_size)
                  - (self.gross - self.fees))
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
        if self.time_exit_at is not None and at >= self.time_exit_at and self._liquidation_kind is None:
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
        stop = self.policy.stop_net
        if (stop is not None and self._liquidation_kind is None
                and self.entry_cost / self.position_size - mark >= stop):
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
