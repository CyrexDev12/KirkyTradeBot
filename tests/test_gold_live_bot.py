import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import discord
import httpx
import pytest

from bot.api import PredictionAPI
from bot.discord_bot import NFLBot
from bot.gold_live import CURSORS, FOOTER, GoldLivePublisher
from bot.paper import PaperPosts
from bot.storage import Store


def test_gold_live_notifications_use_separate_routes_and_retry_without_advancing(tmp_path):
    posts = PaperPosts(tmp_path / "bot.sqlite")
    posts.set_channel(12, "gold", 50)
    posts.configure_oil_live(12, 60, 1)
    feed = SimpleNamespace(gold_live=AsyncMock(return_value={"events": [
        {"id": 6, "kind": "order_prepared"},
        {"id": 7, "kind": "fill", "title": "Buy filled", "quantity": "2", "price": "0.425"},
        {"id": 8, "kind": "trade_closed", "net_pnl": "-0.4", "fees_exact": False},
    ]}))
    delivery = SimpleNamespace(deliver=AsyncMock(side_effect=[TimeoutError, 80, 81]))
    runner = GoldLivePublisher(feed, posts, delivery, guild_id=12)

    asyncio.run(runner.tick())
    feed.gold_live.assert_not_awaited()
    posts.configure_gold_live(12, 70, 5)
    posts.configure_gold_live(13, 71, 2)
    with pytest.raises(TimeoutError):
        asyncio.run(runner.tick())
    assert posts.desk_routes("gold-live", CURSORS)[0]["event_id"] == 6

    feed.gold_live.return_value["events"] = feed.gold_live.return_value["events"][1:]
    posts.configure_gold_live(12, 72, 8)
    asyncio.run(runner.tick())

    assert feed.gold_live.await_args_list == [call("/events", after=5, limit=25), call("/events", after=6, limit=25)]
    deliveries = [(args.args[0]["channel_id"], args.args[1]) for args in delivery.deliver.await_args_list]
    assert [(channel, item["publication_id"]) for channel, item in deliveries] == [
        (70, "gold-live:7@70"), (72, "gold-live:7@72"), (72, "gold-live:8@72")]
    assert deliveries[1][1]["payload"]["footer"] == FOOTER
    assert ("Price per contract", "42.5¢") in deliveries[1][1]["payload"]["fields"]
    assert ("Net P&L (estimated fees)", "-$0.40") in deliveries[2][1]["payload"]["fields"]
    assert {r["guild_id"]: r["event_id"] for r in posts.desk_routes("gold-live", CURSORS)} == {12: 8, 13: 2}
    assert posts.desk_routes("oil-live", "oil_live_cursors") == [{"guild_id": 12, "channel_id": 60, "event_id": 1}]


def test_gold_live_slash_commands_use_gold_api_and_private_responses(tmp_path):
    async def check():
        status = {"latest_id": 42, "paused": True, "state": "paused", "disabled_reason": "operator stop"}
        history = {"available": True, "trades": [{"slug": "gold-5m", "side": "UP", "filled_quantity": "2",
                                                "average_price": "0.425", "state": "closed", "net_pnl": "0.20"}]}
        chart = {"available": True, "starting_budget": "20", "balance": "20.2", "pilot_pnl": "0.2",
                 "range_pnl": "0.2", "closed_in_range": 1, "estimated_fees_count": 0, "open_trade": False,
                 "budget_source": "pilot_run", "points": [
                     {"at": "2026-12-02T12:00:00+00:00", "balance": "20"},
                     {"at": "2026-12-02T12:30:00+00:00", "balance": "20.20"},
                 ]}
        api = SimpleNamespace(gold_live=AsyncMock(side_effect=[status, status, history, chart, {}]))
        bot = NFLBot(api, Store(tmp_path / "bot.sqlite"), 12, 123)
        bot.paper_publisher.deliver = AsyncMock()
        interaction = SimpleNamespace(id=97, guild_id=12, guild=SimpleNamespace(me=object()), user=SimpleNamespace(id=3),
                                      response=AsyncMock(), followup=AsyncMock())
        channel = SimpleNamespace(id=72, mention="<#72>", guild=SimpleNamespace(id=12),
                                  permissions_for=lambda _: discord.Permissions.all())
        group = bot.tree.get_command("gold-live")

        await group.get_command("channel").callback(interaction, channel)
        assert bot.paper_posts.desk_routes("gold-live", CURSORS) == [{"guild_id": 12, "channel_id": 72, "event_id": 42}]
        route, item = bot.paper_publisher.deliver.await_args.args
        assert route == {"guild_id": 12, "channel_id": 72}
        assert item["publication_id"] == "gold-live:channel:97"
        assert item["payload"]["title"] == "🔴 Gold live status"

        await group.get_command("status").callback(interaction)
        response = interaction.followup.send.await_args.kwargs
        assert response["ephemeral"] and response["embed"].footer.text == FOOTER
        fields = {field.name: field.value for field in response["embed"].fields}
        assert fields["Pause reason"] == "operator stop" and fields["Order updates"] == "<#72>"

        await group.get_command("history").callback(interaction)
        response = interaction.followup.send.await_args.kwargs
        assert response["ephemeral"] and response["embed"].title == "Gold live · Trade history"
        assert response["embed"].fields[0].name == "gold-5m"
        assert "net $0.20" in response["embed"].fields[0].value

        await group.get_command("chart").callback(interaction, "6h")
        response = interaction.followup.send.await_args.kwargs
        file = response["file"]
        assert response["ephemeral"] and file.filename == "gold-live-chart.png"
        assert "$20.20" in response["content"] and file.fp.read(8) == b"\x89PNG\r\n\x1a\n"
        file.close()

        await group.get_command("off").callback(interaction)
        assert interaction.followup.send.await_args.args[0].startswith("Gold live entries paused.")
        assert api.gold_live.await_args_list == [
            call("/status"), call("/status"), call("/history", limit=10), call("/chart", time="6h"),
            call("/off", body={"actor": "3"}), ]

    asyncio.run(check())


def test_gold_live_api_uses_authenticated_gold_paths():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={})

    async def check():
        api = PredictionAPI("http://backend", token="test-token")
        await api.close()
        api.client = httpx.AsyncClient(base_url="http://backend", transport=httpx.MockTransport(respond))
        try:
            await api.gold_live("/events", after=5, limit=25)
            await api.gold_live("/off", body={"actor": "3"})
            api.token = None
            with pytest.raises(PermissionError):
                await api.gold_live("/status")
        finally:
            await api.close()

    asyncio.run(check())
    assert [(req.method, req.url.path) for req in requests] == [("GET", "/api/gold/live/events"),
                                                               ("POST", "/api/gold/live/off")]
    assert dict(requests[0].url.params) == {"after": "5", "limit": "25"}
    assert all(req.headers["X-Paper-Operator-Token"] == "test-token" for req in requests)
