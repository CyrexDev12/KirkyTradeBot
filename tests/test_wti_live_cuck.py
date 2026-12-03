"""The cuck rule as Oil D's hourly leg in the live pilot (backend/wti/cuck.py)."""
import asyncio
from decimal import Decimal
import math
import random

import pytest

from backend.updown.feed import Settlement
from backend.updown.strategy import Book, Window
from backend.wti.cuck import cuck_settings, cuck_signal
from backend.wti.live_store import LiveStore, live_path
from backend.wti.live_venue import LiveOrder, MarketRules
from backend.wti.live_worker import Pilot
from backend.wti.models import ModelSet
from backend.wti.oil_d_shadow_inputs import ShadowInputs, publish_shadow_inputs

D = Decimal
HOUR_START = 7_200  # 02:00 UTC, Jan 1 1970: a quiet hour with no scheduled oil news
HOUR_END = HOUR_START + 3600
SLUG = "cpwtif-wti-updown-1h-1970-01-01-0200z"


def closes(level=80.0, n=121, seed=3):
    rng, out = random.Random(seed), [level]
    for _ in range(n - 1):
        out.append(out[-1] * math.exp(rng.gauss(0, 0.0004)))
    return tuple(out)


def window(status="MARKET_STATUS_OPEN"):
    return Window("wti", SLUG, HOUR_START, HOUR_END, 80.0, status, 0.095, "1h", "point",
                  minimum_quantity="0.01", price_tick="0.01")


def inputs(now, price=80.25):
    return ShadowInputs(now, now, price, closes(80.0), None, None)


def test_cuck_signal_needs_the_hourly_market_late_with_an_11c_edge():
    settings, model = cuck_settings(), ModelSet(None, None)
    now = HOUR_END - 600
    book = Book(((0.50, 100),), ((0.55, 100),), now, now)
    signal, reason = cuck_signal(window(), book, inputs(now), now, settings=settings, model=model)
    assert reason == "cuck_signal" and signal.side == "UP" and signal.edge >= 0.11
    fair = signal.fair_up
    assert signal.limit >= D("0.55") and fair - float(signal.limit) - 0.095 * float(signal.limit) * (
        1 - float(signal.limit)) >= 0.11 - 1e-9

    early = HOUR_START + 600
    assert cuck_signal(window(), book, inputs(early), early, settings=settings, model=model)[1] == \
        "outside the cuck rule's last minutes"
    late = HOUR_END - 10
    assert cuck_signal(window(), book, inputs(late), late, settings=settings, model=model)[0] is None
    stale = inputs(now - 60)
    assert cuck_signal(window(), book, stale, now, settings=settings, model=model)[1].startswith("WTI reference")
    assert cuck_signal(window(), book, inputs(now), now, settings=settings, model=model,
                       hold="holding off: EIA")[1] == "holding off: EIA"
    near = Book(((0.50, 100),), ((round(fair - 0.06, 2), 100),), now, now)  # edge under 11c
    signal, reason = cuck_signal(window(), near, inputs(now), now, settings=settings, model=model)
    assert signal is None and "below the cuck rule's 11c" in reason
    fifteen = Window("wti", "cpwtif-wti-updown-15m-x", HOUR_START, HOUR_START + 900, 80.0, "MARKET_STATUS_OPEN",
                     0.095, "15m", "point", minimum_quantity="0.01", price_tick="0.01")
    assert cuck_signal(fifteen, book, inputs(now), now, settings=settings, model=model)[0] is None


class Venue:
    """Venue and public feed for one hourly market."""

    def __init__(self, clock, store):
        self.clock, self.store = clock, store
        self.sent, self.orders, self.position = [], {}, D("0")
        self.window_requests = []
        self.bid, self.ask = 0.50, 0.55
        self.settled, self.settle_product = False, None

    async def window(self, product, start):
        self.window_requests.append(product.key)
        assert product.key == "wti-1h" and start == HOUR_START
        return window()

    async def market(self, slug):
        return MarketRules(slug, D("0.01"), D("0.01"), "MARKET_STATUS_OPEN", HOUR_END)

    async def book(self, slug):
        now = self.clock()
        return Book(((self.bid, 100),), ((self.ask, 100),), now, now, now)

    async def buying_power(self):
        return D("12.00")

    async def positions(self):
        return {SLUG: self.position} if self.position else {}

    async def open_orders(self):
        return tuple(o for o in self.orders.values() if not o.terminal)

    async def submit_limit(self, *, slug, side, action, quantity, price, key, expires_at):
        self.sent.append((slug, side, action, quantity, price, expires_at))
        order_id = f"order-{len(self.sent)}"
        filled, average, fee = quantity, D("0.55"), D("0.02")
        self.position += filled
        reply = LiveOrder(order_id, slug, side, action, quantity, filled, D("0"), price, average,
                          "ORDER_STATE_FILLED", fee)
        self.orders[order_id] = reply
        return reply

    async def order(self, order_id):
        return self.orders[order_id]

    async def cancel(self, order_id, slug):
        raise AssertionError("a cuck rule position has no exit orders to cancel")

    async def settlement(self, product, start):
        self.settle_product = product.key
        return Settlement(SLUG, 1, 80.0, 80.4) if self.settled else None


