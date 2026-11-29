from contextlib import closing
from dataclasses import asdict
from decimal import Decimal
import json
import sqlite3

from backend.updown.feed import Settlement
from backend.updown.strategy import Book, Window
from backend.wti.oil_d_paper_store import PaperAccount, paper_path
from backend.wti.oil_d_scalp_data import ScalpData
from backend.wti.oil_d_scalp_report import report
from backend.wti.tape import Tape, tape_path


WINDOW = Window("wti", "fixture-window", 900, 1800, 80, "MARKET_STATUS_OPEN", .095, rule="point",
                price_tick=".01", minimum_quantity=".01")


def _trade(db, *, slug=WINDOW.slug, entry_at=1000, state="closed", seconds_open=12):
    sent_at = entry_at - .15
    closed_at = entry_at + seconds_open if state == "closed" else entry_at
    filled = state == "closed"
    payload = {
        "strategy": "scalp-v1", "side": "UP", "price_tick": ".01", "minimum_quantity": ".01",
        "fee_coefficient": ".095", "entry": {
            "outcome": "filled" if filled else "no_fill", "arrival_at": entry_at, "average_price": ".49",
            "filled_quantity": "1" if filled else "0", "gross": ".49", "fee": ".02",
        },
    }
    if filled:
        payload.update(net_pnl=".03", exit_state={"fees": ".02"}, exit_events=[
            {"kind": "target_ioc", "quantity": "1", "match": {"filled_quantity": "1"}},
            {"kind": "stop_ioc", "quantity": "0", "match": {"filled_quantity": "0"}},
        ])
    start = int(entry_at // 900) * 900
    db.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?)",
               (slug, start, start + 900, sent_at, sent_at, closed_at, closed_at, state, json.dumps(payload)))


def _book(tape, at, bid, size):
    book = Book(((bid, size),), ((bid + .01, 15),), at, at)
    tape.append(WINDOW.slug, at, "stream", "book", asdict(book))


def test_reports_decisions_and_marks_the_full_fill_with_no_lookahead(tmp_path):
    PaperAccount(paper_path(tmp_path), 900)
    with closing(sqlite3.connect(paper_path(tmp_path))) as db, db:
        _trade(db)
        _trade(db, slug="earlier-unfilled", entry_at=880, state="no_fill")
    telemetry = ScalpData(tmp_path)
    telemetry.record_decision(997, WINDOW, None, None, None, "scalp_candidate", state="flat")
    telemetry.record_decision(998, WINDOW, None, None, None, "scalp_candidate", state="flat")
    telemetry.record_decision(1005, WINDOW, None, None, None, "scalp_candidate", state="position_active")
    tape = Tape(tape_path(tmp_path))
    tape.record_window(WINDOW)
    _book(tape, 1004.9, .55, 8)
    _book(tape, 1005.3, .70, 8)
    _book(tape, 1014.9, .60, 2)
    _book(tape, 1060.15, .75, 8)
    summary = report(tmp_path, 800, 1080)
    assert summary["attempted_windows"] == 1
    assert summary["filled_windows"] == 1
    assert summary["decisions"]["samples"] == 3
    assert summary["decisions"]["eligible_windows"] == 1
    assert summary["exit_types"] == {"target_ioc": 1}
    assert summary["net"] == Decimal(".03")
    assert summary["fees"] == Decimal(".04")
    assert summary["realized_net_per_eligible_window"] == Decimal(".03")
    assert summary["markouts"][5] == {"net": Decimal(".02"), "positive": 1, "outcomes": {"filled": 1}}
    assert summary["markouts"][15]["outcomes"] == {"partial": 1}
    assert summary["markouts"][30]["outcomes"] == {"book_unavailable": 1}
    assert summary["markouts"][60]["net"] == Decimal(".22")
    assert summary["markouts"][90]["outcomes"] == {"pending": 1}
    assert summary["legacy_exclusions"] == {"window_still_open": 1}


def test_uses_recorded_official_payout_for_covered_legacy_comparison(tmp_path):
    PaperAccount(paper_path(tmp_path), 900)
    with closing(sqlite3.connect(paper_path(tmp_path))) as db, db:
        _trade(db, entry_at=1770)
    tape = Tape(tape_path(tmp_path))
    tape.record_window(WINDOW)
    for at in range(1770, 1796):
        _book(tape, at, .48, 20)
    tape.record_settlement(Settlement(WINDOW.slug, 1, None, None), 1820)

    summary = report(tmp_path, 900, 1805)
    assert summary["legacy_exclusions"] == {"official_settlement_unavailable": 1}
    summary = report(tmp_path, 900, 1821)
    assert summary["legacy_matched_trades"] == 1
    assert summary["actual_matched_net"] == Decimal(".03")
    assert summary["legacy_matched_net"] == Decimal(".49")
    assert summary["markouts"][30]["outcomes"] == {"after_cutoff": 1}
