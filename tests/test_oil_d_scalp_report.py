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


def _trade(db, *, slug=WINDOW.slug, entry_at=1000, state="closed", seconds_open=12, strategy="scalp-v1",
           signal_at=None, reference_cutoff=None, send_age=None):
    sent_at = entry_at - .15
    closed_at = entry_at + seconds_open if state == "closed" else entry_at
    filled = state == "closed"
    payload = {
        "strategy": strategy, "side": "UP", "price_tick": ".01", "minimum_quantity": ".01",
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
    if reference_cutoff is not None:
        payload["scalp_config"] = {"max_reference_age": reference_cutoff}
    if send_age is not None:
        payload["wti_reference_age_seconds_at_send"] = send_age
    start = int(entry_at // 900) * 900
    db.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?)",
               (slug, start, start + 900, sent_at if signal_at is None else signal_at, sent_at,
                closed_at, closed_at, state, json.dumps(payload)))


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
    assert summary["decisions"]["screening_rest"]["fresh_rate"] is None
    assert summary["decisions"]["screening_recorded"]["fresh_rate"] is None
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


def test_screening_rest_separates_fresh_responses_from_selected_books(tmp_path):
    telemetry = ScalpData(tmp_path)
    probes = [
        ("usable", True, .1, "rest"),
        ("usable", True, .2, "stream"),
        ("exchange_stale", True, .6, None),
        ("market_not_open", False, .01, None),
    ]
    with closing(sqlite3.connect(telemetry.path)) as db, db:
        for at, (result, attempted, seconds, source) in enumerate(probes, start=1000):
            payload = {"book": {"source": source}, "account_state": "flat",
                       "screening_rest": {"result": result, "attempted": attempted, "seconds": seconds}}
            db.execute("INSERT INTO decisions(at,slug,strategy_version,reason,payload) VALUES(?,?,?,?,?)",
                       (at, WINDOW.slug, telemetry.version, "scalp_candidate", json.dumps(payload)))
    rest = report(tmp_path, 900, 1080)["decisions"]["screening_rest"]
    assert rest == {
        "probes": 4, "attempts": 3, "fresh": 2, "used": 1, "fresh_rate": 2 / 3,
        "results": {"usable": 2, "exchange_stale": 1, "market_not_open": 1},
        "seconds": {"samples": 3, "median": .2, "p95": .6},
    }


def test_recorded_screening_counts_selected_books_and_distinct_eligible_windows(tmp_path):
    telemetry = ScalpData(tmp_path)
    probes = [
        ("usable", "recorded_rest", "scalp_candidate"),
        ("usable", "recorded_rest", "scalp_candidate"),
        ("usable", "stream", "scalp_candidate"),
        ("usable", "recorded_rest", "scalp_ask_above_limit"),
        ("reference_stale", None, "scalp_reference_stale"),
        ("recorded_missing", None, "fresh_stream_unavailable"),
        (None, "stream", "scalp_candidate"),
    ]
    with closing(sqlite3.connect(telemetry.path)) as db, db:
        for at, (result, source, reason) in enumerate(probes, start=1000):
            payload = {"book": {"source": source}, "account_state": "flat", "screening_recorded": result}
            db.execute("INSERT INTO decisions(at,slug,strategy_version,reason,payload) VALUES(?,?,?,?,?)",
                       (at, WINDOW.slug, telemetry.version, reason, json.dumps(payload)))
    decisions = report(tmp_path, 900, 1080)["decisions"]
    assert decisions["screening_rest"]["probes"] == 0
    assert decisions["screening_recorded"] == {
        "misses": 6, "fresh": 4, "used": 3, "eligible_windows": 1, "fresh_rate": 4 / 6,
        "results": {"usable": 4, "reference_stale": 1, "recorded_missing": 1},
    }


def test_wti_reference_comparison_uses_actual_cohorts_and_exact_signal_match(tmp_path):
    path = paper_path(tmp_path)
    PaperAccount(path, 900)
    telemetry = ScalpData(tmp_path, "scalp-v2")
    cases = (
        ("observed-three", 1000, 3, 2.0, 2.5, "closed"),
        ("screen-dependent", 1900, 4, 3.5, 2.5, "closed"),
        ("send-dependent", 2800, 4, 2.5, 3.7, "closed"),
        ("compatible", 3700, 4, 2.5, 2.7, "closed"),
        ("unknown-screen", 4600, 4, None, 2.7, "closed"),
        ("four-only-no-fill", 5500, 4, 3.7, 3.7, "no_fill"),
    )

    def screen(db, slug, at, cutoff, age, state="flat"):
        payload = {"config": {"max_reference_age": cutoff}, "account_state": state, "signal_at": at,
                   "model_inputs": {"index_at": at - .1},
                   "reference": None if age is None else {"index_at": at - age}}
        db.execute("INSERT INTO decisions(at,slug,strategy_version,reason,payload) VALUES(?,?,?,?,?)",
                   (at, slug, telemetry.version, "scalp_candidate", json.dumps(payload)))

    with closing(sqlite3.connect(telemetry.path)) as journal, journal:
        for slug, at, cutoff, age, _, _ in cases:
            screen(journal, slug, at, cutoff, age)
        # A retry clears the 3s screen for this window, but it did not produce the actual order.
        screen(journal, "screen-dependent", 1900.8, 4, 2.8)
        screen(journal, "blocked", 1900.9, 4, 2.5, state="position_active")
        screen(journal, "pre-baseline", 800, 3, 2.5)

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO paper_baseline VALUES(1,?,?)", (telemetry.version, "fixture-archive.sqlite3"))
        for slug, at, cutoff, _, send_age, state in cases:
            _trade(db, slug=slug, entry_at=at + 1, signal_at=at, state=state, strategy=telemetry.version,
                   reference_cutoff=cutoff, send_age=send_age)

    assert report(tmp_path, 700, 6000)["wti_reference_comparison"] == {
        "observed": {
            "3s": {"screened_checks": 1, "qualified_windows": 1, "sent": 1, "fills": 1},
            "4s": {"screened_checks": 7, "qualified_windows": 5, "sent": 5, "fills": 4},
        },
        "same_observation_4s": {
            "qualified_windows": 5, "three_second_screen_windows": 3,
            "incremental_screen_windows": 1, "unknown_screen_windows": 1,
            "actual_fills": {"three_second_compatible": 1, "four_second_dependent": 2, "unknown": 1},
        },
    }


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
