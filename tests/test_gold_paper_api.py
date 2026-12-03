from contextlib import closing
from decimal import Decimal
import time

from fastapi.testclient import TestClient

from backend.app import app
from backend.gold import GOLD_PAPER_ENTRY_CAP, GOLD_PAPER_LOSS_CAP
from backend.updown.strategy import Window
from backend.wti.live_store import LiveStore, live_path
from backend.wti.oil_d_paper_store import PaperAccount, paper_path, report


ROOT = "/api/gold/paper-execution"
HEADERS = {"X-Paper-Operator-Token": "gold-paper-test"}


def test_gold_paper_auth_and_missing_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("NFL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NFL_PAPER_OPERATOR_TOKEN", HEADERS["X-Paper-Operator-Token"])
    monkeypatch.delenv("NFL_PAPER_OPERATOR_TOKEN_FILE", raising=False)
    with closing(TestClient(app)) as client:
        for endpoint in ("status", "events", "chart", "history"):
            assert client.get(f"{ROOT}/{endpoint}").status_code == 403
        status = client.get(f"{ROOT}/status", headers=HEADERS).json()
        assert status["mode"] == "PAPER_ONLY" and status["state"] == "waiting" and "Gold" in status["message"]
        assert not status["available"] and not status["health_current"]
        assert [status[key] for key in ("starting_budget", "entry_cap", "loss_cap")] == ["100.00", "1.00", "2.00"]
        assert client.get(f"{ROOT}/events", headers=HEADERS).json() == {"events": [], "latest_id": 0}
        assert client.get(f"{ROOT}/chart", headers=HEADERS).json() == {
            "mode": "PAPER_ONLY", "available": False, "message": "Waiting for the Gold execution paper journal.",
        }
        assert client.get(f"{ROOT}/history", headers=HEADERS).json() == {
            "mode": "PAPER_ONLY", "available": False, "trades": [],
        }
        assert client.get(f"{ROOT}/history?limit=11", headers=HEADERS).status_code == 422
        assert client.get(f"{ROOT}/chart?time=bad", headers=HEADERS).status_code == 422
    assert not paper_path(tmp_path / "gold").exists()
    assert not live_path(tmp_path / "gold").exists()


def test_gold_paper_risk_controls_and_read_views(tmp_path, monkeypatch):
    monkeypatch.setenv("NFL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NFL_PAPER_OPERATOR_TOKEN", HEADERS["X-Paper-Operator-Token"])
    monkeypatch.delenv("NFL_PAPER_OPERATOR_TOKEN_FILE", raising=False)
    now = int(time.time())
    start = now - 3600
    gold_data = tmp_path / "gold"
    gold_live = LiveStore(live_path(gold_data))
    gold_paper = PaperAccount(paper_path(gold_data), start, live_journal=gold_live.path,
                             entry_cap=GOLD_PAPER_ENTRY_CAP, loss_cap=GOLD_PAPER_LOSS_CAP)

    def window(index):
        opened = start + 900 * index
        return Window("gold", f"gold-15m-{index}", opened, opened + 900, 3500.0,
                      "MARKET_STATUS_OPEN", .095, rule="point")

    def settle(market, reserved):
        sent_at = market.start + 200
        assert gold_paper.send(market, sent_at - 2, sent_at, {"side": "UP", "reserved_amount": reserved})
        quantity = Decimal(reserved) / Decimal("0.4")
        fill = {"side": "UP", "remaining": str(quantity), "entry": {
            "outcome": "filled", "filled_quantity": str(quantity), "average_price": "0.39",
            "gross": str(quantity * Decimal("0.39")), "fee": str(quantity * Decimal("0.01")),
            "arrival_at": sent_at + 1,
        }}
        assert gold_paper.update(gold_paper.active(), sent_at + 1, "open", fill)
        assert gold_paper.update(gold_paper.active(), sent_at + 2, "closed", {**fill, "net_pnl": f"-{reserved}"})

    first = window(0)
    assert not gold_paper.send(first, start + 100, start + 102, {"side": "UP", "reserved_amount": "0.50"})
    gold_live.disable(start + 1, "New entries stopped by fixture.")
    pause = gold_live.status()
    assert not gold_paper.send(first, start + 100, start + 102, {"side": "UP", "reserved_amount": "1.01"})
    settle(first, "0.8")
    settle(window(1), "0.8")
    third = window(2)
    assert not gold_paper.send(third, third.start + 100, third.start + 102,
                              {"side": "UP", "reserved_amount": "0.41"})
    settle(third, "0.4")
    gold_paper.heartbeat(now, *gold_paper.entry_gate())
    assert not gold_paper.send(window(3), now - 650, now - 648, {"side": "UP", "reserved_amount": "0.01"})
    assert report(gold_paper.path, start, now, entry_cap=GOLD_PAPER_ENTRY_CAP,
                  loss_cap=GOLD_PAPER_LOSS_CAP)["loss_guard"]
    assert gold_live.status() == pause

    with closing(TestClient(app)) as client:
        status = client.get(f"{ROOT}/status", headers=HEADERS).json()
        assert status["health_current"] and status["state"] == "loss_limit" and not status["entries_allowed"]
        assert Decimal(status["balance"]) == 98
        [trade] = client.get(f"{ROOT}/history?limit=1", headers=HEADERS).json()["trades"]
        assert trade["slug"] == third.slug and trade["filled_quantity"] == "1"
        chart = client.get(f"{ROOT}/chart?time=all", headers=HEADERS).json()
        assert chart["mode"] == "PAPER_ONLY" and chart["closed_in_range"] == 3 and chart["available"]
        assert Decimal(chart["balance"]) == 98 and not chart["open_trade"]
        events = client.get(f"{ROOT}/events?after={status['latest_id'] - 1}", headers=HEADERS).json()
        assert [event["kind"] for event in events["events"]] == ["entry_gate"]
        oil = client.get("/api/wti/paper-execution/status", headers=HEADERS).json()
        assert (oil["entry_cap"], oil["loss_cap"]) == ("10.00", "20.00") and not oil["available"]
        assert client.get("/api/gold/account").status_code == 200
