from dataclasses import asdict, replace
from decimal import Decimal
import json

from backend.updown.strategy import Book, Window
from backend.wti.oil_d_edge_check import report
from backend.wti.oil_d_scalp import (
    POLICIES, SCALP_DEPTH_SHARE, SCALP_V1, SCALP_V2, ScalpExits, fair_limit, scalp_entry,
)
from backend.wti.oil_d_scalp_data import ScalpData, scalp_data_path
from backend.wti.oil_d_shadow_strategy import ShadowIntent
from backend.wti.paper_execution import PaperExecution
from backend.wti.tape import Tape, tape_path


WINDOW = Window("wti", "wti-15m-test", 900, 1800, 80, "MARKET_STATUS_OPEN", .095,
                rule="point", minimum_quantity="0.01", price_tick="0.01")


def book(at, bid, ask, *, bid_size=10, ask_size=10, exchange_at=None):
    return Book(((bid, bid_size),), ((ask, ask_size),), at, at if exchange_at is None else exchange_at)


def intent(fair_up=.90, side="UP"):
    return ShadowIntent(WINDOW.slug, side, 1000, 1002, 1008, Decimal(".55"), Decimal("4.00"),
                        Decimal("2.00"), fair_up, Decimal(".095"), Decimal(".02"), 1000, 1000, None, ())


def test_fair_limit_is_the_highest_tick_that_keeps_the_edge_after_the_fee():
    # 0.90 fair: 87c leaves 1.93c after a 1.07c fee, 86c leaves 2.86c.
    assert fair_limit(Decimal(".90"), Decimal(".095"), Decimal(".02"), Decimal(".01")) == Decimal(".86")
    assert fair_limit(Decimal(".99"), Decimal(".095"), Decimal(".02"), Decimal(".01")) == Decimal(".90")
    assert fair_limit(Decimal(".02"), Decimal(".095"), Decimal(".02"), Decimal(".01")) is None


def test_v2_buys_above_the_first_ask_while_the_edge_remains():
    # The signal saw 55c; the ask moved to 60c. v1 refuses, v2 still buys because fair is 90%.
    quote = book(1000, .59, .60)
    assert scalp_entry(WINDOW, intent(), quote, now=1000, reference_move=.02).reason == "scalp_ask_above_limit"
    result = scalp_entry(WINDOW, intent(), quote, now=1000, reference_move=None, policy=SCALP_V2,
                         reference_at=999)
    assert result.reason == "scalp_candidate"
    assert result.intent.limit == Decimal(".86")
    assert result.intent.budget == Decimal("1.00") * (Decimal(".86") + Decimal(".03")) + Decimal(".02")
    above = scalp_entry(WINDOW, intent(), book(1000, .86, .87), now=1000, reference_move=None, policy=SCALP_V2,
                        reference_at=999)
    assert above.reason == "scalp_ask_above_limit"


def test_v2_needs_a_fresh_reference_but_no_wti_move_or_exit_depth():
    quote = book(1000, .59, .60, bid_size=3)
    for reference_at in (None, 996.9):
        stale = scalp_entry(WINDOW, intent(), quote, now=1000, reference_move=.02, policy=SCALP_V2,
                            reference_at=reference_at)
        assert stale.reason == "scalp_reference_stale"
    against = scalp_entry(WINDOW, intent(), quote, now=1000, reference_move=-.05, policy=SCALP_V2, reference_at=998)
    assert against.reason == "scalp_candidate"  # the move is recorded, not required
    thin = replace(intent(), limit=Decimal(".60"))
    assert scalp_entry(WINDOW, thin, quote, now=1000, reference_move=.02).reason == "scalp_insufficient_exit_depth"
    # v2 holds to settlement, so it may enter late in the window where the 60-second scalp could not.
    late = scalp_entry(WINDOW, intent(), book(1760, .59, .60), now=1760, reference_move=None, policy=SCALP_V2,
                       reference_at=1759)
    assert late.reason == "scalp_candidate"


