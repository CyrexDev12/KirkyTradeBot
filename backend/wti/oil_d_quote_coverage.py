"""Measure timely books for Oil D paper entries and optionally replay passive tape checks."""

from bisect import bisect_right
from collections import Counter
from contextlib import closing
import argparse
import json
from math import ceil, isfinite
from pathlib import Path
import sqlite3
import time

from .commodity import WTI
from .live_books import usable
from .live_timing import as_decimal, distribution, number, readonly
from .oil_d_paper_store import paper_path
from .oil_d_scalp import SCALP_MIN_SECONDS_LEFT
from .oil_d_scalp_data import scalp_data_path
from .shadow import decode_window
from .tape import tape_path


PROBE_INTERVAL = 5
PROBE_WAIT_SECONDS = (1, 2, 3, 5)
SOURCES = {"stream": "stream", "rest": "rest", "direct_rest": "rest", "recorded_rest": "rest"}
LOOKUP_TIMINGS = ("contract_seconds", "oil_15s_seconds", "parallel_seconds")
LIMIT_TIMINGS = ("signal_to_book_seconds", "signal_to_selection_seconds",
                 "ready_to_book_seconds", "ready_to_selection_seconds")


def coverage_path(directory: Path) -> Path:
    return directory / "replay" / "oil-d-quote-coverage.sqlite3"


