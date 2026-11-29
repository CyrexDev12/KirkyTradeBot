from contextlib import closing
from decimal import Decimal
import json
import sqlite3

from backend.updown.strategy import Book, Window
from backend.wti.oil_d_scalp_data import ScalpData, ScalpReference
from backend.wti.oil_d_shadow_inputs import ShadowInputs
from backend.wti.oil_d_stream_signals import StreamEvaluation


def test_reference_preserves_first_available_value_and_does_not_use_later_backfills(tmp_path):
    data = ScalpData(tmp_path)
    data.record_reference([(1000, 80.0), (1025, 80.15), (1030, 80.20), (1040, 79.9)], 1031)
    assert data.reference(1030) is None
    assert data.reference(1031) == ScalpReference(1030, 80.20, 1031, .05, None, .20)

    data = ScalpData(tmp_path)
    data.record_reference([(1015, 80.17), (1030, 80.50), (1031, float("nan"))], 1032)
    assert data.reference(1031) == ScalpReference(1030, 80.20, 1031, .05, None, .20)
    assert data.reference(1032) == ScalpReference(1030, 80.20, 1031, .05, .03, .20)
    assert data.reference(1041) is None


def test_decision_keeps_both_sides_and_skip_history(tmp_path):
    data = ScalpData(tmp_path)
    window = Window("wti", "wti-15m", 900, 1800, 80.0, "MARKET_STATUS_OPEN", .095,
                    rule="point", minimum_quantity=".01", price_tick=".01")
    book = Book(((.47, 7),), ((.49, 9),), 1030.5, 1030.4, sequence=8)
    reference = ScalpReference(1030, 80.20, 1030.8, .05, .03, .20)
    evaluation = StreamEvaluation(1031, "below_edge", book=book, fair_up=.50)
    inputs = ShadowInputs(1030.9, 1030, 80.20, (80.0,) * 121, 1020, None)
    timing = {"contract_seconds": .04, "oil_15s_seconds": .02, "parallel_seconds": .04}
    kwargs = {"inputs": inputs, "config": {"min_price": Decimal(".40")}, "lookup_timing": timing}
    data.record_decision(1031, window, book, evaluation, reference, "below_edge", **kwargs)
    data.record_decision(1032, window, None, None, reference, "fresh_stream_unavailable", state="position_active")
    with closing(sqlite3.connect(data.path)) as db:
        rows = db.execute("SELECT slug,strategy_version,reason,payload FROM decisions ORDER BY id").fetchall()

    assert [row[:3] for row in rows] == [
        ("wti-15m", "scalp-v1", "below_edge"),
        ("wti-15m", "scalp-v1", "fresh_stream_unavailable"),
    ]
    first, second = [json.loads(row[3]) for row in rows]
    assert first["book"] == {"source": "stream", "received_at": 1030.5, "exchange_at": 1030.4, "sequence": 8}
    assert first["sides"]["UP"]["bid"] == .47 and first["sides"]["UP"]["ask_size"] == 9
    assert first["sides"]["DOWN"]["bid"] == .51 and first["sides"]["DOWN"]["ask"] == .53
    assert first["model_inputs"]["last_shock_at"] == 1020
    assert first["config"]["min_price"] == "0.40"
    assert first["lookup_timing"] == timing
    assert second["account_state"] == "position_active" and second["book"] is None
