import asyncio
from decimal import Decimal

from backend.gold import GOLD_PAPER_ENTRY_CAP, GOLD_PAPER_LOSS_CAP
from backend.gold.market_data import GoldInputs, GoldSignals, market_slug
from backend.gold.paper_execution import GoldPaper
from backend.updown.feed import Settlement
from backend.updown.strategy import Book, Window
from backend.wti.live_store import LiveStore, live_path
from backend.wti.oil_d_paper_store import PaperAccount, events, paper_path, report
from backend.wti.paper_execution import modeled_fee
from backend.wti.tape import Tape, tape_path


WINDOW = Window("gold", market_slug(900), 900, 1800, 100, "MARKET_STATUS_OPEN", .095, rule="point",
                minimum_quantity="0.01", price_tick="0.01")


class GoldMarket:
    def __init__(self, directory):
        self.directory = directory
        self.now = 1000.0
        self.current_book = None
        self.halted = False
        self.payout = None
        self.settlements = []
        self.live = LiveStore(live_path(directory))
        self.live.disable(990, "New entries stopped by fixture.")
        self.paper = PaperAccount(paper_path(directory), self.now, live_journal=self.live.path,
                                  entry_cap=GOLD_PAPER_ENTRY_CAP, loss_cap=GOLD_PAPER_LOSS_CAP)
        self.signals = GoldSignals(self.snapshot, self.clock)
        self.tape = Tape(tape_path(paper_path(directory).parent))
        self.tape.record_window(WINDOW)

    def clock(self):
        return self.now

    def snapshot(self, slug):
        assert slug == WINDOW.slug
        return self.current_book, self.halted

    def quote(self, at, *, price=102, bid=.49, ask=.50, size=100, exchange_at=None):
        self.now = at
        self.current_book = Book(((bid, size),), ((ask, size),), at,
                                 at if exchange_at is None else exchange_at, sequence=round(at * 1000))
        self.signals.latest = (WINDOW, GoldInputs(at, price, .0002, price, at))

    async def book(self, slug):
        raise AssertionError("A fresh Gold stream should need no direct REST book")

    async def settlement(self, product, start):
        assert product.key == "gold-15m" and start == WINDOW.start and self.now >= WINDOW.end
        self.settlements.append(start)
        return self.payout

    def runner(self):
        return GoldPaper(self.directory, self.paper, self.signals, self, self, self.clock)

    async def send(self, runner):
        self.quote(1000)
        await runner.tick()
        self.quote(1002)
        await runner.tick()
        trade = self.paper.active()
        assert trade and trade["state"] == "sent"
        return trade["payload"]["arrival_due"]


def test_gold_entry_keeps_delay_and_limit_and_simulates_partial_ioc(tmp_path):
    market = GoldMarket(tmp_path)
    runner = market.runner()

    async def exercise():
        market.quote(1000)
        await runner.tick()
        _, intent = runner.pending
        assert (intent.signal_at, intent.ready_at, intent.deadline, intent.limit) == (1000, 1002, 1008, Decimal(".50"))

        market.quote(1001.9)
        market.now = intent.ready_at
        await runner.tick()
        assert market.paper.active() is None
        market.quote(1002.1, ask=.52)
        await runner.tick()
        assert market.paper.active() is None and runner.last_rejection == "price_above_limit"

        market.quote(1002.2)
        await runner.tick()
        trade = market.paper.active()
        payload = trade["payload"]
        assert trade["state"] == "sent" and Decimal(payload["limit"]) == intent.limit
        assert Decimal(payload["reserved_amount"]) <= GOLD_PAPER_ENTRY_CAP
        arrival = payload["arrival_due"]
        assert arrival == trade["sent_at"] + .15

        market.quote(arrival - .01, ask=.49, size=2.4)
        await runner.tick()
        assert market.paper.active()["state"] == "sent"
        market.quote(arrival, ask=.49, size=2.4)
        await runner.tick()
        trade = market.paper.active()
        fill = trade["payload"]["entry"]
        assert trade["state"] == "open" and fill["outcome"] == "partial"
        assert fill["arrival_at"] == arrival and Decimal(fill["filled_quantity"]) == Decimal(".60")
        assert Decimal(fill["average_price"]) == Decimal(".49")
        assert Decimal(fill["fee"]) == modeled_fee(((Decimal(".49"), Decimal(".60")),), Decimal(".095"))

    asyncio.run(exercise())
    assert "entry_partial" in [row["kind"] for row in events(market.paper.path)["events"]]