def test_live_pilot_enters_the_cuck_rule_and_holds_it_to_hourly_settlement_after_opt_out(tmp_path, monkeypatch):
    monkeypatch.setenv("WTI_LIVE_CUCK", "true")
    now = [HOUR_END - 610.0]
    clock = lambda: now[0]  # noqa: E731
    live = LiveStore(live_path(tmp_path))
    venue = Venue(clock, live)
    pilot = Pilot(live, venue, venue, tmp_path, D("12"), clock)

    async def run():
        now[0] = HOUR_END - 600
        publish_shadow_inputs(tmp_path, inputs(now[0]))
        await pilot.tick()
        slug, side, action, quantity, price, expires = venue.sent[0]
        assert (slug, side, action, expires) == (SLUG, "UP", "buy", None)
        assert price >= D("0.55") and quantity * (price + D("0.03")) + D("0.02") <= D("1.00")
        trade = live.active_trade()
        assert trade["window_end"] == HOUR_END
        entry = live.orders(trade["id"])[0]
        assert entry["request"]["signal_source"] == "cuck" and entry["request"]["hold_to_settlement"] is True

        monkeypatch.delenv("WTI_LIVE_CUCK")
        restarted = Pilot(LiveStore(live.path), venue, venue, tmp_path, D("12"), clock)
        for bid in (0.95, 0.10):
            venue.bid, venue.ask = bid, bid + 0.02
            now[0] += 5
            await restarted.tick()
            assert len(venue.sent) == 1 and restarted.report["state"] == "position"
            assert restarted.report["position"]["strategy"] == "cuck rule"
            assert restarted.report["cuck_rule"] == "off"

        now[0] = HOUR_END + 2
        await restarted.tick()
        assert live.active_trade() is not None and restarted.report["state"] == "settling"
        venue.settled = True
        await restarted.tick()
        assert venue.settle_product == "wti-1h"
        assert live.active_trade() is None
        assert live.realized() == quantity * (1 - D("0.55")) - D("0.02")

    asyncio.run(run())


@pytest.mark.parametrize("hourly_flag", (None, "false"), ids=("unset", "off"))
def test_hourly_leg_is_off_without_opt_in_and_fifteen_minute_entries_still_scan(tmp_path, monkeypatch, hourly_flag):
    if hourly_flag is None:
        monkeypatch.delenv("WTI_LIVE_CUCK", raising=False)
    else:
        monkeypatch.setenv("WTI_LIVE_CUCK", hourly_flag)
    monkeypatch.delenv("WTI_LIVE_15M", raising=False)
    monkeypatch.setenv("WTI_CUCK_MIN_EDGE", "invalid")
    now = HOUR_END - 600.0
    live = LiveStore(live_path(tmp_path))
    venue = Venue(lambda: now, live)
    pilot = Pilot(live, venue, venue, tmp_path, D("12"), lambda: now)
    scans = []
    pilot.buy_signals = lambda: scans.append(now) or []
    publish_shadow_inputs(tmp_path, inputs(now))

    asyncio.run(pilot.tick())

    assert scans == [now] and pilot.report["fifteen_minute_leg"] == "on"
    assert venue.window_requests == [] and venue.sent == [] and pilot.report["cuck_rule"] == "off"


def test_enabled_hourly_leg_obeys_the_durable_entry_pause_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("WTI_LIVE_CUCK", "true")
    now = HOUR_END - 600.0
    live = LiveStore(live_path(tmp_path))
    assert live.disable(now - 60)
    restarted = LiveStore(live.path)
    venue = Venue(lambda: now, restarted)
    pilot = Pilot(restarted, venue, venue, tmp_path, D("12"), lambda: now)
    publish_shadow_inputs(tmp_path, inputs(now))

    asyncio.run(pilot.tick())

    assert not restarted.enabled() and pilot.report["state"] == "paused"
    assert venue.window_requests == [] and venue.sent == [] and restarted.active_trade() is None


def test_fifteen_minute_leg_can_be_switched_off_while_the_cuck_rule_trades(tmp_path, monkeypatch):
    monkeypatch.setenv("WTI_LIVE_CUCK", "true")
    monkeypatch.setenv("WTI_LIVE_15M", "false")
    now = [HOUR_END - 600.0]
    live = LiveStore(live_path(tmp_path))
    venue = Venue(lambda: now[0], live)
    pilot = Pilot(live, venue, venue, tmp_path, D("12"), lambda: now[0])
    called = []
    pilot.buy_signals = lambda: called.append(1) or []
    publish_shadow_inputs(tmp_path, inputs(now[0]))
    asyncio.run(pilot.tick())
    assert len(venue.sent) == 1 and venue.sent[0][0] == SLUG  # the hourly leg still entered
    now[0] = HOUR_START + 100  # outside the cuck window: nothing scans the 15-minute signals
    live2 = LiveStore(live_path(tmp_path / "b"))
    other = Pilot(live2, Venue(lambda: now[0], live2), Venue(lambda: now[0], live2), tmp_path / "b", D("12"),
                  lambda: now[0])
    other.buy_signals = lambda: called.append(1) or []
    asyncio.run(other.tick())
    assert called == [] and other.report["fifteen_minute_leg"] == "off"
