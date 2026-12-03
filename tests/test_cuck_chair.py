import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from backend import control


@pytest.fixture
def halts(tmp_path, monkeypatch):
    monkeypatch.setenv("NFL_DATA_DIR", str(tmp_path))
    return tmp_path / "control" / "halts.json"


def test_halt_file_preserves_existing_reason_and_ownership(halts):
    assert control.halted("gold") is None
    original = control.halt(["gold"], "operator stop", "u1")["desks"]["gold"]
    benched = control.halt(control.CUCK_CHAIR, control.CUCK_REASON, "u2")["desks"]
    assert benched["gold"] == original
    assert benched["gas"]["by"] == "u2"
    assert control.halt(control.CUCK_CHAIR, control.CUCK_REASON, "u3")["desks"] == benched
    assert control.release(control.CUCK_CHAIR, reason=control.CUCK_REASON)["desks"] == {"gold": original}
    assert control.halted("oil") is None and control.halted(None) is None
    for desk in ("oil", "nfl", "btc", "updown"):
        with pytest.raises(ValueError):
            control.halt([desk], control.CUCK_REASON, "u1")
    halts.write_text('{"desks": [1]}')
    assert control.halted("gold") is None


def test_halted_gold_desk_blocks_new_entries_and_settles_open_positions(tmp_path, halts):
    from backend.updown.store import Store
    from backend.updown.strategy import Settings, gold_products
    from backend.updown.worker import Worker
    from tests.test_gold import GoldFeed, START

    now = [START + 300.0]
    store = Store(tmp_path / "gold.sqlite3")
    feed = GoldFeed(lambda: now[0])
    settings = Settings(products=gold_products(("15m",)), coinbase_max_gap=0.01, max_index_age=30)
    worker = Worker(store, feed, settings, clock=lambda: now[0], halt_key="gold")
    asyncio.run(worker.tick())
    now[0] += 2
    asyncio.run(worker.tick())
    assert len(store.open_trades()) == 1

    control.halt(control.CUCK_CHAIR, control.CUCK_REASON, "u1")
    other = Worker(Store(tmp_path / "other.sqlite3"), feed, settings, clock=lambda: now[0], halt_key="gold")
    asyncio.run(other.tick())
    now[0] += 2
    asyncio.run(other.tick())
    assert other.store.open_trades() == []

    now[0] = START + 900 + 20
    feed.settled["gold-15m"] = 3510.0
    asyncio.run(worker.tick())
    assert store.open_trades() == [] and store.trades(5)[0]["status"] == "CLOSED"


def test_standalone_btc_worker_honors_existing_operator_halt(halts, monkeypatch):
    from datetime import datetime, timezone

    from backend.crypto.worker import Worker

    decided = []
    slot = datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc)
    store = SimpleNamespace(has_slot=lambda s: False, open_trade=lambda: None,
                            decide=lambda s, now, reason, *rest: decided.append((s, reason)))
    worker = Worker(store, market=None, clock=lambda: slot)
    halts.parent.mkdir()
    original_halt = {"reason": "operator stop", "by": "u1", "at": slot.isoformat()}
    halts.write_text(json.dumps({"desks": {"btc": original_halt}}))
    assert control.release(["btc"])["desks"] == {"btc": original_halt}
    from backend.crypto import worker as module
    monkeypatch.setattr(module, "current_slot", lambda now: slot)
    asyncio.run(worker.tick())
    assert decided == [(slot, "paused: operator stop")] and worker.pending_slot is None


def test_cuck_chair_api_controls_only_gold_and_gas(halts, monkeypatch):
    from fastapi.testclient import TestClient

    from backend import app
    from backend.trading import api as nfl

    def unexpected_nfl_access():
        raise AssertionError("The chair must not open the retired NFL store")

    monkeypatch.setenv("NFL_PAPER_OPERATOR_TOKEN", "secret")
    monkeypatch.setattr(nfl, "store", unexpected_nfl_access)
    client = TestClient(app.app)
    headers = {"X-Paper-Operator-Token": "secret"}
    assert client.get("/api/control").status_code == 403
    assert client.post("/api/control/cuckchair", json={"actor": "u1"}).status_code == 403

    retired = {desk: {"reason": control.CUCK_REASON, "by": "old", "at": "2026-11-01"}
               for desk in ("nfl", "btc", "updown")}
    manual = {"reason": "operator stop", "by": "op", "at": "2026-12-01"}
    halts.parent.mkdir()
    halts.write_text(json.dumps({"desks": {**retired, "gold": manual}}))

    sent = client.post("/api/control/cuckchair", json={"actor": "u1"}, headers=headers).json()
    assert sent == {"cuck_chair": True, "desks": {
        "gold": {"name": control.NAMES["gold"], "paused": True, "reason": "operator stop"},
        "gas": {"name": control.NAMES["gas"], "paused": True, "reason": control.CUCK_REASON},
    }}
    sent_halts = json.loads(halts.read_text())["desks"]
    assert set(sent_halts) == {*retired, "gold", "gas"}
    assert {desk: sent_halts[desk] for desk in retired} == retired
    assert sent_halts["gold"] == manual
    assert control.halted("oil") is None

    released = client.post("/api/control/cuckchair", json={"actor": "u1", "release": True}, headers=headers).json()
    assert released == {"cuck_chair": False, "desks": {
        "gold": sent["desks"]["gold"],
        "gas": {"name": control.NAMES["gas"], "paused": False, "reason": None},
    }}
    assert json.loads(halts.read_text())["desks"] == {**retired, "gold": manual}
    assert client.get("/api/control", headers=headers).json() == released


def test_sendtocuckchair_command_is_admin_only_and_posts_the_card(tmp_path):
    from bot.cuck_chair import cuck_chair_card
    from bot.discord_bot import NFLBot
    from bot.oil_live import OilLivePermissionRequired
    from bot.storage import Store

    status = {"cuck_chair": True, "desks": {
        desk: {"name": control.NAMES[desk], "paused": True, "reason": control.CUCK_REASON}
        for desk in control.CUCK_CHAIR}}

    async def check():
        api = SimpleNamespace(cuck_chair=AsyncMock(return_value=status))
        bot = NFLBot(api, Store(tmp_path / "bot.db"), 12, 123)
        command = bot.tree.get_command("sendtocuckchair")
        assert command.default_permissions.administrator and command.guild_only
        with pytest.raises(OilLivePermissionRequired):
            command.checks[0](SimpleNamespace(guild_id=12, permissions=discord.Permissions(manage_guild=True)))
        with pytest.raises(OilLivePermissionRequired):
            command.checks[0](SimpleNamespace(guild_id=13, permissions=discord.Permissions(administrator=True)))
        assert command.checks[0](SimpleNamespace(guild_id=12, permissions=discord.Permissions(administrator=True)))
        interaction = SimpleNamespace(user=SimpleNamespace(id=77), response=AsyncMock(), followup=AsyncMock())
        await command.callback(interaction, release=False)
        api.cuck_chair.assert_awaited_once_with("77", release=False)
        embed = interaction.followup.send.await_args.kwargs["embed"]
        assert embed.title == "🪑 Sent to the cuck chair"
        assert "Oil uses separate controls" in embed.description and "release:True" in embed.fields[-1].value
        assert "Gold" in embed.fields[0].value and "Natural Gas" in embed.fields[0].value

    asyncio.run(check())
    card = cuck_chair_card({**status, "cuck_chair": False,
                            "desks": {k: {**v, "paused": False} for k, v in status["desks"].items()}}, release=True)
    assert card["title"] == "🪑 Out of the cuck chair" and card["fields"][0][1] == "None"
