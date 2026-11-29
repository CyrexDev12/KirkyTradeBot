from dataclasses import replace
from decimal import Decimal

from backend.updown.strategy import Book, Window
from backend.wti.oil_d_scalp import SCALP_DEPTH_SHARE, ScalpExits, scalp_entry
from backend.wti.oil_d_shadow_strategy import ShadowIntent
from backend.wti.paper_execution import PaperExecution


WINDOW = Window("wti", "wti-15m-test", 900, 1800, 80, "MARKET_STATUS_OPEN", .095,
                rule="point", minimum_quantity="0.01", price_tick="0.01")


def book(at, bid, ask=None, *, size=10, exchange_at=None):
    stamp = at if exchange_at is None else exchange_at
    return Book(((bid, size),), ((ask if ask is not None else round(bid + .01, 2), size),), at, stamp)


def intent():
    return ShadowIntent(WINDOW.slug, "UP", 1000, 1002, 1008, Decimal(".55"), Decimal("4.00"),
                        Decimal("2.00"), .90, Decimal(".095"), Decimal(".02"), 1000, 1000, None, ())


def exits(*, execution=None, state=None, window_end=1800):
    execution = execution or PaperExecution(depth_share=SCALP_DEPTH_SHARE)
    return ScalpExits(execution, side="UP", quantity="1.00", entry_price=".45", entry_cost=".47",
                      entry_at=1000, window_end=window_end, quantity_step=".01", price_tick=".01",
                      fee_coefficient=".095", state=state)


def test_scalp_entry_picks_one_contract_and_filters_cheap_or_illiquid_quotes():
    result = scalp_entry(WINDOW, intent(), book(1000, .44), now=1000, reference_move=.02)
    assert result.intent.quantity == Decimal("1.00")
    assert result.intent.limit == Decimal(".45")
    assert result.intent.budget == Decimal(".50")
    cases = [
        (1000, book(1000, .30), .03, "scalp_price_below_floor"),
        (1000, book(1000, .44, size=3), .03, "scalp_insufficient_entry_depth"),
        (1000, book(1000, .41, .45), .03, "scalp_spread_too_wide"),
        (1000, book(1000, .43, .45), .03, "scalp_round_trip_already_at_stop"),
        (1000, book(1000, .44, exchange_at=994), .03, "scalp_stale_book"),
        (1000, book(1000, .44), -.03, "scalp_reference_move_against_side"),
        (1000, book(1000, .44), None, "scalp_reference_move_missing"),
        (1730, book(1730, .44), .03, "scalp_too_late"),
    ]
    for at, quote, move, reason in cases:
        check = scalp_entry(WINDOW, intent(), quote, now=at, reference_move=move)
        assert check.intent is None
        assert check.reason == reason

    down = replace(intent(), side="DOWN")
    result = scalp_entry(WINDOW, down, book(1000, .55, .56), now=1000, reference_move=-.02)
    assert result.intent.limit == Decimal(".45")
    high = replace(intent(), limit=Decimal(".99"))
    result = scalp_entry(WINDOW, high, book(1000, .96, .97), now=1000, reference_move=.02)
    assert result.reason == "scalp_target_unreachable"


def test_scalp_target_uses_actual_cost_and_requires_depth_at_arrival():
    position = exits()
    assert not position.advance(1005, book(1005, .51))
    submitted, = position.advance(1010, book(1010, .52))
    assert submitted.kind == "target_submitted"
    assert submitted.limit == Decimal(".52")
    missed, = position.advance(1010.25, book(1010.25, .51))
    assert missed.kind == "target_ioc"
    assert missed.match.outcome == "no_fill"
    assert position.remaining == 1

    retry, = position.advance(1013, book(1013, .54))
    assert retry.kind == "target_submitted"
    fill, = position.advance(1013.25, book(1013.25, .53))
    assert fill.kind == "target_ioc"
    assert fill.match.filled_quantity == 1
    assert position.gross - position.fees - position.entry_cost == Decimal(".04")
    assert position.remaining == 0


def test_scalp_restores_a_stop_order_and_settles_only_the_remainder():
    position = exits(window_end=1100)
    trigger, submitted = position.advance(1010, book(1010, .37, size=2))
    assert trigger.kind == "stop_triggered"
    assert submitted.kind == "stop_submitted"
    assert submitted.limit == Decimal(".35")

    restored = exits(execution=PaperExecution(depth_share=SCALP_DEPTH_SHARE, state=position.execution.dump()),
                     state=position.dump(), window_end=1100)
    fill, = restored.advance(1010.25, book(1010.25, .36, size=2))
    assert fill.kind == "stop_ioc"
    assert fill.match.outcome == "partial"
    assert fill.match.filled_quantity == Decimal(".50")
    assert restored.remaining == Decimal(".50")
    assert not restored.advance(1100, None)
    settle, = restored.advance(1105, None, official_yes_payout="1")
    assert settle.kind == "settled"
    assert settle.proceeds == Decimal(".50")
    assert restored.remaining == 0


def test_scalp_timeout_survives_missing_quote_and_resumes_ioc():
    position = exits()
    timed_out, = position.advance(1060, None)
    assert timed_out.kind == "timeout_triggered"
    assert position.coverage_reason == "extended_quote_gap"
    submitted, = position.advance(1061, book(1061, .45))
    assert submitted.kind == "timeout_submitted"
    fill, = position.advance(1061.25, book(1061.25, .45))
    assert fill.kind == "timeout_ioc"
    assert fill.match.filled_quantity == 1
    assert position.remaining == 0
