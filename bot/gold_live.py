"""Deliver Gold live updates and expose administrator controls in Discord."""

from functools import partial
import logging
from typing import Literal

import discord
from discord import app_commands

from .oil_live import (LivePublisher, OilLivePermissionRequired, event_card, send_live_chart,
                       send_trade_history, status_card)
from .paper import channel_issue, publication_embed

logger = logging.getLogger(__name__)
ROUTE = "gold-live"
CURSORS = "gold_live_cursors"
FOOTER = "🔴 LIVE MONEY · Gold"
gold_status_card = partial(status_card, desk="Gold", footer=FOOTER)


class GoldLivePublisher(LivePublisher):
    def __init__(self, api, posts, publisher, guild_id):
        super().__init__(lambda *args, **kwargs: api.gold_live(*args, **kwargs), posts, publisher, guild_id,
                         route=ROUTE, cursors=CURSORS, card=partial(event_card, desk="Gold", footer=FOOTER))


def register_gold_live_commands(bot):
    group = app_commands.Group(name=ROUTE, description="Configure and monitor Gold live trading",
                               guild_only=True, default_permissions=discord.Permissions(administrator=True))

    def live_admin(interaction):
        if not bot.guild_id or interaction.guild_id != bot.guild_id or not interaction.permissions.administrator:
            raise OilLivePermissionRequired("Gold live commands require Administrator in the configured server.")
        return True

    @group.command(name="channel", description="Set the channel for Gold live orders and alerts")
    @app_commands.check(live_admin)
    async def channel(interaction: discord.Interaction, destination: discord.TextChannel):
        if issue := channel_issue(interaction, destination):
            await interaction.response.send_message(issue, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await bot.api.gold_live("/status")
        bot.paper_posts.configure_gold_live(interaction.guild_id, destination.id, data["latest_id"])
        route = {"guild_id": interaction.guild_id, "channel_id": destination.id}
        card = gold_status_card(data, destination.id)
        try:
            await bot.paper_publisher.deliver(route, {"publication_id": f"{ROUTE}:channel:{interaction.id}",
                                                     "revision": 1, "payload": card})
        except Exception as exc:
            logger.warning("Gold live status publication failed (%s)", type(exc).__name__)
            await interaction.followup.send(
                f"Gold live updates are set to {destination.mention}. Discord could not post the initial status.",
                ephemeral=True)
        else:
            await interaction.followup.send(f"Gold live orders and alerts will post in {destination.mention}.",
                                            ephemeral=True)

    @group.command(name="status", description="See Gold live worker status, exposure, and results")
    @app_commands.check(live_admin)
    async def status(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await bot.api.gold_live("/status")
        channel_id = bot.paper_posts.channels(interaction.guild_id).get(ROUTE)
        await interaction.followup.send(embed=publication_embed(gold_status_card(data, channel_id)), ephemeral=True)

    @group.command(name="chart", description="Chart the Gold live pilot's realized balance and net P&L")
    @app_commands.describe(time="Time range to display in Arizona time")
    @app_commands.check(live_admin)
    async def chart(interaction: discord.Interaction,
                    time: Literal["1h", "6h", "12h", "24h", "7d", "30d", "all"] = "24h"):
        await send_live_chart(interaction, bot.api.gold_live, time, desk="Gold", filename="gold-live-chart.png")

    @group.command(name="off", description="Pause new Gold live entries")
    @app_commands.check(live_admin)
    async def off(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await bot.api.gold_live("/off", body={"actor": str(interaction.user.id)})
        except Exception as exc:
            logger.warning("Gold live pause could not be confirmed (%s)", type(exc).__name__)
            await interaction.followup.send(
                "Could not confirm the pause. Check /gold-live status and retry if entries are still enabled.",
                ephemeral=True)
            return
        await interaction.followup.send("Gold live entries paused. Exit monitoring and settlement continue.",
                                        ephemeral=True)

    @group.command(name="history", description="See the last 10 filled real Gold entries")
    @app_commands.check(live_admin)
    async def history(interaction: discord.Interaction):
        await send_trade_history(interaction, bot.api.gold_live, title="Gold live · Trade history", footer=FOOTER)

    bot.tree.add_command(group)
