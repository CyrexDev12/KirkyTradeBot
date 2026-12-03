import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from backend import control


@pytest.fixture
def halts(tmp_path, monkeypatch):
    monkeypatch.setenv("NFL_DATA_DIR", str(tmp_path))
    return tmp_path / "control" / "halts.json"


def test_halt_file_halts_named_desks_and_releases_only_its_own_reason(halts):
    assert control.halted("gold") is None  # no file: nothing halted
    control.halt(["gold", "gas"], control.CUCK_REASON, "u1")
    control.halt(["btc"], "operator stop", "u2")
    assert control.halted("gold") == f"paused: {control.CUCK_REASON}"
    assert control.halted("oil") is None and control.halted(None) is None
    control.release(control.FILE_DESKS, reason=control.CUCK_REASON)
    assert control.halted("gold") is None and control.halted("gas") is None
    assert control.halted("btc") == "paused: operator stop"  # someone else's halt survives
    with pytest.raises(ValueError):
        control.halt(["oil"], control.CUCK_REASON, "u1")  # oil is never benched through the file
    halts.write_text("not json")
    assert control.halted("btc") is None
    assert control.CUCK_CHAIR == ("nfl", "btc", "updown", "gold", "gas") and "oil" not in control.CUCK_CHAIR


def test_halted_updown_desk_opens_nothing_but_still_settles_open_bets(tmp_path, halts):
    from backend.updown.store import Store
    from backend.updown.strategy import Settings, crypto_products
    from backend.updown.worker import Worker
    from tests.test_updown import END, START, FakeFeed

    now = [START + 300.0]
    store = Store(tmp_path / "u.sqlite3")
    feed = FakeFeed(lambda: now[0])
    worker = Worker(store, feed, Settings(products=crypto_products(("btc",))), clock=lambda: now[0],
                    halt_key="updown")
    asyncio.run(worker.tick())
    now[0] += 2
    asyncio.run(worker.tick())
    assert len(store.open_trades()) == 1  # trading normally before the chair

    control.halt(["updown"], control.CUCK_REASON, "u1")
    other = Worker(Store(tmp_path / "other.sqlite3"), feed, Settings(products=crypto_products(("eth",))),
                   clock=lambda: now[0], halt_key="updown")
    asyncio.run(other.tick())
    now[0] += 2
    asyncio.run(other.tick())
    assert other.store.open_trades() == []  # benched: no new entries

    now[0] = END + 20
    feed.settled = 100.5
    asyncio.run(worker.tick())
    assert store.open_trades() == [] and store.trades(5)[0]["status"] == "CLOSED"  # the open bet still settled


def test_benched_btc_worker_records_the_slot_as_skipped(halts):
    from datetime import datetime, timezone

    from backend.crypto.worker import Worker

    decided = []
    slot = datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc)
    store = SimpleNamespace(has_slot=lambda s: False, open_trade=lambda: None,
                            decide=lambda s, now, reason, *rest: decided.append((s, reason)))
    worker = Worker(store, market=None, clock=lambda: slot)
    control.halt(["btc"], control.CUCK_REASON, "u1")
    from backend.crypto import worker as module
    original = module.current_slot
    module.current_slot = lambda now: slot
    try:
        asyncio.run(worker.tick())
    finally:
        module.current_slot = original
    assert decided == [(slot, f"paused: {control.CUCK_REASON}")] and worker.pending_slot is None


def test_cuck_chair_api_benches_everything_but_oil_and_respects_an_existing_nfl_pause(tmp_path, halts,
                                                                                          monkeypatch):
    from fastapi.testclient import TestClient

    from backend import app
    from backend.trading import api as nfl
    from backend.trading.store import Store as NFLStore

    monkeypatch.setenv("NFL_PAPER_OPERATOR_TOKEN", "secret")
    monkeypatch.setattr(nfl, "_store", NFLStore(tmp_path / "paper.sqlite3"))
    client = TestClient(app.app)
    headers = {"X-Paper-Operator-Token": "secret"}
    assert client.post("/api/control/cuckchair", json={"actor": "u1"}).status_code == 403

    sent = client.post("/api/control/cuckchair", json={"actor": "u1"}, headers=headers).json()
    assert sent["cuck_chair"] is True
    assert {k for k, v in sent["desks"].items() if v["paused"]} == {"nfl", "btc", "updown", "gold", "gas"}
    assert sent["desks"]["oil"]["paused"] is False
    released = client.post("/api/control/cuckchair", json={"actor": "u1", "release": True}, headers=headers).json()
    assert not any(v["paused"] for v in released["desks"].values())

    # An operator's own NFL pause is neither overwritten by the chair nor lifted when it is released.
    assert client.post("/api/paper/pause", json={"actor": "op", "reason": "bye week"}, headers=headers).status_code == 200
    client.post("/api/control/cuckchair", json={"actor": "u1"}, headers=headers)
    after = client.post("/api/control/cuckchair", json={"actor": "u1", "release": True}, headers=headers).json()
    assert after["desks"]["nfl"] == {"name": control.NAMES["nfl"], "paused": True, "reason": "bye week"}
    assert after["desks"]["gold"]["paused"] is False
    assert client.get("/api/control", headers=headers).json()["desks"]["nfl"]["paused"] is True


def test_sendtocuckchair_command_is_admin_only_and_posts_the_card(tmp_path):
    from bot.cuck_chair import cuck_chair_card
    from bot.discord_bot import NFLBot
    from bot.oil_live import OilLivePermissionRequired
    from bot.storage import Store

    status = {"cuck_chair": True, "desks": {
        k: {"name": control.NAMES[k], "paused": k != "oil", "reason": control.CUCK_REASON if k != "oil" else None}
        for k in control.DESKS}}

    async def check():
        api = SimpleNamespace(cuck_chair=AsyncMock(return_value=status))
        bot = NFLBot(api, Store(tmp_path / "bot.db"), 12, 123)
        command = bot.tree.get_command("sendtocuckchair")
        assert command.default_permissions.administrator and command.guild_only
        with pytest.raises(OilLivePermissionRequired):
            command.checks[0](SimpleNamespace(guild_id=12, permissions=discord.Permissions(manage_guild=True)))
        assert command.checks[0](SimpleNamespace(guild_id=12, permissions=discord.Permissions(administrator=True)))
        interaction = SimpleNamespace(user=SimpleNamespace(id=77), response=AsyncMock(), followup=AsyncMock())
        await command.callback(interaction, release=False)
        api.cuck_chair.assert_awaited_once_with("77", release=False)
        embed = interaction.followup.send.await_args.kwargs["embed"]
        assert embed.title == "🪑 Sent to the cuck chair"
        assert "Oil" in embed.description and "release:True" in embed.fields[-1].value

    asyncio.run(check())
    card = cuck_chair_card({**status, "cuck_chair": False,
                            "desks": {k: {**v, "paused": False} for k, v in status["desks"].items()}}, release=True)
    assert card["title"] == "🪑 Out of the cuck chair" and card["fields"][0][1] == "None"
