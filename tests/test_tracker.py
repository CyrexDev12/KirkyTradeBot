from datetime import datetime, timedelta, timezone
import json

import pytest

from backend import tracker
from backend.tracker import _desk, collect
from backend.updown.store import Store as UpdownStore
from backend.updown.strategy import Decision, Window

NOW = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)  # 8 AM Arizona


def health(age_s, **extra):
    return {"last_heartbeat": (NOW - timedelta(seconds=age_s)).isoformat(), **extra}


def test_desk_states():
    assert _desk("gold", "Gold", "🥇", NOW, None)["state"] == "down"
    stale = _desk("gold", "Gold", "🥇", NOW, health(600))
    assert stale["state"] == "down" and "no heartbeat for 10 min" in stale["notes"][0]
    assert _desk("gold", "Gold", "🥇", NOW, health(5), warn=True, notes=["errors: x"])["state"] == "warn"
    ok = _desk("gold", "Gold", "🥇", NOW, health(5), starting_balance=100, balance=99)
    assert ok["state"] == "ok" and ok["heartbeat_age_s"] == pytest.approx(5)
    deep = _desk("btc", "BTC", "₿", NOW, health(5), starting_balance=100, balance=75)
    assert deep["state"] == "warn" and "down 25%" in deep["notes"][0]


def _oil_trade(store, start, side="UP", qty=8, price=0.5):
    w = Window("wti", f"cpwtif-wti-updown-15m-{start}", start, start + 900, 80.0, "MARKET_STATUS_OPEN", 0.095,
               "15m", "point")
    cost = qty * (price + 0.095 * price * (1 - price))
    d = Decision("BUY", "test", side=side, fair_up=0.6, fair_side=0.6, price=price, quantity=qty, fee=cost - qty * price,
                 cost=cost, edge=0.05, risk={"max_loss": cost})
    return w, store.open(w, d, start + 120)


def test_collect_reads_oil_journal_and_isolates_failures(tmp_path, monkeypatch):
    monkeypatch.setenv("NFL_DATA_DIR", str(tmp_path))
    from backend.updown import api as updown_api
    updown_api._store.cache_clear()
    oil_dir = tmp_path / "wti"
    store = UpdownStore(oil_dir / "models" / "D" / "paper.sqlite3")
    start = int(NOW.timestamp()) // 900 * 900 - 1800
    _, won = _oil_trade(store, start)
    store.settle(won["id"], 81.0, start + 910)
    _oil_trade(store, start + 900, side="DOWN")
    (oil_dir / "health.json").write_text(json.dumps(health(3, errors={})))

    def broken(now, limit=40):
        raise RuntimeError("journal locked")

    oil_collector = next(c for c in tracker.COLLECTORS if c[0] == "oil-D")
    collectors = (oil_collector, ("nfl", "NFL Polymarket", "🏈", broken))
    status, trades = collect(NOW, collectors)
    oil, nfl = status["desks"]
    assert oil["state"] == "ok" and oil["open_count"] == 1 and oil["record"] == {
        "wins": 1, "losses": 0, "closed": 1, "recent_pnl": pytest.approx(trades[-1]["pnl"])}
    assert nfl["state"] == "down" and "could not read" in nfl["notes"][0]
    assert [t["status"] for t in trades] == ["OPEN", "WIN"] and trades[0]["market"] == "wti-15m"
    assert status["totals"]["states"] == {"ok": 1, "warn": 0, "down": 1}
    updown_api._store.cache_clear()


def test_full_roster_totals(tmp_path, monkeypatch):
    from backend.tracker import roster, summarize

    monkeypatch.setenv("NFL_DATA_DIR", str(tmp_path))
    from backend.updown import api as updown_api
    updown_api._store.cache_clear()
    oil_dir = tmp_path / "wti"
    store = UpdownStore(oil_dir / "models" / "D" / "paper.sqlite3")
    base = int(NOW.timestamp()) // 900 * 900 - 900 * 60
    for i in range(45):
        _, t = _oil_trade(store, base + 900 * i)
        store.settle(t["id"], 79.0 if i % 3 == 0 else 81.0, base + 900 * i + 905)
    _oil_trade(store, base + 900 * 45)
    (oil_dir / "health.json").write_text(json.dumps(health(2)))
    oil_collector = next(c for c in tracker.COLLECTORS if c[0] == "oil-D")
    data = roster(NOW, (oil_collector,))
    oil = data["desks"][0]
    s = oil["summary"]
    assert len(oil["trades"]) == 46 and s["closed"] == 45 and s["open"] == 1
    assert (s["wins"], s["losses"]) == (30, 15) and s["win_rate"] == pytest.approx(30 / 45, abs=1e-4)
    assert data["totals"]["net_pnl"] == s["net_pnl"] == pytest.approx(sum(t["pnl"] for t in oil["trades"]
                                                                            if t["pnl"] is not None), abs=1e-3)
    assert summarize([])["roi"] is None
    updown_api._store.cache_clear()


def test_tracker_api_is_mounted_and_read_only():
    from pathlib import Path
    from backend.tracker.api import router
    from backend import app as app_module
    assert {(r.path, tuple(sorted(r.methods))) for r in router.routes} == {
        ("/api/tracker/status", ("GET",)), ("/api/tracker/trades", ("GET",)), ("/api/tracker/roster", ("GET",))}
    assert "app.include_router(tracker_router)" in Path(app_module.__file__).read_text()
    assert {id_.split("-")[0] for id_, _, _, _ in tracker.COLLECTORS} == {"oil", "gas"}