def exits(policy, **extra):
    return ScalpExits(PaperExecution(depth_share=SCALP_DEPTH_SHARE), side="UP", quantity="1.00", entry_price=".45",
                      entry_cost=".47", entry_at=1000, window_end=1800, quantity_step=".01", price_tick=".01",
                      fee_coefficient=".095", policy=policy, **extra)


def test_v2_has_no_timeout_or_stop_and_takes_half_the_remaining_upside():
    position = exits(SCALP_V2)
    assert position.time_exit_at is None
    json.dumps(position.dump(), allow_nan=False)
    assert not position.advance(1060, book(1060, .45, .46))  # v1 would time out here
    assert not position.advance(1100, book(1100, .20, .21))  # v1 would stop here
    assert not position.advance(1200, book(1200, .70, .71))  # below the 73.5c net target
    submitted, = position.advance(1300, book(1300, .76, .77))
    assert submitted.kind == "target_submitted" and submitted.limit == Decimal(".76")
    fill, = position.advance(1300.25, book(1300.25, .76, .77))
    assert fill.match.filled_quantity == 1 and position.remaining == 0
    assert position.gross - position.fees - position.entry_cost >= Decimal(".265")


def test_v2_holds_to_official_settlement_and_restores_its_policy():
    position = exits(SCALP_V2)
    assert not position.advance(1500, book(1500, .60, .61))
    restored = exits(SCALP_V2, state=position.dump())
    restored.execution = PaperExecution(depth_share=SCALP_DEPTH_SHARE, state=position.execution.dump())
    assert not restored.advance(1796, None)
    settle, = restored.advance(1805, None, official_yes_payout="1")
    assert settle.kind == "settled" and settle.proceeds == Decimal("1.00")
    assert restored.remaining == 0
    assert POLICIES == {"scalp-v1": SCALP_V1, "scalp-v2": SCALP_V2}


def test_edge_check_compares_dry_run_frozen_ask_fair_cap_and_available_prices(tmp_path):
    tape = Tape(tape_path(tmp_path))
    tape.record_window(WINDOW)
    # After the 55c signal the ask moves to 60c and stays there; the contract settles Up.
    for at in (1001, 1002, 1003):
        tape.append(WINDOW.slug, at, "stream", "book", asdict(book(at, .59, .60)))
    tape.record_settlement(type("S", (), {"yes_payout": 1, "slug": WINDOW.slug})(), 1810)
    data = ScalpData(tmp_path, SCALP_V2.version)
    evaluation = type("E", (), {"fair_up": .90, "fair_up_b": .80, "reason": "buy_signal", "gate": None,
                                "intent": intent()})()
    data.record_decision(1000, WINDOW, book(1000, .54, .55), evaluation, None, "scalp_candidate", state="flat")
    data.record_decision(1005, WINDOW, book(1005, .59, .60), evaluation, None, "scalp_ask_above_limit", state="flat")
    assert scalp_data_path(tmp_path).is_file()

    result = report(tmp_path, 900, 1900, detail=True)
    d = result["models"]["D"]
    assert d["dry_run"]["filled"] == 1 and d["dry_run"]["average_price"] == Decimal(".55")
    assert d["frozen_ask"]["filled"] == 0  # the ask never came back to 55c
    assert d["fair_cap"]["filled"] == 1 and d["fair_cap"]["average_price"] == Decimal(".60")
    assert d["available"]["filled"] == 1
    fee = Decimal(".095") * Decimal(".60") * Decimal(".40")
    assert d["fair_cap"]["pnl_per_contract_total"] == round(Decimal(".40") - fee, 4)
    b = result["models"]["B"]
    assert b["dry_run"]["signals"] == 1  # 80% fair vs 55c ask clears the 2c edge for B too
    assert set(result["brier"]) == {"D", "B", "market_mid"}
    assert result["brier"]["D"]["score"] == Decimal(".01")


def test_v2_paper_worker_buys_on_fresh_reference_without_a_move_and_holds_to_settlement(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from tests.test_oil_d_execution_account import scenario

    now, paid, store, create_runner, quote, _ = scenario(tmp_path)
    runner = create_runner()
    runner.policy = SCALP_V2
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
