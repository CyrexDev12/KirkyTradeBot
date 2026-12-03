from contextlib import closing
import time

from fastapi.testclient import TestClient

from backend.app import app
from backend.wti.live_store import LiveStore, live_path


ROOT = "/api/gold/live"
HEADERS = {"X-Paper-Operator-Token": "gold-operator-test"}


def _configure(tmp_path, monkeypatch):
    monkeypatch.setenv("NFL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NFL_PAPER_OPERATOR_TOKEN", HEADERS["X-Paper-Operator-Token"])
    monkeypatch.delenv("NFL_PAPER_OPERATOR_TOKEN_FILE", raising=False)
    return live_path(tmp_path / "gold")


def test_gold_live_requires_operator_and_reads_missing_journal_without_creating_it(tmp_path, monkeypatch):
    gold_path = _configure(tmp_path, monkeypatch)
    with closing(TestClient(app)) as client:
        for endpoint in ("status", "chart", "history", "events"):
            assert client.get(f"{ROOT}/{endpoint}").status_code == 403
        assert client.post(f"{ROOT}/off", json={"actor": "tester"}).status_code == 403
        status = client.get(f"{ROOT}/status", headers=HEADERS).json()
        assert status["state"] == "offline" and not status["enabled"] and "Gold" in status["message"]
        assert client.get(f"{ROOT}/events", headers=HEADERS).json() == {"events": [], "latest_id": 0}
        assert client.get(f"{ROOT}/history", headers=HEADERS).json() == {
            "mode": "LIVE", "available": False, "trades": [],
        }
        chart = client.get(f"{ROOT}/chart", headers=HEADERS).json()
        assert not chart["available"] and "Gold" in chart["message"]
        assert client.get(f"{ROOT}/history?limit=11", headers=HEADERS).status_code == 422
        assert client.get("/api/gold/account").status_code == 200
        assert client.post(f"{ROOT}/on", headers=HEADERS, json={"actor": "tester"}).status_code == 404
    assert not gold_path.exists()


def test_gold_live_reads_distinct_fills_and_off_preserves_open_position(tmp_path, monkeypatch):
    gold_path = _configure(tmp_path, monkeypatch)
    gold = LiveStore(gold_path)
    oil = LiveStore(live_path(tmp_path / "wti"))
    now = time.time()
    gold.heartbeat(now - 5, {
        "worker_configured": True, "entries_configured": True, "state": "position", "pilot_budget": "10",
    })
    oil.heartbeat(now - 5, {"worker_configured": True, "entries_configured": True, "state": "waiting"})
    slug = "gold-updown-15m-fixture"
    signal = gold.record_signal(slug, now - 60, now + 840, now - 10, {"side": "UP"})
    entry = gold.claim_entry(signal, "secret-client-order-id", now - 7, {
        "side": "UP", "quantity": "2", "price": "0.40",
    })
    gold.update_order(entry["id"], "ORDER_STATE_FILLED", now - 4, "secret-venue-id", {
        "filled": "2", "average_price": "0.4",
    })
    with closing(TestClient(app)) as client:
        status = client.get(f"{ROOT}/status", headers=HEADERS).json()
        assert status["enabled"] and status["active_trade"]["slug"] == slug
        history = client.get(f"{ROOT}/history", headers=HEADERS)
        assert "secret-" not in history.text
        [trade] = history.json()["trades"]
        assert trade["slug"] == slug and trade["filled_quantity"] == "2"
        assert client.get("/api/wti/live/history", headers=HEADERS).json()["trades"] == []
        chart = client.get(f"{ROOT}/chart?time=all", headers=HEADERS).json()
        assert chart["available"] and chart["open_trade"] and chart["starting_budget"] == "10"

        paused = client.post(f"{ROOT}/off", headers=HEADERS, json={"actor": "tester"}).json()
        assert paused["paused"] and not paused["enabled"] and paused["active_trade"]["slug"] == slug
        [event] = client.get(f"{ROOT}/events?after={status['latest_id']}", headers=HEADERS).json()["events"]
        assert event["kind"] == "paused"
        assert client.get("/api/wti/live/status", headers=HEADERS).json()["enabled"]
    assert not LiveStore(gold_path).enabled()
