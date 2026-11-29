from contextlib import closing
from dataclasses import asdict
from decimal import Decimal
import json
import sqlite3

import pytest

from backend.updown.strategy import Book, Window
from backend.wti.oil_d_paper_store import PaperAccount, paper_path
from backend.wti.oil_d_quote_coverage import QuoteCoverage, passive_tape, report
from backend.wti.oil_d_scalp_data import ScalpData
from backend.wti.tape import Tape, tape_path


def test_paper_coverage_keeps_one_terminal_result_per_entry_ready_signal(tmp_path):
    coverage = QuoteCoverage(tmp_path)
    stream = Book((), (), 102.25, 102.10)
    rest = Book((), (), 103.2, 103.1, requested_at=102.1)
    assert coverage.record("oil", 100, 102, 106, completed_at=102.5, outcome="fresh", source="stream", book=stream)
    assert not coverage.record("oil", 100, 102, 106, completed_at=106, outcome="book_deadline")
    assert coverage.record("gas", 100, 102, 106, completed_at=103.25, outcome="fresh", source="direct_rest",
                           book=rest, rest_result="usable")
    assert coverage.record("oil", 110, 112, 116, completed_at=116, outcome="book_deadline", rest_result="rate_limited")
    assert not coverage.record("oil", 120, 122, 126, completed_at=121, outcome="market_not_open")
    assert coverage.record("oil", 130, 132, 136, completed_at=136, outcome="book_deadline",
                           rest_result="direct_cooldown", rest_attempted=False)

    stats = report(tmp_path, 90, 140)
    assert stats["entry_ready"] == 4 and stats["fresh_in_time"] == 2 and stats["coverage"] == .5
    assert stats["sources"] == {"stream": 1, "rest": 1}
    assert stats["outcomes"] == {"fresh": 2, "book_deadline": 2}
    assert stats["rest_attempts"] == 2
    assert stats["rest_results"] == {"usable": 1, "rate_limited": 1, "direct_cooldown": 1}
    assert stats["ready_to_book_seconds"] == {"samples": 2, "median": .725, "p95": 1.2}
    assert stats["ready_to_selection_seconds"] == {"samples": 2, "median": .875, "p95": 1.25}
    assert report(tmp_path, 106, 120)["entry_ready"] == 1


def test_coverage_rejects_late_or_stale_books(tmp_path):
    coverage = QuoteCoverage(tmp_path)
    with pytest.raises(ValueError, match="timely, verified"):
        coverage.record("oil", 100, 102, 106, completed_at=106, outcome="fresh", source="stream",
                        book=Book((), (), 105.9, 105.8))
    with pytest.raises(ValueError, match="timely, verified"):
        coverage.record("oil", 100, 102, 106, completed_at=105.5, outcome="fresh", source="rest",
                        book=Book((), (), 102, 102, requested_at=101.5))
    assert report(tmp_path, 90, 200)["coverage"] is None


def test_coverage_reports_screening_and_every_finished_entry_recheck(tmp_path):
    coverage = QuoteCoverage(tmp_path)
    screening = {"contract_seconds": .03, "oil_15s_seconds": .04, "parallel_seconds": .05}
    first = {"contract_seconds": .08, "oil_15s_seconds": .04, "parallel_seconds": .09}
    retry = {"contract_seconds": .10, "oil_15s_seconds": .06, "parallel_seconds": .11}
    data = ScalpData(tmp_path)
    data.record_decision(101, None, None, None, None, "outside_entry_window", lookup_timing=screening)

    def record(checks):
        return coverage.record("oil", 100, 102, 106, completed_at=102.5, outcome="fresh", source="stream",
                               book=Book((), (), 102.25, 102.1), lookup_checks=checks)

    assert record([(102.7, first), (103.3, retry)])
    assert not record([(103.5, screening)])
    timing = report(tmp_path, 90, 110)["lookup_timing"]
    assert timing["screening"]["parallel_seconds"] == {"samples": 1, "median": .05, "p95": .05}
    assert timing["entry_rechecks"] == {
        "contract_seconds": {"samples": 2, "median": .09, "p95": .10},
        "oil_15s_seconds": {"samples": 2, "median": .05, "p95": .06},
        "parallel_seconds": {"samples": 2, "median": .10, "p95": .11},
    }


def test_coverage_report_reads_quote_db_without_new_tables(tmp_path):
    coverage = QuoteCoverage(tmp_path)
    assert coverage.record("oil", 100, 102, 106, completed_at=106, outcome="book_deadline")
    with closing(sqlite3.connect(coverage.path)) as db, db:
        db.execute("DROP TABLE entry_lookup_checks")
        db.execute("DROP TABLE quote_limit_checks")

    stats = report(tmp_path, 90, 110)
    assert stats["entry_ready"] == 1
    assert stats["at_limit"]["tracked_signals"] == 0 and stats["at_limit"]["coverage"] is None
    for phase in ("screening", "entry_rechecks"):
        assert stats["lookup_timing"][phase]["parallel_seconds"] == {"samples": 0, "median": None, "p95": None}