class QuoteCoverage:
    """Store one terminal book-search result per entry-ready paper signal."""

    def __init__(self, directory):
        self.path = coverage_path(Path(directory))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS quote_attempts (
                    slug TEXT NOT NULL, signal_at REAL NOT NULL, ready_at REAL NOT NULL,
                    deadline REAL NOT NULL, completed_at REAL NOT NULL, outcome TEXT NOT NULL,
                    source TEXT, receipt_at REAL, exchange_at REAL, request_at REAL,
                    rest_attempted INTEGER NOT NULL, rest_result TEXT,
                    PRIMARY KEY(slug, signal_at)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS quote_attempts_completed ON quote_attempts(completed_at);
                CREATE TABLE IF NOT EXISTS entry_lookup_checks (
                    slug TEXT NOT NULL, signal_at REAL NOT NULL, check_number INTEGER NOT NULL,
                    checked_at REAL NOT NULL, contract_seconds REAL NOT NULL,
                    oil_15s_seconds REAL NOT NULL, parallel_seconds REAL NOT NULL,
                    PRIMARY KEY(slug, signal_at, check_number)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS entry_lookup_checks_at ON entry_lookup_checks(checked_at);
                CREATE TABLE IF NOT EXISTS quote_limit_checks (
                    slug TEXT NOT NULL, signal_at REAL NOT NULL, entry_limit TEXT NOT NULL,
                    source TEXT, receipt_at REAL, exchange_at REAL, request_at REAL, observed_at REAL,
                    PRIMARY KEY(slug, signal_at)
                ) WITHOUT ROWID;
            """)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=.25)

    def record(self, slug, signal_at, ready_at, deadline, *, completed_at, outcome, source=None, book=None,
               rest_result=None, rest_attempted=None, lookup_checks=(), entry_limit=None, limit_confirmation=None):
        """Save a finished search and its lookup timings once."""
        if (not isinstance(slug, str) or not slug or not isinstance(outcome, str) or not outcome
                or not all(map(isfinite, (signal_at, ready_at, deadline, completed_at)))
                or not signal_at <= ready_at < deadline or completed_at < signal_at):
            raise ValueError("Invalid Oil D quote coverage evidence")
        if completed_at < ready_at:
            return False
        if source is not None and source not in SOURCES:
            raise ValueError("Unrecognized Oil D quote source")
        if outcome == "fresh" and (source is None or book is None or completed_at >= deadline
                                   or not usable(book, completed_at, ready_at)):
            raise ValueError("A fresh Oil D result requires a timely, verified book")
        limit = as_decimal(entry_limit)
        if entry_limit is not None and (limit is None or not 0 < limit < 1):
            raise ValueError("Invalid Oil D entry limit evidence")
        if limit_confirmation is None:
            limit_stamps = (None, None, None, None, None)
        else:
            limit_source, limit_book, observed_at = limit_confirmation
            if (limit is None or limit_source not in SOURCES or limit_book is None or not isfinite(observed_at)
                    or not ready_at <= observed_at < deadline
                    or (SOURCES[limit_source] == "rest" and limit_book.requested_at is None)
                    or not usable(limit_book, observed_at, ready_at)):
                raise ValueError("An at-limit Oil D confirmation requires a timely, verified book and entry limit")
            # The worker verifies the best ask on the chosen side before reporting the confirmation.
            limit_stamps = (limit_source, limit_book.at, limit_book.exchange_at, limit_book.requested_at, observed_at)
        attempted = rest_result is not None if rest_attempted is None else bool(rest_attempted)
        stamps = (book.at, book.exchange_at, book.requested_at) if book is not None else (None, None, None)
        with closing(self._connect()) as db, db:
            added = db.execute("""INSERT OR IGNORE INTO quote_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                               (slug, signal_at, ready_at, deadline, completed_at, outcome, source,
                                *stamps, attempted, rest_result)).rowcount > 0
            if added and lookup_checks:
                db.executemany("INSERT INTO entry_lookup_checks VALUES (?,?,?,?,?,?,?)", (
                    (slug, signal_at, number, checked_at, *(timing[key] for key in LOOKUP_TIMINGS))
                    for number, (checked_at, timing) in enumerate(lookup_checks, start=1)
                ))
            if added and limit is not None:
                db.execute("INSERT INTO quote_limit_checks VALUES (?,?,?,?,?,?,?,?)",
                           (slug, signal_at, str(limit), *limit_stamps))
            return added


def _lookup_distributions(rows):
    return {key: distribution([row[index] for row in rows]) for index, key in enumerate(LOOKUP_TIMINGS)}


def _screening_lookups(directory, since, as_of):
    path = scalp_data_path(Path(directory))
    if not path.is_file():
        return []
    with readonly(path) as db:
        return db.execute("""
            SELECT json_extract(payload,'$.lookup_timing.contract_seconds'),
                   json_extract(payload,'$.lookup_timing.oil_15s_seconds'),
                   json_extract(payload,'$.lookup_timing.parallel_seconds')
            FROM decisions WHERE at BETWEEN ? AND ? AND json_type(payload,'$.lookup_timing')='object'
        """, (since, as_of)).fetchall()


def _paper_orders(directory, signals, as_of):
    path = paper_path(Path(directory))
    if not signals or not path.is_file():
        return 0, 0
    start = min(signal for _, signal in signals)
    orders = fills = 0
    with readonly(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='trades'").fetchone():
            return 0, 0
        rows = db.execute("""
            SELECT slug,signal_at,sent_at,json_extract(payload,'$.entry.arrival_at'),
                   json_extract(payload,'$.entry.filled_quantity')
            FROM trades WHERE sent_at BETWEEN ? AND ?
        """, (start, as_of))
        for slug, signal, sent, arrival_raw, quantity_raw in rows:
            if (slug, signal) not in signals:
                continue
            orders += 1
            arrival = number(arrival_raw)
            quantity = as_decimal(quantity_raw)
            if arrival is not None and sent <= arrival <= as_of and quantity is not None and quantity > 0:
                fills += 1
    return orders, fills


def _at_limit(directory, checks, as_of):
    sources = Counter()
    delays = {key: [] for key in LIMIT_TIMINGS}
    for _, signal, ready, source, receipt, observed in checks:
        if observed is None or observed > as_of:
            continue
        sources[SOURCES[source]] += 1
        delays["signal_to_book_seconds"].append(receipt - signal)
        delays["signal_to_selection_seconds"].append(observed - signal)
        delays["ready_to_book_seconds"].append(receipt - ready)
        delays["ready_to_selection_seconds"].append(observed - ready)
    orders, fills = _paper_orders(directory, {(slug, signal) for slug, signal, *_ in checks}, as_of)
    tracked, fresh = len(checks), sum(sources.values())
    return {"tracked_signals": tracked, "fresh_at_or_below_limit": fresh,
            "coverage": fresh / tracked if tracked else None, "sources": dict(sources),
            **{key: distribution(values) for key, values in delays.items()},
            "orders_sent": orders, "paper_fills": fills, "fill_rate_per_order": fills / orders if orders else None,
            "fill_rate_per_signal": fills / tracked if tracked else None}


def report(directory, since, as_of):
    path = coverage_path(Path(directory))
    outcomes, sources, rest_results = Counter(), Counter(), Counter()
    arrival_delays, selection_delays = [], []
    entry_lookups = []
    limit_checks = []
    attempts = 0
    if path.is_file():
        with readonly(path) as db:
            rows = db.execute("""SELECT ready_at,completed_at,outcome,source,receipt_at,rest_attempted,rest_result
                                 FROM quote_attempts WHERE completed_at BETWEEN ? AND ?""", (since, as_of))
            for ready, completed, outcome, source, receipt, attempted, result in rows:
                outcomes[outcome] += 1
                attempts += attempted
                if result:
                    rest_results[result] += 1
                if outcome == "fresh":
                    sources[SOURCES[source]] += 1
                    arrival_delays.append(receipt - ready)
                    selection_delays.append(completed - ready)
            if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='entry_lookup_checks'").fetchone():
                entry_lookups = db.execute("""
                    SELECT contract_seconds,oil_15s_seconds,parallel_seconds
                    FROM entry_lookup_checks WHERE checked_at BETWEEN ? AND ?
                """, (since, as_of)).fetchall()
            if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='quote_limit_checks'").fetchone():
                limit_checks = db.execute("""
                    SELECT limits.slug,limits.signal_at,attempt.ready_at,limits.source,limits.receipt_at,limits.observed_at
                    FROM quote_attempts AS attempt JOIN quote_limit_checks AS limits USING(slug,signal_at)
                    WHERE attempt.completed_at BETWEEN ? AND ?
                """, (since, as_of)).fetchall()
    total, fresh = sum(outcomes.values()), outcomes["fresh"]
    return {"since": since, "as_of": as_of, "entry_ready": total, "fresh_in_time": fresh,
            "coverage": fresh / total if total else None, "sources": dict(sources), "outcomes": dict(outcomes),
            "ready_to_book_seconds": distribution(arrival_delays),
            "ready_to_selection_seconds": distribution(selection_delays),
            "rest_attempts": attempts, "rest_results": dict(rest_results),
            "at_limit": _at_limit(directory, limit_checks, as_of),
            "lookup_timing": {"screening": _lookup_distributions(_screening_lookups(directory, since, as_of)),
                              "entry_rechecks": _lookup_distributions(entry_lookups)}}


def _probe_window(db, window, start, end):
    from .replay_capture import StreamBookSource

    now = window.start
    stream = StreamBookSource(clock=lambda: now)
    generation = stream.begin(window)
    stream.set_connected(generation, True)
    checks = iter(range(start, end, PROBE_INTERVAL))
    check = next(checks, None)
    fresh, misses, updates = 0, [], []
    for at, kind, raw in db.execute("""SELECT at,kind,payload FROM tape
                                       WHERE slug=? AND source='stream' AND at>=? AND at<? AND at<=?
                                       ORDER BY at,id""",
                                    (window.slug, window.start, window.end, end + max(PROBE_WAIT_SECONDS))):
        while check is not None and check < at:
            now = check
            book, _ = stream.snapshot(window.slug)
            if book is not None and usable(book, check):
                fresh += 1
            else:
                misses.append(check)
            check = next(checks, None)
        now = at
        stream.observe(generation, (window.slug, at, "stream", kind, json.loads(raw)))
        if kind == "book":
            book, _ = stream.snapshot(window.slug)
            if book is not None and book.at == at and usable(book, at):
                updates.append(at)
    while check is not None:
        now = check
        book, _ = stream.snapshot(window.slug)
        if book is not None and usable(book, check):
            fresh += 1
        else:
            misses.append(check)
        check = next(checks, None)
    waits = []
    for check in misses:
        index = bisect_right(updates, check)
        if index < len(updates):
            waits.append(updates[index] - check)
    return fresh, len(misses), waits


def passive_tape(directory, since, as_of):
    """Replay five-second, clock-eligible probes across the captured WebSocket tape."""
    path = tape_path(Path(directory))
    markets = fresh = misses = 0
    arrivals = Counter()
    if path.is_file():
        settings = WTI.settings()
        close_buffer = max(settings.entry_before_end_seconds, SCALP_MIN_SECONDS_LEFT)
        with readonly(path) as db:
            db.execute("BEGIN")
            for row in db.execute("""SELECT slug,start,end,window FROM markets
                                     WHERE start BETWEEN ? AND ? AND end>?""", (since - 900, as_of, since)):
                window = decode_window(row)
                if window is None:
                    continue
                start = ceil(max(since, window.start + settings.entry_after_seconds) / PROBE_INTERVAL) * PROBE_INTERVAL
                end = min(ceil(as_of - max(PROBE_WAIT_SECONDS)), ceil(window.end - close_buffer))
                if start >= end:
                    continue
                markets += 1
                now_fresh, now_missing, waits = _probe_window(db, window, start, end)
                fresh += now_fresh
                misses += now_missing
                for seconds in PROBE_WAIT_SECONDS:
                    arrivals[seconds] += sum(wait <= seconds for wait in waits)
    return {"markets": markets, "probes": fresh + misses, "fresh_at_check": fresh,
            "stream_usable_by_seconds": {str(seconds): fresh + arrivals[seconds] for seconds in PROBE_WAIT_SECONDS},
            "measurement": "Passive WebSocket tape replay at five-second intervals, including existing fresh books. "
                           "No signal, execution, or direct REST coverage is inferred."}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=float, default=1, help="lookback hours (default 1)")
    parser.add_argument("--directory", type=Path, default=WTI.directory(), help="override the WTI data directory")
    parser.add_argument("--probe", action="store_true", help="also replay passive tape checks, without sending requests")
    parser.add_argument("--json", action="store_true", help="print machine-readable metrics")
    args = parser.parse_args(argv)
    if not isfinite(args.hours) or args.hours <= 0:
        parser.error("--hours must be positive and finite")
    now = time.time()
    since = now - 3600 * args.hours
    results = report(args.directory, since, now)
    if args.probe:
        results["passive_tape"] = passive_tape(args.directory, since, now)
    if args.json:
        print(json.dumps(results, indent=2))
        return
    total, fresh = results["entry_ready"], results["fresh_in_time"]
    coverage = f"{results['coverage']:.1%}" if total else "no entry-ready signals"
    print(f"Oil D paper book coverage | {args.hours:g}h | {fresh}/{total} fresh in time ({coverage})")
    print(f"Sources {results['sources']} | outcomes {results['outcomes']}")
    print(f"Ready-to-book seconds {results['ready_to_book_seconds']}")
    print(f"REST attempts {results['rest_attempts']} | results {results['rest_results']}")
    at_limit = results["at_limit"]
    tracked = at_limit["tracked_signals"]
    limit_coverage = f"{at_limit['coverage']:.1%}" if tracked else "no tracked signals"
    print(f"Fresh at or below original limit | {at_limit['fresh_at_or_below_limit']}/{tracked} ({limit_coverage}) | "
          f"sources {at_limit['sources']}")
    if tracked:
        for key, label in zip(LIMIT_TIMINGS, ("Signal to book", "Signal to selection", "Ready to book",
                                               "Ready to selection")):
            stats = at_limit[key]
            if stats["samples"]:
                print(f"  {label} seconds | median {stats['median']:g} | p95 {stats['p95']:g}")
        fills, sent = at_limit["paper_fills"], at_limit["orders_sent"]
        fill_per_order = f"{at_limit['fill_rate_per_order']:.1%}" if sent else "no orders sent"
        print(f"Paper fills | {fills}/{sent} sent ({fill_per_order}) | "
              f"{fills}/{tracked} tracked signals ({at_limit['fill_rate_per_signal']:.1%})")
    for phase, label in (("screening", "Sampled screening"), ("entry_rechecks", "Entry rechecks")):
        timing = results["lookup_timing"][phase]
        print(f"{label} | {timing['parallel_seconds']['samples']} timed checks")
        for key, name in zip(LOOKUP_TIMINGS, ("Contract and model inputs", "WTI 15-second reference", "Parallel total")):
            stats = timing[key]
            if stats["samples"]:
                print(f"  {name} | median {stats['median'] * 1000:.1f} ms | p95 {stats['p95'] * 1000:.1f} ms")
    if args.probe:
        tape = results["passive_tape"]
        print(f"Passive tape | {tape['markets']} markets | {tape['fresh_at_check']}/{tape['probes']} fresh at check")
        print(f"Stream usable by seconds {tape['stream_usable_by_seconds']}")
        print(tape["measurement"])


if __name__ == "__main__":
    main()
