import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import discord
import httpx

from bot.api import PredictionAPI
from bot.discord_bot import NFLBot
from bot.gold_paper_test import CURSORS, FOOTER, ROUTE, GoldPaperTestPublisher
from bot.oil_paper_test import OilPaperTestPublisher
from bot.paper import PaperPosts
from bot.storage import Store


def account(**changes):
    return {"mode": "PAPER_ONLY", "available": True, "latest_id": 5, "entries_allowed": True, "state": "waiting",
            "last_heartbeat": "2026-12-02T18:00:00+00:00", "starting_budget": "100", "balance": "99.95",
            "realized_pnl": "-0.05", "buying_power": "99.95", "entry_cap": "1", "loss_cap": "2", **changes}


def test_gold_execution_paper_commands_use_the_gold_paper_ledger(tmp_path):
    async def run():
        history = {"available": True, "trades": [
            {"slug": "gold-15m", "side": "UP", "filled_quantity": "2", "average_price": ".42",
             "state": "closed", "net_pnl": "0.20"}]}
        chart = {"available": True, "starting_budget": "100", "balance": "99.95", "pilot_pnl": "-.05",
                 "range_pnl": "-.05", "closed_in_range": 1, "open_trade": False, "points": [
                     {"at": "2026-12-02T18:00:00+00:00", "balance": "100"},
                     {"at": "2026-12-02T19:00:00+00:00", "balance": "99.95"},
                 ]}
        api = SimpleNamespace(gold_paper_test=AsyncMock(side_effect=[account(), account(), chart, history]))
        bot = NFLBot(api, Store(tmp_path / "bot.db"), 12, 123)
        bot.paper_publisher.deliver = AsyncMock(return_value=1)
        interaction = SimpleNamespace(response=AsyncMock(), followup=AsyncMock(), guild_id=12,
                                      guild=SimpleNamespace(me=object()))
        channel = SimpleNamespace(id=72, mention="<#72>", guild=SimpleNamespace(id=12),
                                  permissions_for=lambda _: discord.Permissions.all())

        group = bot.tree.get_command("gold-paper")
        await group.get_command("channel").callback(interaction, channel)
        assert bot.paper_posts.channels(12) == {ROUTE: 72}
        assert bot.paper_posts.desk_routes(ROUTE, CURSORS) == [{"guild_id": 12, "channel_id": 72, "event_id": 5}]
        card = bot.paper_publisher.deliver.await_args.args[1]["payload"]
        assert card["footer"] == FOOTER
        assert dict(card["fields"])["Paper limits"] == "$1.00 per entry · $2.00 realized loss limit"

        await group.get_command("status").callback(interaction)
        response = interaction.followup.send.await_args.kwargs
        assert response["ephemeral"] and response["embed"].title == "Gold paper · Account status"
        fields = {f.name: f.value for f in response["embed"].fields}
        assert fields["New paper entries"] == "Eligible while Gold live entries are paused"
        assert fields["Realized paper balance"] == "$99.95"

        await group.get_command("chart").callback(interaction, "6h")
        response = interaction.followup.send.await_args.kwargs
        file = response["file"]
        assert response["ephemeral"] and "PAPER ONLY · Gold execution test" in response["content"]
        assert file.filename == "gold-paper-test.png" and file.fp.read(4) == b"\x89PNG"
        file.close()

        await group.get_command("history").callback(interaction)
        response = interaction.followup.send.await_args.kwargs
        assert response["ephemeral"] and response["embed"].footer.text == FOOTER
        assert response["embed"].fields[0].name == "gold-15m"
        assert api.gold_paper_test.await_args_list == [
            call("/status"), call("/status"), call("/chart", time="6h"), call("/history", limit=10),
        ]

    asyncio.run(run())


def test_gold_paper_persists_notices_and_posts_skips_with_independent_cursor(tmp_path):
    async def run():
        db = tmp_path / "bot.db"
        posts = PaperPosts(db)
        posts.set_channel(12, "gold", 59)
        posts.configure_gold_live(12, 60, 10)
        events = [
            {"id": 6, "kind": "entry_skipped", "reason": "fresh_book_unavailable", "side": "DOWN"},
            {"id": 7, "kind": "activity_update", "message": "1 skipped entry signals", "period_since":
             "2026-12-02T18:00:00+00:00", "baseline_totals": {"orders_sent": 0, "filled_entries": 0, "closed_trades": 0}},
        ]
        current = account()

        async def load_gold(path, **params):
            if path == "/status":
                return current
            assert (path, params["limit"]) == ("/events", 25)
            return {"events": [event for event in events if event["id"] > params["after"]]}

        api = SimpleNamespace(gold_paper_test=load_gold, oil_paper_test=AsyncMock(return_value=account(latest_id=22)))
        oil = OilPaperTestPublisher(api, posts, SimpleNamespace(deliver=AsyncMock()), 12)
        assert await oil.configure(61)
        fail_delivery = SimpleNamespace(deliver=AsyncMock(side_effect=TimeoutError))
        assert not await GoldPaperTestPublisher(api, posts, fail_delivery, 12).configure(62)

        transport = SimpleNamespace(deliver=AsyncMock())
        reopened = PaperPosts(db)
        gold = GoldPaperTestPublisher(api, reopened, transport, 12)
        await gold.tick()
        await gold.tick()

        posted = [args.args for args in transport.deliver.await_args_list]
        assert [(route["channel_id"], item["publication_id"]) for route, item in posted] == [
            (62, "gold-paper:status:1"), (62, "gold-paper:6"), (62, "gold-paper:7"),
        ]
        assert "fresh book unavailable" in posted[1][1]["payload"]["description"]
        assert posted[2][1]["payload"]["title"] == "Gold paper · Activity update"
        assert dict(posted[2][1]["payload"]["fields"])["Since paper baseline"] == (
            "Orders sent 0 · Entries filled 0 · Trades closed 0")
        assert all(item["payload"]["footer"] == FOOTER for _, item in posted)
        assert reopened.desk_routes(ROUTE, CURSORS)[0]["event_id"] == 7
        assert reopened.desk_routes("oil-paper-test", "oil_paper_test_cursors")[0]["event_id"] == 22
        assert reopened.desk_routes("gold-live", "gold_live_cursors")[0]["event_id"] == 10

        current.update(state="offline")
        await gold.tick()
        await GoldPaperTestPublisher(api, PaperPosts(db), transport, 12).tick()
        assert [args.args[1]["publication_id"] for args in transport.deliver.await_args_list[3:]] == [
            "gold-paper:status:2"]

    asyncio.run(run())


def test_gold_paper_api_reads_authenticated_execution_endpoint():
    async def run():
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={"events": []})

        api = PredictionAPI("http://backend", token="test-operator")
        await api.close()
        api.client = httpx.AsyncClient(base_url="http://backend", transport=httpx.MockTransport(respond))
        try:
            await api.gold_paper_test("/events", after=14, limit=25)
        finally:
            await api.close()
        request, = requests
        assert (request.method, request.url.path) == ("GET", "/api/gold/paper-execution/events")
        assert request.headers["X-Paper-Operator-Token"] == "test-operator"
        assert dict(request.url.params) == {"after": "14", "limit": "25"}

    asyncio.run(run())