def test_gold_paper_restarts_and_preserves_favorable_exit_and_official_settlement(tmp_path):
    market = GoldMarket(tmp_path)

    async def exercise():
        runner = market.runner()
        arrival = await market.send(runner)
        market.quote(arrival, ask=.49, size=2.4)
        await runner.tick()
        entry = market.paper.active()["payload"]["entry"]

        market.quote(arrival + 1)
        await runner.tick()
        market.quote(arrival + 1.25)
        await runner.tick()
        assert market.paper.active()["payload"]["exit_state"]["state"] == "target_working"

        trigger = arrival + 2
        market.quote(trigger, price=100, bid=.62, ask=.63)
        await runner.tick()
        pending = market.paper.active()["payload"]
        assert pending["exit_state"]["state"] == "target_cancelling"
        assert Decimal(pending["exit_state"]["model_exit_limit"]) == Decimal(".62")

        restarted = market.runner()
        market.quote(trigger + .25, bid=.62, ask=.63)
        await restarted.tick()
        market.quote(trigger + 1, bid=.62, ask=.63)
        await restarted.tick()
        market.quote(trigger + 1.25, bid=.62, ask=.63, size=2)
        await restarted.tick()
        exit_state = market.paper.active()["payload"]
        assert Decimal(exit_state["remaining"]) == Decimal(".10")
        modeled_exit = next(event["match"] for event in exit_state["exit_events"] if event["kind"] == "model_exit_ioc")
        assert modeled_exit["outcome"] == "partial"
        assert Decimal(modeled_exit["average_price"]) == Decimal(".62")

        market.now = WINDOW.end
        await restarted.tick()
        assert market.paper.active()["state"] == "settling"
        market.tape.record_settlement(Settlement(WINDOW.slug, 1, 100, 101), WINDOW.end + 1)
        market.now += 1
        await market.runner().tick()
        assert market.paper.active() is None
        net = (Decimal(modeled_exit["gross"]) - Decimal(modeled_exit["fee"]) + Decimal(".10")
               - Decimal(entry["gross"]) - Decimal(entry["fee"]))
        assert market.paper.realized() == net
        assert market.settlements == [WINDOW.start]

    asyncio.run(exercise())
    kinds = [row["kind"] for row in events(market.paper.path)["events"]]
    assert kinds.count("settlement") == kinds.count("trade_closed") == 1


def test_gold_pending_entry_is_canceled_when_live_resumes(tmp_path):
    market = GoldMarket(tmp_path)
    runner = market.runner()

    async def exercise():
        arrival = await market.send(runner)
        market.live.heartbeat(market.now, {"worker_configured": True, "entries_configured": True})
        assert market.live.resume_operator_pause(market.now)
        market.quote(arrival)
        await runner.tick()
        assert market.paper.active() is None and market.paper.realized() == 0

    asyncio.run(exercise())
    assert report(market.paper.path, 0, market.now)["entry_outcomes"] == {"canceled": 1}


def test_gold_paper_reports_waiting_for_data_with_separate_heartbeat(tmp_path):
    market = GoldMarket(tmp_path)
    market.signals.reason = "Waiting for Gold market-data credentials."
    asyncio.run(market.runner().tick())
    result = report(market.paper.path, 0, market.now)
    assert result["last_heartbeat"] and result["worker_state"] == "waiting"
    assert result["worker_reason"] == market.signals.reason
    assert result["active"] is None and result["balance"] == 100