def test_at_limit_report_tracks_original_caps_and_censors_paper_outcomes_as_of(tmp_path):
    coverage = QuoteCoverage(tmp_path)
    book = Book((), (), 102.25, 102.1)
    backup = Book((), (), 103.2, 103.1, requested_at=102.1)
    assert coverage.record("backup", 100, 102, 106, completed_at=102.5, outcome="fresh", source="stream",
                           book=book, entry_limit=Decimal(".51"),
                           limit_confirmation=("direct_rest", backup, 103.25))
    assert not coverage.record("backup", 100, 102, 106, completed_at=106, outcome="book_deadline",
                               entry_limit=Decimal(".52"))
    assert coverage.record("stream", 101, 102, 106, completed_at=102.5, outcome="fresh", source="stream",
                           book=book, entry_limit=Decimal(".50"), limit_confirmation=("stream", book, 102.5))
    assert coverage.record("miss", 101, 102, 106, completed_at=106, outcome="book_deadline",
                           entry_limit=Decimal(".49"))
    assert coverage.record("working", 101, 102, 106, completed_at=102.5, outcome="fresh", source="stream",
                           book=book, entry_limit=Decimal(".51"), limit_confirmation=("stream", book, 102.5))
    assert coverage.record("legacy", 101, 102, 106, completed_at=102.5, outcome="fresh", source="stream", book=book)

    path = paper_path(tmp_path)
    PaperAccount(path, 90)
    with closing(sqlite3.connect(path)) as db, db:
        for start, (slug, signal, sent, entry) in enumerate((
            ("backup", 100, 103.4, {"arrival_at": 103.55, "filled_quantity": "0.75"}),
            ("stream", 101, 102.6, {"arrival_at": 102.7, "filled_quantity": "0"}),
            ("miss", 100, 103.4, {"arrival_at": 103.55, "filled_quantity": "1"}),
            ("working", 101, 102.6, {}),
            ("legacy", 101, 102.6, {"arrival_at": 102.7, "filled_quantity": "1"}),
        )):
            db.execute("""INSERT INTO trades (slug,window_start,window_end,signal_at,sent_at,updated_at,state,payload)
                          VALUES (?,?,?,?,?,?,?,?)""",
                       (slug, start, 200, signal, sent, 106, "closed", json.dumps({"entry": entry})))

    with closing(sqlite3.connect(coverage.path)) as db:
        assert db.execute("""SELECT entry_limit,source,receipt_at,exchange_at,request_at,observed_at
                             FROM quote_limit_checks WHERE slug='backup'""").fetchone() == (
            "0.51", "direct_rest", 103.2, 103.1, 102.1, 103.25
        )

    before_confirmation = report(tmp_path, 90, 103.2)["at_limit"]
    assert before_confirmation["tracked_signals"] == 3 and before_confirmation["fresh_at_or_below_limit"] == 2
    assert before_confirmation["orders_sent"] == 2 and before_confirmation["paper_fills"] == 0
    before_send = report(tmp_path, 90, 103.3)["at_limit"]
    assert before_send["fresh_at_or_below_limit"] == 3 and before_send["orders_sent"] == 2
    before_arrival = report(tmp_path, 90, 103.45)["at_limit"]
    assert before_arrival["orders_sent"] == 3 and before_arrival["paper_fills"] == 0

    stats = report(tmp_path, 90, 110)["at_limit"]
    assert stats == {
        "tracked_signals": 4, "fresh_at_or_below_limit": 3, "coverage": .75, "sources": {"rest": 1, "stream": 2},
        "signal_to_book_seconds": {"samples": 3, "median": 1.25, "p95": 3.2},
        "signal_to_selection_seconds": {"samples": 3, "median": 1.5, "p95": 3.25},
        "ready_to_book_seconds": {"samples": 3, "median": .25, "p95": 1.2},
        "ready_to_selection_seconds": {"samples": 3, "median": .5, "p95": 1.25},
        "orders_sent": 3, "paper_fills": 1, "fill_rate_per_order": 1 / 3, "fill_rate_per_signal": .25,
    }


@pytest.mark.parametrize("confirmation", [
    ("stream", Book((), (), 101.9, 101.8), 102.5),
    ("direct_rest", Book((), (), 102.25, 102.1), 102.5),
    ("stream", Book((), (), 105.9, 105.8), 106),
])
def test_at_limit_coverage_requires_fresh_post_ready_book(tmp_path, confirmation):
    coverage = QuoteCoverage(tmp_path)
    with pytest.raises(ValueError, match="at-limit Oil D confirmation"):
        coverage.record("oil", 100, 102, 106, completed_at=106, outcome="book_deadline",
                        entry_limit=Decimal(".50"), limit_confirmation=confirmation)
    assert report(tmp_path, 90, 110)["entry_ready"] == 0


def test_passive_tape_counts_waits_separately_and_ignores_repeat_frames(tmp_path):
    tape = Tape(tape_path(tmp_path))
    window = Window("wti", "oil", 900, 1800, 80, "MARKET_STATUS_OPEN", .095)
    tape.record_window(window)
    for received, venue_at, sequence in ((959.5, 959.4, 1), (964.8, 959.4, 1), (967.5, 967.4, 2)):
        book = Book(((.48, 10),), ((.49, 12),), received, venue_at, sequence=sequence)
        tape.append(window.slug, received, "stream", "book", asdict(book))
    stats = passive_tape(tmp_path, 960, 976)
    assert stats["markets"] == 1 and stats["probes"] == 3 and stats["fresh_at_check"] == 2
    assert stats["stream_usable_by_seconds"] == {"1": 2, "2": 2, "3": 3, "5": 3}
    assert report(tmp_path, 960, 976)["entry_ready"] == 0
