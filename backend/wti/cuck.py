"""The cuck rule: Oil D's hourly leg in the live pilot (docs/CUCK_RULE.md).

Oil D keeps its 15-minute strategy unchanged. The cuck rule adds entries on the WTI *hourly*
Up/Down market, only in its last minutes:

* from 12 minutes to 30 seconds before the hour ends (``WTI_CUCK_LAST_SECONDS`` /
  ``WTI_CUCK_STOP_BEFORE_END``);
* Oil D's fair value (the market blend) must beat the best ask by 11c or more after the entry fee
  (``WTI_CUCK_MIN_EDGE``), with the ask between 10c and 90c (``WTI_CUCK_PRICE_RANGE``);
* the buy limit is the highest price that still keeps that edge;
* the position holds to official settlement: no take-profit and no stop.

The scheduled-news and price-shock holds that gate Oil D's 15-minute entries apply here too.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math

from ..updown.model import taker_fee
from .commodity import WTI
from .oil_d_scalp import fair_limit

CUCK_SOURCE = "cuck"
HOUR = 3600


def cuck_settings(base=None):
    return WTI.model_settings("CUCK", base)


@dataclass(frozen=True)
class CuckSignal:
    side: str
    fair_up: float
    ask: float
    edge: float
    limit: Decimal
    theta: Decimal


def in_cuck_window(start, end, now, settings) -> bool:
    return end - start == HOUR and start + settings.entry_after_seconds <= now <= end - settings.entry_before_end_seconds


def cuck_signal(window, book, inputs, now, *, settings, model, hold=None):
    """Return ``(CuckSignal | None, reason)`` for the hourly window at ``now``."""
    if window is None or window.horizon != "1h" or window.end - window.start != HOUR:
        return None, "no hourly WTI window"
    if window.status != "MARKET_STATUS_OPEN":
        return None, f"hourly market not open ({window.status})"
    if window.price_to_beat is None or not window.price_tick or not window.minimum_quantity:
        return None, "hourly contract terms not published yet"
    if not in_cuck_window(window.start, window.end, now, settings):
        return None, "outside the cuck rule's last minutes"
    if inputs is None or not (0 <= now - inputs.published_at <= settings.max_index_age
                              and 0 <= now - inputs.index_at <= settings.max_index_age):
        return None, "WTI reference price unavailable or stale"
    if hold:
        return None, hold
    if book is None:
        return None, "no hourly order book"
    try:
        fair_up = model.model_d(window.price_to_beat, inputs.index_price, window.end - now, inputs.minute_closes,
                                book, now, window.end)
    except (ValueError, ArithmeticError):
        return None, "model inputs unavailable"
    if not math.isfinite(fair_up):
        return None, "model inputs unavailable"
    best = None
    for side, fair in (("UP", fair_up), ("DOWN", 1 - fair_up)):
        asks = book.side_asks(side)
        if not asks:
            continue
        ask = float(asks[0][0])
        if not settings.price_min <= ask <= settings.price_max:
            continue
        edge = fair - ask - taker_fee(ask, window.theta)
        if best is None or edge > best[2]:
            best = (side, fair, edge, ask)
    if best is None:
        return None, "both sides priced outside the cuck rule's range"
    side, fair, edge, ask = best
    if edge < settings.min_edge:
        return None, f"best edge {edge * 100:.1f}c below the cuck rule's {settings.min_edge * 100:.0f}c"
    theta = Decimal(str(window.theta))
    limit = fair_limit(Decimal(str(fair)), theta, Decimal(str(settings.min_edge)), Decimal(str(window.price_tick)),
                       Decimal(str(settings.price_max)))
    if limit is None or Decimal(str(ask)) > limit:
        return None, "the ask is above the cuck rule's limit"
    return CuckSignal(side, fair_up, ask, edge, limit, theta), "cuck_signal"
