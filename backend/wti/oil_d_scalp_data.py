"""Append-only reference and decision evidence for the Oil D scalp paper run."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from ..updown.model import taker_fee
from .oil_d_shadow_inputs import valid_number


STRATEGY_VERSION = "scalp-v1"
MAX_REFERENCE_AGE = 10.0
MAX_HORIZON_GAP = 3.0
HISTORY_LOOKBACK = 120.0  # matches the desk's existing one-second feed request


@dataclass(frozen=True)
class ScalpReference:
    index_at: float
    index_price: float
    available_at: float
    change_5s: float | None
    change_15s: float | None
    change_30s: float | None


def scalp_data_path(directory: Path) -> Path:
    return directory / "replay" / "oil-d-scalp.sqlite3"


def _encode(value):
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    raise TypeError(f"Unsupported scalp decision field: {type(value).__name__}")


def _side_evidence(book, side, fair_up, theta):
    bids = book.side_bids(side)
    asks = book.side_asks(side)
    bid, bid_size = bids[0] if bids else (None, None)
    ask, ask_size = asks[0] if asks else (None, None)
    fair = None if fair_up is None else fair_up if side == "UP" else 1 - fair_up
    return {
        "bid": bid, "bid_size": bid_size, "ask": ask, "ask_size": ask_size,
        "spread": round(ask - bid, 6) if ask is not None and bid is not None else None,
        "fair": fair,
        "settlement_edge_after_entry_fee": (fair - ask - taker_fee(ask, theta)
                                             if fair is not None and ask is not None and theta is not None else None),
    }


class ScalpData:
    """Join research observations to the WTI tape without copying its books."""

    def __init__(self, directory, version=STRATEGY_VERSION):
        self.version = version
        self.path = scalp_data_path(Path(directory))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS reference_prices (
                    index_at REAL PRIMARY KEY, available_at REAL NOT NULL, index_price REAL NOT NULL
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY, at REAL NOT NULL, slug TEXT, strategy_version TEXT NOT NULL,
                    reason TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS decisions_at ON decisions(at);
                CREATE INDEX IF NOT EXISTS decisions_market_time ON decisions(slug, at);
            """)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=.25)

    def record_reference(self, samples, available_at):
        """Keep each index second with the time the desk first saw that value."""
        if not valid_number(available_at):
            raise ValueError("Expected a valid WTI reference availability time")
        rows = [(at, available_at, price) for at, price in samples
                if valid_number(at) and valid_number(price) and available_at - HISTORY_LOOKBACK <= at <= available_at]
        if rows:
            with closing(self._connect()) as db, db:
                db.executemany("INSERT OR IGNORE INTO reference_prices VALUES(?,?,?)", rows)

    @staticmethod
    def _as_of(db, at, lower, upper):
        return db.execute("""SELECT index_at,index_price,available_at FROM reference_prices
            WHERE index_at BETWEEN ? AND ? AND available_at<=? ORDER BY index_at DESC LIMIT 1""",
                          (lower, upper, at)).fetchone()

    def reference(self, at) -> ScalpReference | None:
        """Read the latest known WTI point and lagged moves without using backfills prematurely."""
        if not valid_number(at):
            return None
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            latest = self._as_of(db, at, at - MAX_REFERENCE_AGE, at)
            if latest is None:
                return None
            index_at, index_price, available_at = latest
            changes = []
            for horizon in (5, 15, 30):
                target_at = index_at - horizon
                point = self._as_of(db, at, target_at - MAX_HORIZON_GAP, target_at)
                changes.append(float(Decimal(str(index_price)) - Decimal(str(point[1]))) if point else None)
            return ScalpReference(index_at, index_price, available_at, *changes)

    def record_decision(self, at, window, book, evaluation, reference, reason, *, state=None, inputs=None, config=None,
                        lookup_timing=None, book_source="stream", screening_recorded=None):
        """Append one sampled decision and identify the exact book used, including skipped decisions."""
        if not valid_number(at) or not isinstance(reason, str) or not reason:
            raise ValueError("Expected a valid scalp decision time and reason")
        fair_up = evaluation.fair_up if evaluation is not None else None
        theta = window.theta if window is not None else None
        slug = window.slug if window is not None else None
        intent = evaluation.intent if evaluation is not None else None
        payload = {
            "account_state": state,
            "config": config,
            "lookup_timing": lookup_timing,
            "contract": asdict(window) if window is not None else None,
            "seconds_to_expiry": window.end - at if window is not None else None,
            "reference": asdict(reference) if reference is not None else None,
            "index_distance_to_strike": (reference.index_price - window.price_to_beat
                                         if reference is not None and window is not None
                                         and window.price_to_beat is not None else None),
            "model_inputs": {"index_at": inputs.index_at, "index_price": inputs.index_price,
                             "published_at": inputs.published_at, "last_shock_at": inputs.last_shock_at,
                             "last_roll_at": inputs.last_roll_at} if inputs is not None else None,
            "model_reason": evaluation.reason if evaluation is not None else None,
            "model_gate": evaluation.gate if evaluation is not None else None,
            "model_fair_up": fair_up,
            "model_fair_up_b": getattr(evaluation, "fair_up_b", None) if evaluation is not None else None,
            "signal_side": intent.side if intent is not None else None,
            "signal_at": intent.signal_at if intent is not None else None,
            "book": {"source": book_source, "received_at": book.at, "exchange_at": book.exchange_at,
                     "sequence": book.sequence} if book is not None else None,
            "sides": {side: _side_evidence(book, side, fair_up, theta)
                      for side in ("UP", "DOWN")} if book is not None else None,
        }
        if screening_recorded is not None:
            payload["screening_recorded"] = screening_recorded
        encoded = json.dumps(payload, default=_encode, allow_nan=False, separators=(",", ":"))
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO decisions(at,slug,strategy_version,reason,payload) VALUES(?,?,?,?,?)",
                       (at, slug, self.version, reason, encoded))
